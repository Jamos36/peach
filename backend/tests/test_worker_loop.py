"""run_forever survives transient errors, and a fatal error ends heartbeats and frees the leases (review M-1)."""

import logging
import sqlite3
import threading

import pytest
from _worker_support import KIND, job, make_db, queued_job, settings, window_runner

from argus.worker import Worker

MARKER = "opaque-marker-loop"


class _Fatal(BaseException):
    """Not an Exception: the loop must not swallow it."""


def _holder(db):
    with db.transaction() as conn:
        return conn.execute("SELECT instance_id FROM worker_lease").fetchone()[0]


def _fast(tmp_path, **kw):
    return settings(tmp_path, worker_poll_seconds=0.01, **kw)


def test_loop_survives_a_database_error_and_keeps_working(tmp_path, caplog):
    s = _fast(tmp_path)
    db = make_db(s)
    job_id = queued_job(db)
    w = Worker(s, db, runners={KIND: window_runner(1, [])}, instance_id="worker-a")
    real, calls = w.run_once, []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError(f"database is locked {MARKER}")
        if len(calls) == 3:
            w._stop.set()
        return real()

    w.run_once = flaky
    caplog.set_level(logging.DEBUG, logger="argus.worker")
    w.run_forever()
    assert len(calls) == 3 and job(db, job_id)["state"] == "complete"
    errors = [r for r in caplog.records if r.msg == "worker.loop_error"]
    assert errors and errors[0].error_type == "OperationalError"
    assert MARKER not in caplog.text
    assert _holder(db) is None


def test_job_left_running_by_a_failed_iteration_is_recovered(tmp_path):
    s = _fast(tmp_path)
    db = make_db(s)
    job_id = queued_job(db)
    w = Worker(s, db, runners={KIND: window_runner(1, [])}, instance_id="worker-a")
    real_run, calls = w.run_once, []

    def failing_finish(*a):
        raise sqlite3.OperationalError("database is locked")

    def run_once():
        calls.append(1)
        if len(calls) == 2:
            w._stop.set()
        return real_run()

    w._finish, w.run_once = failing_finish, run_once
    w.run_forever()
    row = job(db, job_id)
    assert row["state"] == "paused" and row["lease_owner"] is None and row["error_code"] == "worker_interrupted"


def test_fatal_error_ends_heartbeats_and_releases_leases(tmp_path):
    s = _fast(tmp_path, worker_lease_seconds=0.3)
    db = make_db(s)
    a = Worker(s, db, runners={}, instance_id="worker-a")

    def crash():
        raise _Fatal

    a.run_once = crash
    with pytest.raises(_Fatal):
        a.run_forever()
    assert a.stopping
    beats = [t for t in threading.enumerate() if t.name == "argus-worker-heartbeat"]
    for t in beats:
        t.join(2)
    assert not any(t.is_alive() for t in beats)
    assert _holder(db) is None
    assert Worker(s, db, runners={}, instance_id="worker-b").acquire()
