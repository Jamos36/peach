"""Scratch quotas, unset quotas, startup cleanup and shutdown behaviour (01D)."""

import time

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
from fastapi.testclient import TestClient

from argus.app import create_app
from argus.worker import RUNNERS, Outcome, Runner, Worker


def test_job_quota_exceeded_pauses_with_reason_and_resume_skips_committed_windows(tmp_path):
    s = settings(tmp_path, scratch_quota_bytes=100)
    db = make_db(s)
    job_id = queued_job(db)
    seen = []
    w = Worker(s, db, runners={KIND: window_runner(4, seen, write_bytes=40)}, clock=Clock())
    w.startup()
    w.run_once()
    row = job(db, job_id)
    assert (row["state"], row["error_code"]) == ("paused", "scratch_quota_exceeded")
    assert row["reason"] == ("scratch quota exceeded: 120 bytes measured, job limit 100 bytes; "
                             "2 of unknown windows committed; resume skips committed windows")
    assert row["lease_owner"] is None and not (s.scratch_dir / "run-1").exists()
    assert seen == [0, 1]

    bigger = settings(tmp_path, scratch_quota_bytes=1000)
    w2 = Worker(bigger, db, runners={KIND: window_runner(4, seen, write_bytes=40)}, clock=Clock(),
                instance_id=w.instance_id)
    requeue(db, job_id)
    w2.run_once()
    row = job(db, job_id)
    assert row["state"] == "complete" and row["windows_committed"] == 4 and seen == [0, 1, 2, 3]


def test_total_quota_counts_all_scratch(tmp_path):
    s = settings(tmp_path, scratch_total_bytes=150)
    db = make_db(s)
    job_id = queued_job(db)
    other = s.scratch_dir / "unrelated"
    other.mkdir(parents=True)
    (other / "f").write_bytes(b"x" * 140)
    w = Worker(s, db, runners={KIND: window_runner(3, [], write_bytes=20)}, clock=Clock())
    w.startup()
    w.run_once()
    row = job(db, job_id)
    assert row["error_code"] == "scratch_quota_exceeded" and "total limit 150 bytes" in row["reason"]


def test_unset_quota_refuses_to_start_scratch_jobs_and_says_why(tmp_path):
    s = settings(tmp_path, scratch_quota_bytes=None, scratch_total_bytes=None)
    db = make_db(s)
    needs, no_scratch = queued_job(db, "run-a", kind="needs"), queued_job(db, "run-b", kind="plain")
    runners = {"needs": window_runner(1, []), "plain": window_runner(1, [], needs_scratch=False)}
    w = Worker(s, db, runners=runners, clock=Clock())
    w.startup()
    assert w.run_once() == no_scratch
    row = job(db, needs)
    assert (row["state"], row["error_code"]) == ("paused", "scratch_quota_unset")
    assert "ARGUS_SCRATCH_QUOTA_BYTES" in row["reason"] and row["last_started_at"] is None
    assert audit_count(db, "job.claim", needs) == 0 and not s.scratch_dir.exists()
    assert job(db, no_scratch)["state"] == "complete"


def test_unknown_kind_is_paused_not_run(tmp_path):
    s = settings(tmp_path)
    db = make_db(s)
    job_id = queued_job(db, kind="not-registered")
    w = Worker(s, db, runners={}, clock=Clock())
    w.startup()
    assert w.run_once() is None
    assert (job(db, job_id)["state"], job(db, job_id)["error_code"]) == ("paused", "runner_unavailable")


def test_startup_removes_scratch_of_known_runs_only(tmp_path):
    s = settings(tmp_path)
    db = make_db(s)
    queued_job(db, "run-a")
    known, unknown = s.scratch_dir / "run-a", s.scratch_dir / "not-a-run"
    for d in (known, unknown):
        d.mkdir(parents=True)
        (d / "f").write_bytes(b"x")
    w = Worker(s, db, runners={}, clock=Clock())
    assert w.startup()
    assert not known.exists() and (unknown / "f").exists()


def test_stop_pauses_running_job_at_window_boundary_and_releases_lease(tmp_path):
    s = settings(tmp_path, worker_poll_seconds=0.01)
    db = make_db(s)
    job_id = queued_job(db)
    started = []

    def run(ctx):
        ctx.commit_window(window(0), {"rows": 0})
        started.append(True)
        while True:
            ctx.raise_if_cancelled()
            time.sleep(0.01)

    w = Worker(s, db, runners={KIND: Runner(run=run)})
    w.start_thread()
    deadline = time.monotonic() + 10
    while not started and time.monotonic() < deadline:
        time.sleep(0.01)
    w.stop(timeout=10)
    row = job(db, job_id)
    assert (row["state"], row["error_code"], row["lease_owner"]) == ("paused", "worker_stopped", None)
    assert row["reason"] == "stopped (worker_stopped); 1 of unknown windows committed; resume skips committed windows"
    with db.transaction() as conn:
        assert conn.execute("SELECT instance_id FROM worker_lease").fetchone()[0] is None
    assert not (s.scratch_dir / "run-1").exists()


def test_in_process_worker_runs_with_app_lifespan(tmp_path, monkeypatch):
    s = settings(tmp_path, worker_in_process=True, worker_poll_seconds=0.01)
    monkeypatch.setitem(RUNNERS, KIND, Runner(run=lambda ctx: Outcome.complete(), needs_scratch=False))
    app = create_app(s)
    job_id = queued_job(app.state.db)
    with TestClient(app):
        deadline = time.monotonic() + 10
        while job(app.state.db, job_id)["state"] != "complete" and time.monotonic() < deadline:
            time.sleep(0.02)
    assert job(app.state.db, job_id)["state"] == "complete"
    with app.state.db.transaction() as conn:
        assert conn.execute("SELECT instance_id FROM worker_lease").fetchone()[0] is None


def test_scratch_headroom_is_the_smaller_of_job_and_total_left(tmp_path):
    s = settings(tmp_path, scratch_quota_bytes=100, scratch_total_bytes=150)
    db = make_db(s)
    queued_job(db)
    other = s.scratch_dir / "unrelated"
    other.mkdir(parents=True)
    seen = []

    def run(ctx):
        (ctx.scratch_dir / "a.tmp").write_bytes(b"x" * 20)
        seen.append(ctx.scratch_headroom())  # job: 80 left; total: 150 - 20 = 130 left
        (other / "f").write_bytes(b"x" * 100)
        seen.append(ctx.scratch_headroom())  # total: 150 - 120 = 30 left, binds before the job quota
        return Outcome.complete()

    w = Worker(s, db, runners={KIND: Runner(run=run, needs_scratch=True)}, clock=Clock())
    w.startup()
    w.run_once()
    assert seen == [(80, 100, "job"), (30, 150, "total")]
