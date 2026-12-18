"""Job records: creation with idempotency keys, scoped listing and contract-checked state changes."""

import sqlite3
import uuid
from datetime import datetime

from argus.contracts import IllegalTransition, JobRecord, JobState, RunPlan, config_hash, transition
from argus.db import now_utc, ts


class IdempotencyConflict(Exception):
    """The key was already used by this caller for a different request."""


class Investigation(JobRecord):
    case_id: str
    plan: RunPlan


def to_investigation(row: sqlite3.Row) -> Investigation:
    return Investigation(job_id=row["id"], run_id=row["run_id"], plan_hash=row["plan_hash"], state=row["state"],
                         attempt=row["attempt"], created_at=row["created_at"], updated_at=row["updated_at"],
                         reason=row["reason"], case_id=row["case_id"],
                         plan=RunPlan.model_validate_json(row["plan_json"]))


def create_job(conn: sqlite3.Connection, case_id: str, plan: RunPlan, created_by: str, idempotency_key: str,
               now: datetime | None = None) -> tuple[sqlite3.Row, bool]:
    """Create a draft job, or return the existing one for a repeated key. Returns (row, created)."""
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
                     "idempotency_key, request_hash, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (job_id, case_id, plan.run_id, plan.model_dump_json(), plan.config_hash, JobState.draft,
                      created_by, idempotency_key, request_hash, at, at))
    except sqlite3.IntegrityError:
        if not conn.execute("SELECT 1 FROM jobs WHERE created_by = ? AND idempotency_key = ?",
                            (created_by, idempotency_key)).fetchone():
            raise
        # Same key committed concurrently: resolve against that row.
        return create_job(conn, case_id, plan, created_by, idempotency_key, now)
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
