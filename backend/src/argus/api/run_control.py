"""Run control (05C): per-subject progress, pause, resume and budget revisions. Case members only
(load_in_scope: 404 otherwise, audited).

    GET   /investigations/{job_id}/control           state, pause/cancel requests, measured window progress
    POST  /investigations/{job_id}/pause             queued: paused now; running: pause requested (202) until
                                                     the worker stops at its next window boundary
    POST  /investigations/{job_id}/resume            paused, partial or failed -> queued (committed windows skipped)
    GET   /investigations/{job_id}/subjects          per subject: committed windows, measured total or null, gaps
    GET   /investigations/{job_id}/subjects/days     one subject's windows and not-committed days
    GET   /investigations/{job_id}/budgets           original and current limits, spent per source, revisions
    PATCH /investigations/{job_id}/budgets           a new revision: limits may only rise or be newly set

Per-subject coverage comes from `checkpoint_subjects`, written with each checkpoint (counts and state codes
only). Every window of a source covers all subjects of the run, so a subject's planned windows are the run's:
its total is the run's measured window total, or null while the planner has not measured it. Checkpoints
written without subject detail are counted, never attributed to a subject.

Budget revisions never edit the frozen plan or its config_hash and never reset spent counters; the worker
applies the latest revision when it next starts the job (argus.jobs.budgets). Revisable: rows, queries and
transfer bytes per source, and the 07C inference budgets (max_tokens, max_model_requests; spent = the job's
inference ledger). Analyst-triggered model calls read the latest revision through argus.jobs.budgets.job_budget.
"""

import sqlite3
from collections import defaultdict
from datetime import UTC, datetime, time, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Response
from pydantic import Field, NonNegativeInt

from argus.auth import Conn, Principal, load_in_scope, require
from argus.contracts import (
    Budgets,
    Contract,
    ErrorEnvelope,
    IllegalTransition,
    JobState,
    RunPlan,
    UtcDatetime,
)
from argus.db import audit, now_utc, ts
from argus.inference.scheduler import read_spend
from argus.jobs import get_job, set_state
from argus.jobs.budgets import effective_budgets

from .errors import ApiError

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})

Reader = Annotated[Principal, Depends(require("investigations.read"))]
Writer = Annotated[Principal, Depends(require("investigations.write"))]

RESUMABLE = (JobState.paused, JobState.partial, JobState.failed)
ENDED = (JobState.complete, JobState.cancelled)


# Control ---------------------------------------------------------------------------------------------------

class RunControl(Contract):
    job_id: str
    state: JobState
    pause_requested: bool  # true while running: the worker has not acknowledged yet
    cancel_requested: bool
    error_code: str | None
    reason: str | None
    windows_committed: int
    windows_total: int | None  # None: not measured
    can_pause: bool
    can_resume: bool


def _control(row: sqlite3.Row) -> RunControl:
    state = JobState(row["state"])
    return RunControl(job_id=row["id"], state=state, pause_requested=row["pause_requested_at"] is not None,
                      cancel_requested=row["cancel_requested_at"] is not None, error_code=row["error_code"],
                      reason=row["reason"], windows_committed=row["windows_committed"],
                      windows_total=row["windows_total"],
                      can_pause=state in (JobState.queued, JobState.running) and row["cancel_requested_at"] is None,
                      can_resume=state in RESUMABLE)


@router.get("/investigations/{job_id}/control")
def control(job_id: str, conn: Conn, who: Reader) -> RunControl:
    return _control(load_in_scope(conn, who, "job", job_id))


@router.post("/investigations/{job_id}/pause", responses={202: {"model": RunControl}})
def pause(job_id: str, response: Response, conn: Conn, who: Writer) -> RunControl:
    """Idempotent. A queued job pauses at once. A running job gets a pause request (202): the worker stops at its
    next window boundary, keeps every committed window and moves the job to paused (code analyst_paused)."""
    row = load_in_scope(conn, who, "job", job_id, action="job.pause")
    state = JobState(row["state"])
    if state == JobState.paused:
        return _control(row)
    if state == JobState.queued:
        try:
            row = set_state(conn, job_id, JobState.paused, "paused by an analyst before start")
        except IllegalTransition:
            raise ApiError(409, "illegal_transition", "the job changed state; reload and try again") from None
        audit(conn, who.user_id, "job.pause", "job", job_id, "granted")
        return _control(row)
    if state != JobState.running:
        raise ApiError(409, "illegal_transition", "only a queued or running job can be paused", {"state": state})
    if row["cancel_requested_at"] is not None:
        raise ApiError(409, "cancel_requested", "the job is already stopping for a cancel request")
    at = ts(now_utc())
    conn.execute("UPDATE jobs SET pause_requested_at = COALESCE(pause_requested_at, ?), updated_at = ? "
                 "WHERE id = ? AND state = ?", (at, at, job_id, JobState.running))
    row = get_job(conn, job_id)
    audit(conn, who.user_id, "job.pause", "job", job_id, "requested")
    if JobState(row["state"]) == JobState.running:
        response.status_code = 202
    return _control(row)


