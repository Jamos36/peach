"""Timeline days and run cleanup state (10A). Case members only (load_in_scope: 404 otherwise, audited).

    GET /investigations/{job_id}/timeline   per source x UTC day: coverage state, measured count, how examined
    GET /investigations/{job_id}/cleanup    measured state of the run's temporary data after it ends

Timeline days come from the checkpoints the worker commits (counts and flags only, never events). A day with no
committed window is not_committed; a day only partly committed is partly_committed with no count; a count is
given only when every committed part of the day lies inside that day. Unknown stays null, never zero.

Cleanup is measured when asked: whether the run's scratch directory exists (and its bytes), and how many
job-scoped derived rows (checkpoint counts, deviations, change points, context, model reviews) remain with their
expiry under the site retention policy, plus the analyst-retained findings of the run.
"""

import json
import sqlite3
from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request

from argus.auth import Conn, Principal, load_in_scope, require
from argus.contracts import Contract, ErrorEnvelope, Interval, JobState, RunPlan, UtcDatetime
from argus.db import now_utc
from argus.worker.context import dir_bytes

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})

Reader = Annotated[Principal, Depends(require("investigations.read"))]

ENDED = frozenset({JobState.complete, JobState.partial, JobState.cancelled, JobState.failed})
DERIVED = ("checkpoints", "analytics_deviations", "analytics_changes", "analytics_context",
           "analytics_peer_sets", "analytics_peer_comparisons", "discovery_reviews", "discovery_coverage",
           "correlation_summaries", "window_subject_days", "window_action_days", "window_process_days")


class TimelineDay(Contract):
    source_id: str
    day: date
    state: Literal["examined", "incomplete", "partly_committed", "not_committed"]
    events: int | None = None  # measured events of the day; None: unknown (gap, partial day, multi-day window)
    examined_by: Literal["aggregate", "detailed", "mixed"] | None = None  # None: not recorded or not committed
    detailed_fallback: bool | None = None
    truncated: bool | None = None
    subjects_incomplete: int | None = None
    invalid_rows: int | None = None
    count_note: Literal["window_spans_days"] | None = None


class TimelineView(Contract):
    job_id: str
    state: Literal["available", "expired"]
    interval: Interval
    source_ids: tuple[str, ...]
    days: tuple[TimelineDay, ...] = ()


def _dt(raw: str) -> datetime:
    return datetime.fromisoformat(raw).astimezone(UTC)


def _expired(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    kept = conn.execute("SELECT count(*) FROM checkpoints WHERE job_id = ?", (row["id"],)).fetchone()[0]
    return row["windows_committed"] > 0 and kept == 0


def _day(parts: list[tuple[datetime, datetime, dict]], lo: datetime, hi: datetime, source_id: str,
         d: date) -> TimelineDay:
    if not parts:
        return TimelineDay(source_id=source_id, day=d, state="not_committed")
    covered = sum(((min(e, hi) - max(s, lo)) for s, e, _ in parts), timedelta())
    metas = [m for _, _, m in parts]
    flags = [m.get("examined_by_aggregate") for m in metas]
    examined_by = (None if any(f is None for f in flags) else "aggregate" if all(flags)
                   else "detailed" if not any(flags) else "mixed")
    fallback = [m.get("detailed_fallback") for m in metas]
    common = {"source_id": source_id, "day": d, "examined_by": examined_by,
              "detailed_fallback": None if any(f is None for f in fallback) else any(fallback)}
    if covered < hi - lo:
        return TimelineDay(state="partly_committed", **common)
    truncated = [m.get("truncated") for m in metas]
    incomplete = [m.get("subjects_incomplete") for m in metas]
    invalid = [m.get("invalid_rows") for m in metas]
    spans = any(s < lo or e > hi for s, e, _ in parts)
    counts = [m.get("events") for m in metas]
    events = None if spans or any(c is None for c in counts) else sum(counts)
    state = "incomplete" if any(truncated) or any(incomplete) else "examined"
    return TimelineDay(state=state, events=events, truncated=None if None in truncated else any(truncated),
                       subjects_incomplete=None if None in incomplete else sum(incomplete),
                       invalid_rows=None if None in invalid else sum(invalid),
                       count_note="window_spans_days" if spans else None, **common)


@router.get("/investigations/{job_id}/timeline")
def job_timeline(job_id: str, conn: Conn, who: Reader) -> TimelineView:
    row = load_in_scope(conn, who, "job", job_id)
    plan = RunPlan.model_validate_json(row["plan_json"])
    if _expired(conn, row):
        return TimelineView(job_id=job_id, state="expired", interval=plan.interval, source_ids=plan.source_ids)
    parts: dict[str, list[tuple[datetime, datetime, dict]]] = defaultdict(list)
    for cp in conn.execute("SELECT source_id, window_start, window_end, meta_json FROM checkpoints WHERE job_id = ?",
                           (job_id,)):
        parts[cp["source_id"]].append((_dt(cp["window_start"]), _dt(cp["window_end"]), json.loads(cp["meta_json"] or "{}")))
    days = []
    for src in plan.source_ids:
        d = plan.interval.start.astimezone(UTC).date()
        while (start := datetime.combine(d, time(), UTC)) < plan.interval.end:
            lo, hi = max(start, plan.interval.start), min(start + timedelta(days=1), plan.interval.end)
            days.append(_day([p for p in parts[src] if p[0] < hi and p[1] > lo], lo, hi, src, d))
            d += timedelta(days=1)
    return TimelineView(job_id=job_id, state="available", interval=plan.interval, source_ids=plan.source_ids,
                        days=tuple(days))


# Cleanup -----------------------------------------------------------------------------------------------------

class ScratchState(Contract):
    state: Literal["present", "absent"]
    bytes: int | None  # measured when present


class DerivedRows(Contract):
    table: str
    rows: int
    without_expiry: int  # rows kept until a retention policy applies
    earliest_expiry: UtcDatetime | None
    latest_expiry: UtcDatetime | None


class CleanupView(Contract):
    job_id: str
    job_state: JobState
    ended: bool
    checked_at: UtcDatetime
    scratch: ScratchState
    derived: tuple[DerivedRows, ...]
    findings: int  # analyst-retained findings of this run (distinct ids)


def _scratch(request: Request, run_id: str) -> ScratchState:
    base = Path(request.app.state.settings.scratch_dir)
    path = base / run_id
    if path.parent != base or path.is_symlink() or not path.is_dir():
        return ScratchState(state="absent", bytes=None)
    return ScratchState(state="present", bytes=dir_bytes(path))


@router.get("/investigations/{job_id}/cleanup")
def job_cleanup(job_id: str, request: Request, conn: Conn, who: Reader) -> CleanupView:
    row = load_in_scope(conn, who, "job", job_id)
    derived = []
    for table in DERIVED:
        n, open_, lo, hi = conn.execute(
            f"SELECT count(*), sum(expires_at IS NULL), min(expires_at), max(expires_at) FROM {table} "
            f"WHERE job_id = ?", (job_id,)).fetchone()
        derived.append(DerivedRows(table=table, rows=n, without_expiry=open_ or 0, earliest_expiry=lo,
                                   latest_expiry=hi))
    findings = conn.execute("SELECT count(DISTINCT id) FROM findings WHERE job_id = ?", (job_id,)).fetchone()[0]
    state = JobState(row["state"])
    return CleanupView(job_id=job_id, job_state=state, ended=state in ENDED, checked_at=now_utc(),
                       scratch=_scratch(request, row["run_id"]), derived=tuple(derived), findings=findings)
