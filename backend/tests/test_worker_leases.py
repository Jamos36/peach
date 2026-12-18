"""Worker and job leases across restarts and accidental duplicate workers (01D)."""

import time

import pytest
from _worker_support import (
    KIND,
    Clock,
    audit_count,
    job,
    make_db,
    queued_job,
    requeue,
    settings,
    window,
    window_runner,
)

from argus.jobs import cancel_job
from argus.worker import LeaseLost, Worker


class _Crash(BaseException):
    """Stands in for the process dying mid-run (no outcome is written)."""


def _crashing(n_before: int, contexts: list):
    def on_window(ctx, i):
        contexts.append(ctx)
        if i == n_before:
            raise _Crash

    return window_runner(10, [], on_window)


def _lease_holder(db):
    with db.transaction() as conn:
        return conn.execute("SELECT instance_id FROM worker_lease").fetchone()[0]


def test_second_instance_cannot_acquire_or_claim_while_first_holds_lease(tmp_path):
    s = settings(tmp_path)
    db = make_db(s)
    job_id = queued_job(db)
    clock = Clock()
    a = Worker(s, db, runners={KIND: window_runner(1, [])}, clock=clock, instance_id="worker-a")
    b = Worker(s, db, runners={KIND: window_runner(1, [])}, clock=clock, instance_id="worker-b")
    assert a.startup()
    clock.advance(20)
    assert not b.startup()
    assert b.run_once() is None and b._claim() is None  # fenced in SQL, not only by the loop
    assert job(db, job_id)["state"] == "queued" and audit_count(db, "job.claim") == 0
    assert a.heartbeat()
    clock.advance(20)  # a renewed at +20: still live at +40
    assert not b.acquire() and _lease_holder(db) == "worker-a"


def test_clean_release_lets_next_instance_start_at_once(tmp_path):
    s = settings(tmp_path)
    db = make_db(s)
    a = Worker(s, db, runners={}, clock=Clock(), instance_id="worker-a")
    assert a.startup()
    a.release()
    assert _lease_holder(db) is None
    b = Worker(s, db, runners={}, clock=Clock(), instance_id="worker-b")
    assert b.startup() and _lease_holder(db) == "worker-b"


def test_restart_twice_after_crashes_recovers_each_claim_exactly_once(tmp_path):
    s = settings(tmp_path)
    db = make_db(s)
    job_id = queued_job(db)
    clock = Clock()
    contexts = []

    # Instance 1 claims, commits 2 windows, dies.
    w1 = Worker(s, db, runners={KIND: _crashing(2, contexts)}, clock=clock, instance_id="worker-1")
    assert w1.startup()
    with pytest.raises(_Crash):
        w1.run_once()
    leftover = s.scratch_dir / "run-1"
    leftover.mkdir(parents=True, exist_ok=True)  # what a killed process leaves behind
    (leftover / "spill.tmp").write_bytes(b"x")
    assert (job(db, job_id)["state"], job(db, job_id)["lease_owner"]) == ("running", "worker-1")

    # Restart 1: the new instance waits for the dead instance's lease, then recovers the job once.
    w2 = Worker(s, db, runners={KIND: _crashing(4, contexts)}, clock=clock, instance_id="worker-2")
    assert not w2.startup()
    clock.advance(s.worker_lease_seconds + 1)
    assert w2.startup()
    row = job(db, job_id)
    assert (row["state"], row["error_code"], row["lease_owner"]) == ("paused", "worker_interrupted", None)
    assert row["reason"] == ("interrupted: worker stopped during run; 2 of unknown windows committed; "
                             "resume skips committed windows")
    assert not leftover.exists()
    assert w2.recover() == 0 and audit_count(db, "job.recover", job_id) == 1

    # The superseded instance cannot renew or write.
    assert not w1.heartbeat()
    with pytest.raises(LeaseLost):
        contexts[0].commit_window(window(9), {"rows": 0})

    # Resume on instance 2: windows 0-1 are skipped, 2-3 committed, then it dies too.
    requeue(db, job_id)
    with pytest.raises(_Crash):
        w2.run_once()
    assert [c.attempt for c in contexts][-1] == 2

    # Restart 2.
    seen = []
    w3 = Worker(s, db, runners={KIND: window_runner(6, seen)}, clock=clock, instance_id="worker-3")
    assert not w3.startup()
    clock.advance(s.worker_lease_seconds + 1)
    assert w3.startup() and audit_count(db, "job.recover", job_id) == 2
    assert job(db, job_id)["windows_committed"] == 4
    requeue(db, job_id)
    assert w3.run_once() == job_id
    row = job(db, job_id)
    assert row["state"] == "complete" and seen == [4, 5] and row["windows_committed"] == 6
    assert row["attempt"] == 3
    with db.transaction() as conn:
        claimants = conn.execute("SELECT actor FROM audit WHERE action = 'job.claim' ORDER BY id").fetchall()
        windows = conn.execute("SELECT count(*) FROM checkpoints WHERE job_id = ?", (job_id,)).fetchone()[0]
    assert [r[0] for r in claimants] == ["worker-1", "worker-2", "worker-3"]  # one claim per instance
    assert windows == 6  # no window committed twice