@router.post("/investigations/{job_id}/resume")
def resume(job_id: str, conn: Conn, who: Writer) -> RunControl:
    """paused, partial or failed -> queued. The worker skips committed windows and applies the latest budget
    revision; spent counters carry over."""
    row = load_in_scope(conn, who, "job", job_id, action="job.resume")
    if JobState(row["state"]) not in RESUMABLE:
        raise ApiError(409, "illegal_transition", "only a paused, partial or failed job can be resumed",
                       {"state": row["state"]})
    try:
        row = set_state(conn, job_id, JobState.queued, "resumed by an analyst")
    except IllegalTransition:
        raise ApiError(409, "illegal_transition", "the job changed state; reload and try again") from None
    conn.execute("UPDATE jobs SET pause_requested_at = NULL WHERE id = ?", (job_id,))
    audit(conn, who.user_id, "job.resume", "job", job_id, "granted")
    return _control(get_job(conn, job_id))


# Per-subject progress --------------------------------------------------------------------------------------

SubjectState = Literal["waiting", "in_progress", "finished", "stopped"]


class SubjectProgress(Contract):
    subject_ref: str
    state: SubjectState
    windows_committed: int  # committed windows with this subject's coverage recorded
    windows_total: int | None  # the run's measured window total; None: not measured
    windows_examined: int
    windows_incomplete: int  # committed, but this subject's coverage is not examined (a gap, never zero)
    windows_not_committed: int | None  # after the run stopped: total - committed (gaps); None while unknown
    events: int  # measured events in this subject's examined windows only


class SubjectsView(Contract):
    job_id: str
    state: JobState
    expired: bool  # the run's checkpoint counts expired under the retention policy
    windows_committed: int
    windows_total: int | None
    windows_without_subject_detail: int  # committed windows recorded before per-subject coverage existed
    subjects: tuple[SubjectProgress, ...]


_ACTIVE = (JobState.queued, JobState.running)
_WAITING = (JobState.draft, JobState.estimated)


def _subject_state(job: JobState, committed: int, total: int | None) -> SubjectState:
    if (total is not None and committed >= total) or job == JobState.complete:
        return "finished"
    if job == JobState.running:
        return "in_progress"
    if job in _WAITING or (job == JobState.queued and committed == 0):
        return "waiting"
    return "in_progress" if job == JobState.queued else "stopped"


