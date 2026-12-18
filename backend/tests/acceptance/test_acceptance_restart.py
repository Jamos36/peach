"""21A acceptance: restart.

1. Killed mid-run: the worker process dies while reading a window (nothing writes an outcome). The app restarts;
   the new worker waits for the dead instance's lease, recovers the job to `paused` (`worker_interrupted`) with a
   truthful reason, removes the dead attempt's scratch and, after the analyst resumes, reads only the missing
   windows. One claim per instance, no window committed twice, counts equal the export.
2. Clean shutdown mid-run: the worker is stopped while a window is being read; the job pauses (`worker_stopped`)
   with the window in flight left uncommitted (observed: abandoned, not finished, then read again on resume) and
   the lease is released, so the restarted app's worker starts at once.
3. Findings are idempotent across restarts: keeping the same candidate with the same key after a restart returns
   the same finding; a restarted worker never picks up a finished job.

Structural fixtures only (see _acceptance_world)."""

import threading
import time
from datetime import UTC, datetime

import pytest
from _acceptance_world import DAYS, SUBJECTS, Crash, at, build, expected
from _worker_support import Clock

pytestmark = pytest.mark.acceptance

A = SUBJECTS[:2]


def _claims(w, job) -> list[str]:
    with w.db.transaction() as conn:
        return [r[0] for r in conn.execute(
            "SELECT actor FROM audit WHERE action = 'job.claim' AND object_id = ? ORDER BY id", (job,))]


def test_killed_worker_is_recovered_once_and_resumes_without_duplicates(tmp_path):
    w = build(tmp_path)
    clock = Clock(datetime.now(UTC))
    first = w.new_worker(clock=clock, instance_id="worker-1")
    assert first.startup()
    case = w.case("user-a")
    job = w.launch("user-a", case, w.scope("user-a", case))[0]
    w.flaky.crash_days = {at(4).date()}
    with pytest.raises(Crash):
        first.run_once()
    row = w.job(job)
    assert (row["state"], row["lease_owner"], row["windows_committed"]) == ("running", "worker-1", 4)
    leftover = w.settings.scratch_dir / row["run_id"]
    leftover.mkdir(parents=True, exist_ok=True)  # what a killed process leaves behind (no cleanup ran)
    (leftover / "spill.tmp").write_bytes(b"x")

    w.restart(clean=False)
    w.flaky.crash_days = set()
    second = w.new_worker(clock=clock, instance_id="worker-2")
    assert not second.startup()  # the dead instance's lease is still live: no second worker runs anything
    assert w.get(f"/investigations/{job}/progress", "user-a")["state"] == "running"
    clock.advance(w.settings.worker_lease_seconds + 1)
    assert second.startup()
    progress = w.get(f"/investigations/{job}/progress", "user-a")
    assert (progress["state"], progress["error_code"], progress["windows_committed"]) == (
        "paused", "worker_interrupted", 4)
    assert progress["reason"].startswith("interrupted: worker stopped during run; 4 of 8 windows committed")
    assert not leftover.exists()
    assert second.recover() == 0  # recovery happens once
    assert w.count("SELECT count(*) FROM audit WHERE action = 'job.recover' AND object_id = ?", job) == 1

    reads = w.flaky.calls["stream_pages"]
    w.resume("user-a", job)
    assert w.run(job, second)["state"] == "complete"
    assert w.flaky.calls["stream_pages"] - reads == DAYS - 4
    assert _claims(w, job) == ["worker-1", "worker-2"]
    assert w.count("SELECT count(*) FROM checkpoints WHERE job_id = ?", job) == DAYS
    cov = w.get(f"/investigations/{job}/coverage", "user-a")["windows"]
    assert [(x["state"], x["events"]) for x in cov] == [("examined", expected(A, d)) for d in range(DAYS)]
    assert not first.heartbeat()  # the superseded instance cannot renew


def test_clean_shutdown_pauses_at_the_window_boundary_and_restart_resumes(tmp_path):
    w = build(tmp_path)
    case = w.case("user-a")
    job = w.launch("user-a", case, w.scope("user-a", case))[0]
    entered, release = threading.Event(), threading.Event()
    w.flaky.hold = {at(2).date(): (entered, release)}
    worker = w.new_worker(instance_id="worker-1")
    worker.start_thread()
    assert entered.wait(60), "the worker never reached the held window"
    stopper = threading.Thread(target=worker.stop, kwargs={"timeout": 60})
    stopper.start()
    time.sleep(0.2)
    release.set()  # the window in flight completes; the stop takes effect at the next boundary
    stopper.join(60)
    row = w.job(job)
    assert (row["state"], row["error_code"], row["lease_owner"]) == ("paused", "worker_stopped", None)
    # the window in flight is abandoned uncommitted (never half-counted) and read again on resume
    assert row["windows_committed"] == 2
    assert row["reason"] == "stopped (worker_stopped); 2 of 8 windows committed; resume skips committed windows"
    tl = w.get(f"/investigations/{job}/timeline", "user-a")["days"]
    assert [d["events"] for d in tl] == [expected(A, 0), expected(A, 1)] + [None] * (DAYS - 2)
    with w.db.transaction() as conn:
        assert conn.execute("SELECT instance_id FROM worker_lease").fetchone()[0] is None

    w.flaky.hold = {}
    w.restart()
    reads = w.flaky.calls["stream_pages"]
    w.resume("user-a", job)
    assert w.run(job)["state"] == "complete"  # the new worker starts at once: the lease was released
    assert w.flaky.calls["stream_pages"] - reads == DAYS - 2
    assert w.count("SELECT count(*) FROM checkpoints WHERE job_id = ?", job) == DAYS


def test_findings_and_finished_jobs_are_idempotent_across_restarts(tmp_path):
    w = build(tmp_path)
    case = w.case("user-a")
    job = w.launch("user-a", case, w.scope("user-a", case))[0]
    assert w.run(job)["state"] == "complete"
    cid = w.get(f"/investigations/{job}/candidates", "user-a")["candidates"][0]["candidate"]["candidate_id"]
    link = w.get(f"/investigations/{job}/events", "user-a", window="2026-01-06", limit=1)["events"][0]["link"]
    body = {"candidate_id": cid, "reason": "reason-f",
            "evidence": [{k: link[k] for k in ("source_id", "source_event_id", "raw_locator")}]}
    r1 = w.call("POST", f"/investigations/{job}/findings", "user-a", headers={"Idempotency-Key": "f-1"}, json=body)
    assert r1.status_code == 201
    w.restart()
    r2 = w.call("POST", f"/investigations/{job}/findings", "user-a", headers={"Idempotency-Key": "f-1"}, json=body)
    assert r2.status_code == 200 and r2.json()["finding"]["finding_id"] == r1.json()["finding"]["finding_id"]
    assert w.count("SELECT count(DISTINCT id) FROM findings") == 1
    worker = w.new_worker(instance_id="worker-2")
    assert worker.startup() and worker.run_once() is None  # nothing to claim: a finished job is never re-run
    assert w.job(job)["state"] == "complete" and _claims(w, job) == [_claims(w, job)[0]]
