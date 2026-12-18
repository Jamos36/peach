"""Bounded background worker (P-002: one active worker) with leases, scratch quotas, cancellation and cleanup.

Default deployment: started in-process by the API lifespan (`ARGUS_WORKER_IN_PROCESS`, default true). Run
`python -m argus.worker` instead with ARGUS_WORKER_IN_PROCESS=false. Either way at most one worker is active:

- Worker lease: a single `worker_lease` row. An instance (uuid per process start) must hold it to claim, run
  or recover jobs. A second process, or a restart after a crash, waits until the holder releases it or its
  lease expires (`ARGUS_WORKER_LEASE_SECONDS`). Heartbeats renew it.
- Job lease: claiming is one UPDATE guarded on state='queued', the job lease and the worker lease. Every
  later write (checkpoint, outcome) is fenced on both leases, so a superseded worker cannot write.
- Recovery: after acquiring the worker lease, running jobs owned by anyone else are recovered exactly once:
  scratch removed, then paused (or cancelled when a cancel was requested) with a measured-progress note.
  Resume (paused -> queued) skips committed windows.
- Scratch: <scratch_dir>/<run_id> (0700) exists only while a run holds its lease; it is removed at every end
  of a run. Startup removes directories of known runs not running under this worker; unknown entries are
  left alone and counted. Jobs needing scratch are not started until both quotas are configured.
- Logs: argus.worker.logs; fixed event names, whitelisted fields, exception type names only.

Runners register per job kind: `register_runner("kind", Runner(run=fn, needs_scratch=True))`; see
argus.worker.context for the runner API.
"""

import shutil
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from pathlib import Path

from argus.contracts import JobState, RunPlan, transition
from argus.db import Database, audit, now_utc, purge_expired, ts
from argus.jobs import progress_note
from argus.perf import measured_job
from argus.settings import Settings

from .context import (
    ANALYST_PAUSED,
    BudgetExhausted,
    Cancelled,
    Checkpoint,
    Interrupted,
    JobContext,
    JobFailed,
    JobPaused,
    JobStop,
    LeaseLost,
    Outcome,
    Runner,
    ScratchQuotaExceeded,
    SubjectCoverage,
    Window,
    dir_bytes,
)
from .logs import event

__all__ = [
    "ANALYST_PAUSED", "RUNNERS", "BudgetExhausted", "Cancelled", "Checkpoint", "Interrupted", "JobContext",
    "JobFailed", "JobPaused", "JobStop", "LeaseLost", "Outcome", "Runner", "ScratchQuotaExceeded",
    "SubjectCoverage", "Window", "Worker", "dir_bytes", "register_runner",
]

RUNNERS: dict[str, Runner] = {}


def register_runner(kind: str, runner: Runner) -> None:
    """Register the runner for a job kind (04A pipeline, 07C inference, ...). One runner per kind."""
    if kind in RUNNERS and RUNNERS[kind] is not runner:
        raise ValueError(f"a runner is already registered for kind {kind!r}")
    RUNNERS[kind] = runner


_LEASED = "EXISTS (SELECT 1 FROM worker_lease WHERE instance_id = ?)"