def test_cancel_requested_while_worker_dead_is_honoured_on_recovery(tmp_path):
    s = settings(tmp_path)
    db = make_db(s)
    job_id = queued_job(db)
    clock = Clock()
    w1 = Worker(s, db, runners={KIND: _crashing(1, [])}, clock=clock, instance_id="worker-1")
    w1.startup()
    with pytest.raises(_Crash):
        w1.run_once()
    with db.transaction() as conn:
        assert cancel_job(conn, job_id)[1] is True
    clock.advance(s.worker_lease_seconds + 1)
    Worker(s, db, runners={}, clock=clock, instance_id="worker-2").startup()
    row = job(db, job_id)
    assert row["state"] == "cancelled" and row["lease_owner"] is None
    assert row["reason"] == "cancelled; worker stopped during run; 1 of unknown windows committed"


def test_concurrent_worker_threads_never_claim_a_job_twice(tmp_path):
    s = settings(tmp_path, worker_poll_seconds=0.01, worker_lease_seconds=5.0)
    db = make_db(s)
    jobs = [queued_job(db, f"run-{i}") for i in range(6)]
    runners = {KIND: window_runner(2, [])}
    workers = [Worker(s, db, runners=runners, instance_id=f"worker-{i}") for i in range(2)]
    for w in workers:
        w.start_thread()
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and any(job(db, j)["state"] != "complete" for j in jobs):
        time.sleep(0.05)
    for w in workers:
        w.stop(timeout=5)
    assert all(job(db, j)["state"] == "complete" for j in jobs)
    assert all(audit_count(db, "job.claim", j) == 1 for j in jobs)
    with db.transaction() as conn:
        actors = {r[0] for r in conn.execute("SELECT actor FROM audit WHERE action = 'job.claim'")}
    assert len(actors) == 1  # only the lease holder ran anything
    assert _lease_holder(db) is None and not any(w._thread.is_alive() for w in workers)


def test_superseded_worker_leaves_state_and_scratch_to_the_new_owner(tmp_path):
    s = settings(tmp_path)
    db = make_db(s)
    job_id = queued_job(db)
    clock = Clock()
    w1 = Worker(s, db, runners={}, clock=clock, instance_id="worker-1")

    def on_window(ctx, i):
        clock.advance(s.worker_lease_seconds + 1)
        assert Worker(s, db, runners={}, clock=clock, instance_id="worker-2").startup()  # takes over
        (s.scratch_dir / "run-1").mkdir(parents=True, exist_ok=True)  # new owner's files

    w1.runners = {KIND: window_runner(3, [], on_window)}
    w1.startup()
    w1.run_once()
    row = job(db, job_id)
    assert (row["state"], row["error_code"], row["windows_committed"]) == ("paused", "worker_interrupted", 0)
    assert (s.scratch_dir / "run-1").exists() and audit_count(db, "job.finish", job_id) == 0
