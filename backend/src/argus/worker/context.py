"""What a job runner sees: `JobContext`, the runner registration type and the stop signals it may raise.

A runner is `Runner(run=fn, needs_scratch=...)` where `fn(ctx) -> Outcome`. Pattern for window-based work:

    def run(ctx: JobContext) -> Outcome:
        windows = plan_windows(ctx.plan)
        ctx.set_windows_total(len(windows))            # only when the total is measured
        for w in windows:
            ctx.raise_if_cancelled()                    # between windows: cancel, shutdown, lost lease
            if ctx.is_committed(w):
                continue                                # resume skips committed windows
            ...write spill files under ctx.scratch_dir, then ctx.check_scratch()...
            ctx.spend("queries", 1)                     # durable; never reset by resume
            ctx.commit_window(w, {"rows": n})           # atomic with the checkpoint, fenced by the lease
        return Outcome.complete()

Raise `BudgetExhausted` to stop with partial results, `JobPaused(code)` to pause (e.g. memory limit) and
`JobFailed(code)` for a known failure. Any other exception fails the job with code runner_error. Exception
messages are never logged or stored; only codes and type names are.
"""

import json
import os
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from argus import perf
from argus.contracts import JobState, RunPlan
from argus.db import Database, retention_expiry, ts
from argus.jobs.budgets import effective_plan

from .logs import event

if TYPE_CHECKING:
    from argus.settings import Settings

    from . import Worker


class JobStop(Exception):
    """Base for signals that end a run. `code` is a stable machine code; messages are not recorded."""

    code = "stopped"

    def __init__(self, code: str | None = None):
        super().__init__(code or self.code)
        if code:
            self.code = code


class Cancelled(JobStop):
    code = "cancelled"


class Interrupted(JobStop):
    """The worker is shutting down; the job pauses at its last committed window."""

    code = "worker_stopped"


class LeaseLost(JobStop):
    """This worker no longer owns the job. Stop without touching its state or scratch."""

    code = "lease_lost"


class ScratchQuotaExceeded(JobStop):
    code = "scratch_quota_exceeded"

    def __init__(self, used: int, limit: int, scope: str):
        super().__init__()
        self.used, self.limit, self.scope = used, limit, scope


class BudgetExhausted(JobStop):
    code = "budget_exhausted"


class JobPaused(JobStop):
    code = "paused"


class JobFailed(JobStop):
    code = "runner_error"


@dataclass(frozen=True)
class Outcome:
    state: JobState
    note: str | None = None  # fixed text or counts only; never record content

    @classmethod
    def complete(cls, note: str | None = None) -> "Outcome":
        return cls(JobState.complete, note)

    @classmethod
    def partial(cls, note: str) -> "Outcome":
        return cls(JobState.partial, note)


@dataclass(frozen=True)
class Runner:
    run: Callable[["JobContext"], Outcome]
    needs_scratch: bool = True


@dataclass(frozen=True)
class Window:
    """A durable unit of work: one source over a half-open UTC interval."""

    source_id: str
    start: datetime
    end: datetime

    @property
    def key(self) -> tuple[str, str]:
        return self.source_id, ts(self.start)


Meta = Mapping[str, int | float | bool | None]
ANALYST_PAUSED = "analyst_paused"


@dataclass(frozen=True)
class SubjectCoverage:
    """One subject's coverage of a committed window (05C): state code, measured events (None unless
    examined) and reason code. Never record values."""

    subject_ref: str
    state: str
    events: int | None = None
    reason: str | None = None


@dataclass(frozen=True)
class Checkpoint:
    """A committed window as stored: its cursor (opaque, e.g. a source snapshot marker) and count metadata."""

    window: Window
    cursor: str | None
    meta: Mapping[str, int | float | bool | None]


