"""Job records: creation with idempotency keys, scoped listing, contract-checked state changes and cancellation.

States the worker owns (running and its outcomes) are written only by argus.worker under a lease.
"""

import hashlib
import sqlite3
import uuid
from datetime import datetime

from argus.contracts import IllegalTransition, JobRecord, JobState, RunPlan, config_hash, transition
from argus.db import now_utc, ts


class IdempotencyConflict(Exception):
    """The key was already used by this caller for a different request."""


class RunIdConflict(Exception):
    """Another job already uses this run_id (run ids name the job's scratch directory)."""


# Targets only the worker may set: they require holding the job lease.
WORKER_OWNED = frozenset({JobState.running, JobState.complete, JobState.partial, JobState.failed})
# Not running: cancelling needs no worker.
_IDLE_CANCELLABLE = (JobState.draft, JobState.estimated, JobState.queued, JobState.paused, JobState.failed)


class Investigation(JobRecord):
    case_id: str
    plan: RunPlan
    kind: str = "investigation"
    error_code: str | None = None
    cancel_requested: bool = False
    windows_committed: int = 0      # measured: committed windows
    windows_total: int | None = None  # None: unknown


def server_run_id(user_id: str, idempotency_key: str) -> str:
    """Run ids are chosen by the server, never the client: stable per caller and Idempotency-Key, so a repeated
    launch maps to the same run, and unguessable across users."""
    return "run-" + hashlib.sha256(f"{user_id}|{idempotency_key}".encode()).hexdigest()[:32]


def progress_note(windows_committed: int, windows_total: int | None) -> str:
    """Measured progress for status notes. An unmeasured total stays 'unknown'."""
    total = "unknown" if windows_total is None else str(windows_total)
    return f"{windows_committed} of {total} windows committed"


def to_investigation(row: sqlite3.Row) -> Investigation:
    return Investigation(job_id=row["id"], run_id=row["run_id"], plan_hash=row["plan_hash"], state=row["state"],
                         attempt=row["attempt"], created_at=row["created_at"], updated_at=row["updated_at"],
                         reason=row["reason"], case_id=row["case_id"],
                         plan=RunPlan.model_validate_json(row["plan_json"]), kind=row["kind"],
                         error_code=row["error_code"], cancel_requested=row["cancel_requested_at"] is not None,
                         windows_committed=row["windows_committed"], windows_total=row["windows_total"])


def create_job(conn: sqlite3.Connection, case_id: str, plan: RunPlan, created_by: str, idempotency_key: str,
               now: datetime | None = None, kind: str = "investigation") -> tuple[sqlite3.Row, bool]:
    """Create a draft job, or return the existing one for a repeated key. Returns (row, created).

    `kind` selects the worker runner (argus.worker). Raises IdempotencyConflict or RunIdConflict.
    """
    request_hash = config_hash({"case_id": case_id, "plan": plan.model_dump(mode="json")})
    existing = conn.execute("SELECT * FROM jobs WHERE created_by = ? AND idempotency_key = ?",
                            (created_by, idempotency_key)).fetchone()
    if existing:
        if existing["request_hash"] != request_hash:
            raise IdempotencyConflict
        return existing, False
    job_id, at = f"job-{uuid.uuid4().hex}", ts(now or now_utc())
    try:
        conn.execute("INSERT INTO jobs (id, case_id, run_id, plan_json, plan_hash, state, created_by, "
                     "idempotency_key, request_hash, created_at, updated_at, kind) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (job_id, case_id, plan.run_id, plan.model_dump_json(), plan.config_hash, JobState.draft,
                      created_by, idempotency_key, request_hash, at, at, kind))
    except sqlite3.IntegrityError:
        if not conn.execute("SELECT 1 FROM jobs WHERE created_by = ? AND idempotency_key = ?",
                            (created_by, idempotency_key)).fetchone():
            if conn.execute("SELECT 1 FROM jobs WHERE run_id = ?", (plan.run_id,)).fetchone():
                raise RunIdConflict from None
            raise
        # Same key committed concurrently: resolve against that row.
        return create_job(conn, case_id, plan, created_by, idempotency_key, now, kind)
    return get_job(conn, job_id), True


def get_job(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()


def list_jobs_for_user(conn: sqlite3.Connection, user_id: str) -> list[sqlite3.Row]:
    return conn.execute("SELECT j.* FROM jobs j JOIN case_members m ON m.case_id = j.case_id "
                        "WHERE m.user_id = ? ORDER BY j.created_at", (user_id,)).fetchall()


def set_state(conn: sqlite3.Connection, job_id: str, target: JobState, reason: str | None = None,
              now: datetime | None = None) -> sqlite3.Row:
    """Move a job along the lifecycle contract; raises contracts.IllegalTransition."""
    current = JobState(get_job(conn, job_id)["state"])
    transition(current, target)
    # Guarded on the old state so a concurrent change (e.g. the worker) cannot be overwritten silently.
    cur = conn.execute("UPDATE jobs SET state = ?, reason = ?, updated_at = ? WHERE id = ? AND state = ?",
                       (target, reason, ts(now or now_utc()), job_id, current))
    if cur.rowcount != 1:
        raise IllegalTransition("job state changed concurrently")
    return get_job(conn, job_id)


def cancel_job(conn: sqlite3.Connection, job_id: str, now: datetime | None = None) -> tuple[sqlite3.Row, bool]:
    """Cancel a job. Idempotent. Returns (row, pending).

    A job that is not running is cancelled at once. A running job gets a cancel request (pending=True); the
    worker holding its lease stops between windows, cleans scratch, releases the lease and records the outcome.
    Raises IllegalTransition for complete or partial jobs.
    """
    at = ts(now or now_utc())
    row = get_job(conn, job_id)
    if row["state"] in _IDLE_CANCELLABLE:
        note = "cancelled before start" if row["last_started_at"] is None else \
            f"cancelled while {row['state']}; {progress_note(row['windows_committed'], row['windows_total'])}"
        cur = conn.execute("UPDATE jobs SET state = ?, reason = ?, error_code = NULL, "
                           "cancel_requested_at = COALESCE(cancel_requested_at, ?), updated_at = ? "
                           "WHERE id = ? AND state = ?", (JobState.cancelled, note, at, at, job_id, row["state"]))
        if cur.rowcount == 1:
            return get_job(conn, job_id), False
        row = get_job(conn, job_id)  # the worker claimed it meanwhile
    if row["state"] == JobState.running:
        conn.execute("UPDATE jobs SET cancel_requested_at = COALESCE(cancel_requested_at, ?), updated_at = ? "
                     "WHERE id = ? AND state = ?", (at, at, job_id, JobState.running))
        row = get_job(conn, job_id)
        if row["state"] == JobState.running:
            return row, True
    if row["state"] == JobState.cancelled:
        return row, False
    raise IllegalTransition(f"job cannot move from {row['state']} to cancelled")