class Worker:
    def __init__(self, settings: Settings, db: Database, runners: Mapping[str, Runner] | None = None,
                 clock: Callable[[], datetime] = now_utc, instance_id: str | None = None):
        self.settings, self.db, self.clock = settings, db, clock
        self.runners = RUNNERS if runners is None else runners
        self.instance_id = instance_id or f"worker-{uuid.uuid4().hex}"
        self.lease = timedelta(seconds=settings.worker_lease_seconds)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    @property
    def quotas_configured(self) -> bool:
        return self.settings.scratch_quota_bytes is not None and self.settings.scratch_total_bytes is not None

    def _scratch(self, run_id: str) -> Path:
        return Path(self.settings.scratch_dir) / run_id

    # Worker lease ---------------------------------------------------------------------------------------

    def acquire(self) -> bool:
        """Take the single worker lease if it is free, expired or already ours."""
        now = self.clock()
        with self.db.transaction() as conn:
            got = conn.execute(
                "UPDATE worker_lease SET instance_id = ?, acquired_at = CASE WHEN instance_id IS ? THEN acquired_at "
                "ELSE ? END, heartbeat_at = ?, lease_expires_at = ? WHERE id = 1 AND "
                "(instance_id IS NULL OR instance_id = ? OR lease_expires_at <= ?)",
                (self.instance_id, self.instance_id, ts(now), ts(now), ts(now + self.lease), self.instance_id,
                 ts(now))).rowcount == 1
        event("worker.lease_acquired" if got else "worker.lease_held", worker_id=self.instance_id)
        return got

    def heartbeat(self) -> bool:
        """Renew the worker lease and this worker's job leases. False when another instance took over."""
        now = self.clock()
        expires = ts(now + self.lease)
        with self.db.transaction() as conn:
            if conn.execute("UPDATE worker_lease SET heartbeat_at = ?, lease_expires_at = ? "
                            "WHERE id = 1 AND instance_id = ?", (ts(now), expires, self.instance_id)).rowcount != 1:
                return False
            conn.execute("UPDATE jobs SET lease_expires_at = ? WHERE state = ? AND lease_owner = ?",
                         (expires, JobState.running, self.instance_id))
        return True

    def release(self) -> None:
        with self.db.transaction() as conn:
            conn.execute("UPDATE worker_lease SET instance_id = NULL, lease_expires_at = NULL "
                         "WHERE id = 1 AND instance_id = ?", (self.instance_id,))
        event("worker.lease_released", worker_id=self.instance_id)

    # Startup: recovery and scratch cleanup -------------------------------------------------------------

    def startup(self) -> bool:
        """Acquire the lease, recover jobs left running by earlier instances and clean scratch."""
        if not self.acquire():
            return False
        self.recover()
        self.clean_scratch()
        return True

    def recover(self, own: bool = False) -> int:
        """Recover running jobs not owned by this instance (it holds the worker lease, so their owner is gone
        or superseded); with `own`, also this instance's (only when none of its jobs is executing). Each job is
        recovered once: the update is guarded on its old owner."""
        recovered = 0
        with self.db.transaction() as conn:
            rows = conn.execute("SELECT * FROM jobs WHERE state = ? AND (lease_owner IS NOT ? OR ?)",
                                (JobState.running, self.instance_id, own)).fetchall()
        for row in rows:
            shutil.rmtree(self._scratch(row["run_id"]), ignore_errors=True)
            progress = progress_note(row["windows_committed"], row["windows_total"])
            if row["cancel_requested_at"] is not None:
                target, code, note = JobState.cancelled, None, f"cancelled; worker stopped during run; {progress}"
            else:
                target, code = JobState.paused, "worker_interrupted"
                note = f"interrupted: worker stopped during run; {progress}; resume skips committed windows"
            now = ts(self.clock())
            with self.db.transaction() as conn:
                n = conn.execute(f"UPDATE jobs SET state = ?, reason = ?, error_code = ?, lease_owner = NULL, "
                                 f"lease_expires_at = NULL, updated_at = ? WHERE id = ? AND state = ? AND "
                                 f"lease_owner IS ? AND {_LEASED}",
                                 (target, note, code, now, row["id"], JobState.running, row["lease_owner"],
                                  self.instance_id)).rowcount
                if n:
                    audit(conn, self.instance_id, "job.recover", "job", row["id"], target)
            recovered += n
            if n:
                event("job.recovered", worker_id=self.instance_id, job_id=row["id"], state=target,
                      windows=row["windows_committed"])
        return recovered

    def clean_scratch(self) -> int:
        """Remove scratch directories of known runs that are not running under this worker."""
        base = Path(self.settings.scratch_dir)
        if not base.is_dir():
            return 0
        with self.db.transaction() as conn:
            known = {r["run_id"]: r for r in conn.execute("SELECT run_id, state, lease_owner FROM jobs")}
        removed = skipped = 0
        for entry in base.iterdir():
            row = known.get(entry.name)
            if row is None or entry.is_symlink() or not entry.is_dir():
                skipped += 1
                continue
            if row["state"] == JobState.running and row["lease_owner"] == self.instance_id:
                continue
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1
        event("worker.scratch_cleaned", worker_id=self.instance_id, removed=removed, skipped=skipped)
        return removed

    def purge(self) -> int:
        with self.db.transaction() as conn:
            counts = purge_expired(conn, self.clock())
        event("worker.purged", worker_id=self.instance_id, count=sum(counts.values()))
        return sum(counts.values())

    # Claim and run -------------------------------------------------------------------------------------

    def _hold(self, conn, job_id: str, code: str, note: str) -> None:
        """queued -> paused for a job this worker cannot start; nothing ran."""
        conn.execute(f"UPDATE jobs SET state = ?, reason = ?, error_code = ?, updated_at = ? "
                     f"WHERE id = ? AND state = ? AND {_LEASED}",
                     (JobState.paused, note, code, ts(self.clock()), job_id, JobState.queued, self.instance_id))
        event("job.not_started", worker_id=self.instance_id, job_id=job_id, error_code=code)

    def _claim(self) -> tuple[Runner, sqlite3.Row] | None:
        now = self.clock()
        with self.db.transaction() as conn:
            candidates = conn.execute("SELECT id, kind FROM jobs WHERE state = ? ORDER BY created_at, id",
                                      (JobState.queued,)).fetchall()
            for cand in candidates:
                runner = self.runners.get(cand["kind"])
                if runner is None:
                    self._hold(conn, cand["id"], "runner_unavailable", "no runner is available for this job kind")
                    continue
                if runner.needs_scratch and not self.quotas_configured:
                    self._hold(conn, cand["id"], "scratch_quota_unset",
                               "scratch quotas are not configured (ARGUS_SCRATCH_QUOTA_BYTES, "
                               "ARGUS_SCRATCH_TOTAL_BYTES); not started")
                    continue
                claimed = conn.execute(
                    "UPDATE jobs SET state = ?, lease_owner = ?, lease_expires_at = ?, reason = NULL, "
                    "error_code = NULL, pause_requested_at = NULL, attempt = attempt + (last_started_at IS NOT NULL), last_started_at = ?, "
                    "updated_at = ? WHERE id = ? AND state = ? AND (lease_owner IS NULL OR lease_expires_at <= ?) "
                    "AND EXISTS (SELECT 1 FROM worker_lease WHERE instance_id = ? AND lease_expires_at > ?)",
                    (JobState.running, self.instance_id, ts(now + self.lease), ts(now), ts(now), cand["id"],
                     JobState.queued, ts(now), self.instance_id, ts(now))).rowcount
                if claimed:
                    audit(conn, self.instance_id, "job.claim", "job", cand["id"], "granted", now)
                    return runner, conn.execute("SELECT * FROM jobs WHERE id = ?", (cand["id"],)).fetchone()
                if not conn.execute("SELECT 1 FROM worker_lease WHERE instance_id = ?",
                                    (self.instance_id,)).fetchone():
                    return None
        return None

    def run_once(self) -> str | None:
        """Claim and run at most one queued job to its outcome. Returns the job id, or None if nothing ran."""
        if self.stopping or not self.heartbeat():
            return None
        claimed = self._claim()
        if claimed is None:
            return None
        runner, row = claimed
        self._execute(runner, row)
        return row["id"]

    def _execute(self, runner: Runner, row) -> None:
        started = time.monotonic()
        scratch = self._scratch(row["run_id"]) if runner.needs_scratch else None
        event("job.started", worker_id=self.instance_id, job_id=row["id"], kind=row["kind"],
              attempt=row["attempt"])
        target, code, note = JobState.failed, "runner_error", None
        lease_lost = False
        try:
            plan = RunPlan.model_validate_json(row["plan_json"])
            if plan.run_id != row["run_id"]:
                raise JobFailed("invalid_plan")
            if scratch is not None:
                scratch.parent.mkdir(parents=True, exist_ok=True)
                scratch.mkdir(mode=0o700, exist_ok=True)
                scratch.chmod(0o700)
            with measured_job(self.db, row["id"], row["attempt"], self.clock):  # 19A: timings and peaks only
                outcome = runner.run(JobContext(self, row, plan, scratch))
            if not isinstance(outcome, Outcome) or outcome.state not in (JobState.complete, JobState.partial):
                raise JobFailed("invalid_outcome")
            target, code, note = outcome.state, None, outcome.note
        except LeaseLost:
            lease_lost = True  # another instance owns the job now; its recovery handles state and scratch
        except Cancelled:
            target, code = JobState.cancelled, None
        except Interrupted as e:
            target, code = JobState.paused, e.code
        except ScratchQuotaExceeded as e:
            target, code = JobState.paused, e.code
            note = f"scratch quota exceeded: {e.used} bytes measured, {e.scope} limit {e.limit} bytes"
        except BudgetExhausted as e:
            target, code = JobState.partial, e.code
        except JobPaused as e:
            target, code = JobState.paused, e.code
        except JobFailed as e:
            code = e.code
        except Exception as e:  # noqa: BLE001 - any runner failure fails the job; only the type name is logged
            event("job.runner_error", 40, worker_id=self.instance_id, job_id=row["id"],
                  error_type=type(e).__name__)
        finally:
            if scratch is not None and not lease_lost:
                shutil.rmtree(scratch, ignore_errors=True)  # before the lease is released
        if lease_lost:
            event("job.lease_lost", 30, worker_id=self.instance_id, job_id=row["id"])
            return
        self._finish(row, target, code, note, started)

    def _finish(self, row, target: JobState, code: str | None, note: str | None, started: float) -> None:
        now = ts(self.clock())
        with self.db.transaction() as conn:
            cur = conn.execute("SELECT windows_committed, windows_total, cancel_requested_at FROM jobs "
                               "WHERE id = ?", (row["id"],)).fetchone()
            windows = cur["windows_committed"]
            progress = progress_note(windows, cur["windows_total"])
            if cur["cancel_requested_at"] is not None and target != JobState.failed:
                target, code, note = JobState.cancelled, None, None
            if target == JobState.partial and windows == 0:
                target = JobState.paused  # nothing to keep: a partial result needs committed windows
            if target == JobState.complete:
                text = note or progress
            elif target == JobState.cancelled:
                text = f"cancelled after {progress}"
            elif target == JobState.failed:
                text = f"failed ({code}) after {progress}"
            else:
                text = f"{note or f'stopped ({code})'}; {progress}"
                if target == JobState.paused:
                    text += "; resume skips committed windows"
            transition(JobState.running, target)
            n = conn.execute(f"UPDATE jobs SET state = ?, reason = ?, error_code = ?, lease_owner = NULL, "
                             f"lease_expires_at = NULL, updated_at = ? WHERE id = ? AND state = ? AND "
                             f"lease_owner = ? AND {_LEASED}",
                             (target, text, code, now, row["id"], JobState.running, self.instance_id,
                              self.instance_id)).rowcount
            if n:
                audit(conn, self.instance_id, "job.finish", "job", row["id"], target)
        if n:
            event("job.finished", worker_id=self.instance_id, job_id=row["id"], state=target, windows=windows,
                  error_code=code, duration_ms=round((time.monotonic() - started) * 1000))
        else:
            event("job.lease_lost", 30, worker_id=self.instance_id, job_id=row["id"])

    # Loop -----------------------------------------------------------------------------------------------

    def run_forever(self) -> None:
        """Wait for the worker lease, then claim jobs until stop(). Heartbeats run on a side thread.

        An error in one iteration (e.g. `database is locked`) is logged by type name and retried after a poll
        interval. Whatever ends the loop, the heartbeat thread stops and the lease is released, so a stuck
        worker never keeps renewing leases it no longer uses."""
        poll = self.settings.worker_poll_seconds
        try:
            while not self._stop.is_set():
                try:
                    acquired = self.startup()
                except Exception as e:  # noqa: BLE001 - logged by type name; retried
                    self._loop_error(e)
                    continue
                if not acquired:
                    self._stop.wait(poll)
                    continue
                threading.Thread(target=self._beat, name="argus-worker-heartbeat", daemon=True).start()
                last_purge = float("-inf")
                while not self._stop.is_set():
                    try:
                        if not self.heartbeat():
                            break
                        if time.monotonic() - last_purge >= self.settings.purge_interval_seconds:
                            self.purge()
                            last_purge = time.monotonic()
                        # Nothing runs between iterations, so a job still running under this worker was left
                        # behind by a failed iteration.
                        self.recover(own=True)
                        if self.run_once() is None:
                            self._stop.wait(poll)
                    except Exception as e:  # noqa: BLE001 - logged by type name; retried
                        self._loop_error(e)
        finally:
            self._stop.set()  # ends the heartbeat thread
            self.release()

    def _loop_error(self, e: Exception) -> None:
        event("worker.loop_error", 40, worker_id=self.instance_id, error_type=type(e).__name__)
        self._stop.wait(self.settings.worker_poll_seconds)

    def _beat(self) -> None:
        interval = self.settings.worker_lease_seconds / 3
        while not self._stop.wait(interval):
            if not self.heartbeat():
                event("worker.lease_lost", 30, worker_id=self.instance_id)
                return

    def start_thread(self) -> threading.Thread:
        self._thread = threading.Thread(target=self.run_forever, name="argus-worker", daemon=True)
        self._thread.start()
        return self._thread

    def stop(self, timeout: float | None = None) -> None:
        """Ask the loop to stop: the running job pauses at its next stop check (between source calls and pages,
        not only between windows) and the lease is released. Committed windows are kept; the in-flight window is
        abandoned uncommitted and read again on resume. If the runner does not yield in time the process may
        exit; the next start recovers the job."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