def _expired(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    kept = conn.execute("SELECT count(*) FROM checkpoints WHERE job_id = ?", (row["id"],)).fetchone()[0]
    return row["windows_committed"] > 0 and kept == 0


@router.get("/investigations/{job_id}/subjects")
def subjects(job_id: str, conn: Conn, who: Reader) -> SubjectsView:
    row = load_in_scope(conn, who, "job", job_id)
    plan = RunPlan.model_validate_json(row["plan_json"])
    job, total = JobState(row["state"]), row["windows_total"]
    expired = _expired(conn, row)
    stats = {r["subject_ref"]: r for r in conn.execute(
        "SELECT subject_ref, count(*) AS committed, sum(state = 'examined') AS examined, "
        "sum(CASE WHEN state = 'examined' THEN events ELSE 0 END) AS events "
        "FROM checkpoint_subjects WHERE job_id = ? GROUP BY subject_ref", (job_id,))}
    bare = conn.execute("SELECT count(*) FROM checkpoints c WHERE job_id = ? AND NOT EXISTS (SELECT 1 FROM "
                        "checkpoint_subjects s WHERE s.job_id = c.job_id AND s.source_id = c.source_id AND "
                        "s.window_start = c.window_start)", (job_id,)).fetchone()[0]
    stopped = job not in _ACTIVE and job not in _WAITING
    out = []
    for ref in dict.fromkeys([*plan.subject_ids, *sorted(stats)]):
        s = stats.get(ref)
        committed = s["committed"] if s else 0
        examined = (s["examined"] or 0) if s else 0
        out.append(SubjectProgress(
            subject_ref=ref, state=_subject_state(job, committed, total), windows_committed=committed,
            windows_total=total, windows_examined=examined, windows_incomplete=committed - examined,
            windows_not_committed=max(total - committed, 0) if stopped and total is not None else None,
            events=(s["events"] or 0) if s else 0))
    return SubjectsView(job_id=job_id, state=job, expired=expired, windows_committed=row["windows_committed"],
                        windows_total=total, windows_without_subject_detail=bare, subjects=tuple(out))


class SubjectWindow(Contract):
    source_id: str
    start: UtcDatetime
    end: UtcDatetime
    state: str  # a CoverageState value, or "not_committed" (pending while the run is active; a gap after)
    events: int | None = None  # examined windows only
    reason: str | None = None


class SubjectDays(Contract):
    job_id: str
    subject_ref: str
    state: JobState
    windows: tuple[SubjectWindow, ...]


@router.get("/investigations/{job_id}/subjects/days")
def subject_days(job_id: str, conn: Conn, who: Reader,
                 subject_ref: Annotated[str, Query(min_length=1, max_length=256)]) -> SubjectDays:
    """One subject's committed windows with its coverage state, plus every UTC day of the plan that no committed
    window of that source touches (not_committed)."""
    row = load_in_scope(conn, who, "job", job_id)
    plan = RunPlan.model_validate_json(row["plan_json"])
    out = [SubjectWindow(source_id=r["source_id"], start=r["window_start"], end=r["window_end"], state=r["state"],
                         events=r["events"] if r["state"] == "examined" else None, reason=r["reason"])
           for r in conn.execute(
               "SELECT s.source_id, s.window_start, c.window_end, s.state, s.events, s.reason "
               "FROM checkpoint_subjects s JOIN checkpoints c USING (job_id, source_id, window_start) "
               "WHERE s.job_id = ? AND s.subject_ref = ?", (job_id, subject_ref))]
    touched: dict[str, set] = defaultdict(set)
    for r in conn.execute("SELECT source_id, window_start, window_end FROM checkpoints WHERE job_id = ?", (job_id,)):
        lo, hi = datetime.fromisoformat(r["window_start"]), datetime.fromisoformat(r["window_end"])
        d = lo.astimezone(UTC).date()
        while datetime.combine(d, time(), UTC) < hi:
            touched[r["source_id"]].add(d)
            d += timedelta(days=1)
    for src in plan.source_ids:
        d = plan.interval.start.astimezone(UTC).date()
        while (start := datetime.combine(d, time(), UTC)) < plan.interval.end:
            if d not in touched[src]:
                out.append(SubjectWindow(source_id=src, start=max(start, plan.interval.start),
                                         end=min(start + timedelta(days=1), plan.interval.end), state="not_committed"))
            d += timedelta(days=1)
    return SubjectDays(job_id=job_id, subject_ref=subject_ref, state=row["state"],
                       windows=tuple(sorted(out, key=lambda w: (w.source_id, w.start))))


# Budgets ---------------------------------------------------------------------------------------------------

class SourceSpend(Contract):
    source_id: str
    queries: int | None  # measured spent; None: this run kind does not count it per source
    transfer_bytes: int | None


class BudgetRevision(Contract):
    revision: int
    budgets: Budgets
    actor: str
    reason: str
    created_at: UtcDatetime


class BudgetsView(Contract):
    job_id: str
    state: JobState
    original: Budgets  # frozen in the plan (its config_hash is unchanged by revisions)
    current: Budgets  # applied at the worker's next start
    revision: int  # 0: no revision
    plan_hash: str
    rows_spent: int | None  # None: never counted for this job
    tokens_spent: int  # 07C ledger, every attempt (0: no model call yet)
    model_requests_spent: int
    sources: tuple[SourceSpend, ...]
    revisions: tuple[BudgetRevision, ...]
    can_revise: bool
    applies: Literal["next_start"] = "next_start"


class BudgetChange(Contract):
    max_queries_per_source: NonNegativeInt | None = None
    max_transfer_bytes_per_source: NonNegativeInt | None = None
    max_rows: NonNegativeInt | None = None
    max_tokens: NonNegativeInt | None = None  # 07C inference: measured input + output tokens
    max_model_requests: NonNegativeInt | None = None  # 07C inference: model requests


class BudgetRevisionRequest(Contract):
    budgets: BudgetChange  # absent or null: unchanged
    reason: str = Field(min_length=1, max_length=500)
    expected_revision: int = Field(ge=0)  # the revision the analyst saw; stale -> 409


def _revisable(state: JobState) -> bool:
    return state not in ENDED and state != JobState.running


def _budgets_view(conn: sqlite3.Connection, row: sqlite3.Row) -> BudgetsView:
    plan = RunPlan.model_validate_json(row["plan_json"])
    usage = dict(conn.execute("SELECT name, amount FROM job_usage WHERE job_id = ?", (row["id"],)).fetchall())
    inference = read_spend(conn, row["id"])[0]
    revisions = tuple(BudgetRevision(revision=r["revision"], budgets=Budgets.model_validate_json(r["budgets_json"]),
                                     actor=r["username"] or r["actor"], reason=r["reason"], created_at=r["created_at"])
                      for r in conn.execute("SELECT b.*, u.username FROM budget_revisions b LEFT JOIN users u "
                                            "ON u.id = b.actor WHERE b.job_id = ? ORDER BY b.revision",
                                            (row["id"],)))
    return BudgetsView(
        job_id=row["id"], state=row["state"], original=plan.budgets,
        current=effective_budgets(conn, row["id"], plan), revision=revisions[-1].revision if revisions else 0,
        plan_hash=row["plan_hash"], rows_spent=usage.get("rows"), tokens_spent=inference.tokens,
        model_requests_spent=inference.requests,
        sources=tuple(SourceSpend(source_id=src, queries=usage.get(f"source{i}_queries"),
                                  transfer_bytes=usage.get(f"source{i}_transfer_bytes"))
                      for i, src in enumerate(plan.source_ids)),
        revisions=revisions, can_revise=_revisable(JobState(row["state"])))


@router.get("/investigations/{job_id}/budgets")
def budgets(job_id: str, conn: Conn, who: Reader) -> BudgetsView:
    return _budgets_view(conn, load_in_scope(conn, who, "job", job_id))


@router.patch("/investigations/{job_id}/budgets")
def revise_budgets(job_id: str, body: BudgetRevisionRequest, conn: Conn, who: Writer) -> BudgetsView:
    """Record a budget revision. A limit may rise, or be set where none was; it may never fall, and a new limit
    may not be below what is already spent. Running jobs must be paused first. Audited."""
    row = load_in_scope(conn, who, "job", job_id, action="job.budget_revision")
    state = JobState(row["state"])
    if state in ENDED:
        raise ApiError(409, "run_ended", "the run has ended; its budgets can no longer change", {"state": state})
    if state == JobState.running:
        raise ApiError(409, "pause_first", "pause the run before revising its budgets")
    view = _budgets_view(conn, row)
    if body.expected_revision != view.revision:
        raise ApiError(409, "revision_stale", "the budgets were revised meanwhile; reload them",
                       {"revision": view.revision})
    spent = {"max_rows": view.rows_spent,
             "max_queries_per_source": max((s.queries or 0 for s in view.sources), default=0),
             "max_transfer_bytes_per_source": max((s.transfer_bytes or 0 for s in view.sources), default=0),
             "max_tokens": view.tokens_spent, "max_model_requests": view.model_requests_spent}
    current = view.current.model_dump()
    changes = {k: v for k, v in body.budgets.model_dump().items() if v is not None and v != current[k]}
    if not changes:
        raise ApiError(422, "no_change", "no budget differs from the current limits")
    for key, value in changes.items():
        if current[key] is not None and value < current[key]:
            raise ApiError(422, "budget_decrease", "a budget may only be raised", {"budget": key})
        if value < (spent[key] or 0):
            raise ApiError(422, "below_spent", "a limit cannot be below what is already spent",
                           {"budget": key, "spent": spent[key]})
    revised = Budgets.model_validate({**current, **changes})
    conn.execute("INSERT INTO budget_revisions (job_id, revision, budgets_json, actor, reason, created_at) "
                 "VALUES (?, ?, ?, ?, ?, ?)", (job_id, view.revision + 1, revised.model_dump_json(), who.user_id,
                                               body.reason, ts(now_utc())))
    audit(conn, who.user_id, "job.budget_revision", "job", job_id, f"revision {view.revision + 1}")
    return _budgets_view(conn, get_job(conn, job_id))

