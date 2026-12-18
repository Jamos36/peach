"""Shared helpers for test_worker_*.py: a trivial window runner and structural job setup (opaque tokens only)."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

from argus.auth import create_user
from argus.cases import create_case
from argus.contracts import JobState, RunPlan
from argus.db import Database
from argus.jobs import create_job, get_job, set_state
from argus.settings import Settings
from argus.worker import Outcome, Runner, Window

T0 = datetime(2026, 1, 1, tzinfo=UTC)
KIND = "test-windows"


class Clock:
    def __init__(self, at: datetime = T0):
        self.at = at

    def __call__(self) -> datetime:
        return self.at

    def advance(self, seconds: float) -> None:
        self.at += timedelta(seconds=seconds)


def settings(tmp: Path, **kw) -> Settings:
    base = {"state_dir": tmp / "state", "scratch_dir": tmp / "scratch", "worker_in_process": False,
            "worker_lease_seconds": 30.0, "scratch_quota_bytes": 1000, "scratch_total_bytes": 10_000}
    return Settings(**{**base, **kw})


def make_db(s: Settings) -> Database:
    db = Database(s.database_path)
    db.migrate()
    return db


def plan(run_id: str) -> RunPlan:
    return RunPlan.model_validate({
        "run_id": run_id, "purpose": "purpose-a", "actor": "user-a", "scope_ref": "scope-1",
        "interval": {"start": T0.isoformat(), "end": (T0 + timedelta(days=5)).isoformat()},
        "source_ids": ["src-1"], "modules": ["core"], "analysis_mode": "survey", "test": True})


def queued_job(db: Database, run_id: str = "run-1", kind: str = KIND) -> str:
    with db.transaction() as conn:
        user = conn.execute("SELECT id FROM users WHERE username = 'user-a'").fetchone()
        user_id = user["id"] if user else create_user(conn, "user-a", "testpass0001", {"analyst"})
        case = create_case(conn, "case-1", owner_id=user_id)
        row, _ = create_job(conn, case, plan(run_id), user_id, f"key-{run_id}", kind=kind)
        for target in (JobState.estimated, JobState.queued):
            set_state(conn, row["id"], target)
    return row["id"]


def job(db: Database, job_id: str):
    with db.transaction() as conn:
        return get_job(conn, job_id)


def requeue(db: Database, job_id: str) -> None:
    with db.transaction() as conn:
        set_state(conn, job_id, JobState.queued)


def window(i: int) -> Window:
    return Window("src-1", T0 + timedelta(days=i), T0 + timedelta(days=i + 1))


def window_runner(n: int, seen: list[int], on_window=None, write_bytes: int = 10, total: bool = False,
                  needs_scratch: bool = True) -> Runner:
    """Commit n windows, writing a scratch file per window; `seen` records windows actually processed."""

    def run(ctx):
        if total:
            ctx.set_windows_total(n)
        for i in range(n):
            ctx.raise_if_cancelled()
            w = window(i)
            if ctx.is_committed(w):
                continue
            if needs_scratch:
                (ctx.scratch_dir / f"w{i}.tmp").write_bytes(b"x" * write_bytes)
                ctx.check_scratch()
            seen.append(i)
            if on_window:
                on_window(ctx, i)
            ctx.commit_window(w, {"rows": i})
        return Outcome.complete()

    return Runner(run=run, needs_scratch=needs_scratch)


def audit_count(db: Database, action: str, job_id: str | None = None) -> int:
    with db.transaction() as conn:
        q, args = "SELECT count(*) FROM audit WHERE action = ?", [action]
        if job_id:
            q, args = q + " AND object_id = ?", [*args, job_id]
        return conn.execute(q, args).fetchone()[0]