def dir_bytes(path: Path) -> int:
    """Measured bytes of regular files under `path` (symlinks are not followed)."""
    total = 0
    for root, _dirs, names in os.walk(path):
        for name in names:
            try:
                st = os.lstat(os.path.join(root, name))
            except FileNotFoundError:
                continue
            total += st.st_size
    return total


class JobContext:
    def __init__(self, worker: "Worker", row: sqlite3.Row, plan: RunPlan, scratch: Path | None):
        self._worker = worker
        self.job_id: str = row["id"]
        self.kind: str = row["kind"]
        self.attempt: int = row["attempt"]
        with worker.db.transaction() as conn:
            # 05C: the latest analyst budget revision applies from this start (the stored plan is unchanged)
            self.plan = effective_plan(conn, self.job_id, plan)
        self.run_id = plan.run_id
        self._scratch = scratch

    @property
    def settings(self) -> "Settings":
        """The worker's settings (e.g. for the deployment key under state_dir)."""
        return self._worker.settings

    @property
    def db(self) -> Database:
        """The state database, for reading this job's own durable rows (e.g. its committed window features)."""
        return self._worker.db

    # Scratch --------------------------------------------------------------------------------------------

    @property
    def scratch_dir(self) -> Path:
        """Private directory <scratch_dir>/<run_id> (0700), removed when the run ends, pauses or is recovered."""
        if self._scratch is None:
            raise RuntimeError("runner was registered with needs_scratch=False")
        return self._scratch

    def check_scratch(self) -> int:
        """Measure scratch use; raise ScratchQuotaExceeded over the per-job or total quota. Returns job bytes."""
        s = self._worker.settings
        used = dir_bytes(self.scratch_dir)
        perf.peak(perf.SCRATCH_JOB, used)  # 19A: measured peak, recorded before the quota decision
        if used > s.scratch_quota_bytes:
            raise ScratchQuotaExceeded(used, s.scratch_quota_bytes, "job")
        total = dir_bytes(Path(s.scratch_dir))
        perf.peak(perf.SCRATCH_TOTAL, total)
        if total > s.scratch_total_bytes:
            raise ScratchQuotaExceeded(total, s.scratch_total_bytes, "total")
        return used

    def scratch_headroom(self) -> tuple[int, int, str]:
        """(bytes this job may still write, the quota that binds, "job" or "total"): the smaller of the per-job
        quota minus this job's measured scratch and the total quota minus every job's measured scratch. Raises
        ScratchQuotaExceeded when already over either (as check_scratch). Used to cap DuckDB temp files."""
        s = self._worker.settings
        used = self.check_scratch()
        total = dir_bytes(Path(s.scratch_dir))
        job_left, total_left = s.scratch_quota_bytes - used, s.scratch_total_bytes - total
        if job_left <= total_left:
            return max(0, job_left), s.scratch_quota_bytes, "job"
        return max(0, total_left), s.scratch_total_bytes, "total"

    # Stop signals ---------------------------------------------------------------------------------------

    @property
    def cancelled(self) -> bool:
        """True when the run should stop (cancel request, worker shutdown or lost lease)."""
        try:
            self.raise_if_cancelled()
        except JobStop:
            return True
        return False

    def raise_if_cancelled(self) -> None:
        """Call between windows. Renews the lease; raises LeaseLost, Cancelled, JobPaused (an analyst pause
        request, code analyst_paused) or Interrupted."""
        if not self._worker.heartbeat():
            raise LeaseLost
        with self._worker.db.transaction() as conn:
            row = conn.execute("SELECT state, lease_owner, cancel_requested_at, pause_requested_at FROM jobs "
                               "WHERE id = ?", (self.job_id,)).fetchone()
        if row["state"] != JobState.running or row["lease_owner"] != self._worker.instance_id:
            raise LeaseLost
        if row["cancel_requested_at"] is not None:
            raise Cancelled
        if row["pause_requested_at"] is not None:
            raise JobPaused(ANALYST_PAUSED)
        if self._worker.stopping:
            raise Interrupted

    # Durable progress -----------------------------------------------------------------------------------

    def committed(self) -> frozenset[tuple[str, str]]:
        """Keys (source_id, window start) of windows committed by any attempt of this job."""
        with self._worker.db.transaction() as conn:
            rows = conn.execute("SELECT source_id, window_start FROM checkpoints WHERE job_id = ?",
                                (self.job_id,)).fetchall()
        return frozenset((r[0], r[1]) for r in rows)

    def is_committed(self, window: Window) -> bool:
        return window.key in self.committed()

    def commit_window(self, window: Window, meta: Meta, cursor: str | None = None,
                      subjects: Sequence[SubjectCoverage] = (),
                      on_commit: Callable[[sqlite3.Connection], None] | None = None) -> bool:
        """Atomically record a finished window with its result counts and advance measured progress.

        `subjects` (05C, optional): per-subject coverage of the window, stored with the checkpoint and deleted
        with it. `on_commit` (optional): writes rows that belong to the checkpoint (e.g. the window's durable
        features, 21A-D1) on the same connection, inside the same transaction, after the checkpoint row exists.
        Fenced by the job and worker leases (raises LeaseLost). Returns False if the window was already
        committed (nothing changes, nothing is double counted, `on_commit` is not called).
        """
        for key, value in meta.items():
            if not key.isidentifier() or not (value is None or isinstance(value, (bool, int, float))):
                raise ValueError("window metadata holds named counts only")
        w = self._worker
        now = w.clock()
        with w.db.transaction() as conn:
            if conn.execute("SELECT 1 FROM checkpoints WHERE job_id = ? AND source_id = ? AND window_start = ?",
                            (self.job_id, *window.key)).fetchone():
                return False
            cur = conn.execute(
                "UPDATE jobs SET windows_committed = windows_committed + 1, lease_expires_at = ?, updated_at = ? "
                "WHERE id = ? AND state = ? AND lease_owner = ? AND "
                "EXISTS (SELECT 1 FROM worker_lease WHERE instance_id = ?)",
                (ts(now + w.lease), ts(now), self.job_id, JobState.running, w.instance_id, w.instance_id))
            if cur.rowcount != 1:
                raise LeaseLost
            conn.execute("INSERT INTO checkpoints (job_id, source_id, window_start, window_end, cursor, committed_at, "
                         "expires_at, meta_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (self.job_id, window.source_id, ts(window.start), ts(window.end), cursor, ts(now),
                          retention_expiry(conn, "checkpoints", now), json.dumps(dict(meta), sort_keys=True)))
            conn.executemany("INSERT INTO checkpoint_subjects (job_id, source_id, window_start, subject_ref, state, "
                             "events, reason) VALUES (?, ?, ?, ?, ?, ?, ?)",
                             [(self.job_id, *window.key, s.subject_ref, s.state, s.events, s.reason)
                              for s in subjects])
            if on_commit is not None:
                on_commit(conn)
        return True

    def record_window_gap(self, window: Window, cause: str, code: str | None = None) -> None:
        """09C: why a window was left uncommitted this attempt ('budget' with the budget name, or 'failed' with
        a payload-free failure code). Replaces an earlier attempt's record; readers ignore committed windows."""
        with self._worker.db.transaction() as conn:
            conn.execute("INSERT INTO window_gaps (job_id, source_id, window_start, window_end, cause, code, attempt, "
                         "recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (job_id, source_id, window_start) "
                         "DO UPDATE SET window_end = excluded.window_end, cause = excluded.cause, "
                         "code = excluded.code, attempt = excluded.attempt, recorded_at = excluded.recorded_at",
                         (self.job_id, *window.key, ts(window.end), cause, code, self.attempt,
                          ts(self._worker.clock())))

    def checkpoints(self, source_id: str) -> list["Checkpoint"]:
        """Committed windows of one source (any attempt), ordered by start, with their cursor and counts."""
        with self._worker.db.transaction() as conn:
            rows = conn.execute("SELECT window_start, window_end, cursor, meta_json FROM checkpoints "
                                "WHERE job_id = ? AND source_id = ? ORDER BY window_start",
                                (self.job_id, source_id)).fetchall()
        return [Checkpoint(Window(source_id, datetime.fromisoformat(r[0]), datetime.fromisoformat(r[1])), r[2],
                           json.loads(r[3]) if r[3] else {}) for r in rows]

    def uncommit_window(self, window: Window) -> bool:
        """Remove a committed window so it is processed again (e.g. its source snapshot changed). Fenced by the
        leases like commit_window. Returns False if it was not committed."""
        w = self._worker
        now = w.clock()
        with w.db.transaction() as conn:
            if conn.execute("SELECT 1 FROM checkpoints WHERE job_id = ? AND source_id = ? AND window_start = ?",
                            (self.job_id, *window.key)).fetchone() is None:
                return False
            cur = conn.execute(
                "UPDATE jobs SET windows_committed = windows_committed - 1, lease_expires_at = ?, updated_at = ? "
                "WHERE id = ? AND state = ? AND lease_owner = ? AND windows_committed > 0 AND "
                "EXISTS (SELECT 1 FROM worker_lease WHERE instance_id = ?)",
                (ts(now + w.lease), ts(now), self.job_id, JobState.running, w.instance_id, w.instance_id))
            if cur.rowcount != 1:
                raise LeaseLost
            conn.execute("DELETE FROM checkpoints WHERE job_id = ? AND source_id = ? AND window_start = ?",
                         (self.job_id, *window.key))
        return True

    def set_windows_total(self, total: int) -> None:
        """Record a measured window total. Leave unset when unknown; never estimate it."""
        if total < 0:
            raise ValueError("total must be a measured non-negative count")
        with self._worker.db.transaction() as conn:
            conn.execute("UPDATE jobs SET windows_total = ? WHERE id = ? AND lease_owner = ?",
                         (total, self.job_id, self._worker.instance_id))

    # Budget counters (durable across attempts) ----------------------------------------------------------

    def spend(self, name: str, amount: int) -> int:
        """Add spent budget (queries, bytes, rows, tokens...). Recorded even if the window later fails."""
        if amount < 0 or not name.isidentifier():
            raise ValueError("spend a non-negative amount under an identifier name")
        with self._worker.db.transaction() as conn:
            conn.execute("INSERT INTO job_usage (job_id, name, amount) VALUES (?, ?, ?) "
                         "ON CONFLICT (job_id, name) DO UPDATE SET amount = amount + excluded.amount",
                         (self.job_id, name, amount))
        return self.spent(name)

    def spent(self, name: str) -> int:
        return self.usage().get(name, 0)

    def usage(self) -> dict[str, int]:
        with self._worker.db.transaction() as conn:
            rows = conn.execute("SELECT name, amount FROM job_usage WHERE job_id = ?", (self.job_id,)).fetchall()
        return {r[0]: r[1] for r in rows}

    def record_source_contact(self, source_id: str, failure: str | None = None) -> None:
        """Source status (04D): the source answered (failure None) or failed with a payload-free code. Kept per
        configured source, not per job; unknown source ids are ignored."""
        from argus.db.source_status import record_contact

        with self._worker.db.transaction() as conn:
            record_contact(conn, source_id, "pipeline", self._worker.clock(), failure)

    def measure(self, stage: str, source_id: str | None = None, **counts: int | None):
        """Time a block as one observation of `stage` (19A, argus.perf): `with ctx.measure("analytics"): ...`.
        Keyword counts: rows, nbytes. A no-op outside a measured attempt."""
        return perf.measure(stage, source_id, **counts)

    def log(self, name: str, **fields: object) -> None:
        """Structured, payload-safe log line tagged with the job id (see argus.worker.logs)."""
        event(name, job_id=self.job_id, **fields)
