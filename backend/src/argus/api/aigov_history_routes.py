"""AI governance history (12C): approved exceptions over time, catalog provenance changes, agent tool activity and
the cross-source AI activity timeline of a run. Everything here is context beside the stored 12B review: nothing
changes an evidence state, and no source is contacted (the review's own read stores what these views show).

    GET  /investigations/{job_id}/ai-governance/history           exceptions of the case + provenance changes
    POST /investigations/{job_id}/ai-governance/exceptions        an analyst requests an exception (subject x model)
    GET  /ai-governance/exceptions/pending                        approver: requests awaiting a decision
    POST /ai-governance/exceptions/{exception_id}/approve         approver (a different person, D-013)
    POST /ai-governance/exceptions/{exception_id}/refuse
    GET  /investigations/{job_id}/ai-governance/agent-activity    tool invocations of agent-session records
    GET  /investigations/{job_id}/ai-governance/ai-timeline?subject=&model=   one subject x model (model: model_key)

Optional module: every endpoint answers 424 module_unavailable while ai_governance is not available. Its tables
stay, so findings and case records that quote AI governance text keep it; only these queries stop answering.
Gate for job endpoints: permission -> case membership (404) -> module (424).
"""

import sqlite3
import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import Field

from argus.aigov import (
    AgentActivity,
    AITimeline,
    CatalogSnapshot,
    ExceptionState,
    ExceptionStatus,
    ModelCatalog,
    ModelRef,
    ProvenanceChange,
    ai_timeline,
    exception_status,
    overlaps,
    provenance_changes,
)
from argus.aigov.timeline import refs_of
from argus.auth import Conn, Principal, load_in_scope, require
from argus.contracts import Contract, ErrorEnvelope, Interval, RunPlan, UtcDatetime
from argus.correlation import Link, Observation
from argus.correlation import store as correlation_store
from argus.correlation.model import SourceRead, same_record
from argus.correlation.summaries import Summary
from argus.db import audit, now_utc, retention_expiry, ts

from .aigov_routes import AigovView, Explanation, _explanations, _require_module, _view, load_aigov_config
from .errors import ApiError

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})

Reader = Annotated[Principal, Depends(require("investigations.read"))]
Writer = Annotated[Principal, Depends(require("investigations.write"))]
Approver = Annotated[Principal, Depends(require("aigov.exceptions.approve"))]

ReviewState = Literal["available", "not_run", "expired", "config_unset"]


def _review(request: Request, conn: sqlite3.Connection, row: sqlite3.Row, job_id: str) -> AigovView:
    if load_aigov_config(request.app.state.settings) is None:
        return AigovView(job_id=job_id, state="config_unset")
    return _view(conn, row, job_id)


def _job(request: Request, conn: sqlite3.Connection, who: Principal, job_id: str, action: str = "read"
         ) -> sqlite3.Row:
    row = load_in_scope(conn, who, "job", job_id, action=action)
    _require_module(request)
    return row


# ---- exceptions -------------------------------------------------------------------------------------------------

class ExceptionView(Contract):
    exception_id: str
    case_id: str
    job_id: str
    subject_id: str
    model_key: str
    model: ModelRef
    reference: str
    reason: str
    effective_from: UtcDatetime
    effective_to: UtcDatetime | None
    state: ExceptionState
    status: ExceptionStatus  # at the time of the request; approved and past its end: expired
    overlaps_run: bool | None = None  # effective window overlaps this run's interval (job views only)
    requested_by: str
    requested_at: UtcDatetime
    decided_by: str | None
    decided_at: UtcDatetime | None
    decision_note: str | None


_EXC_SQL = ("SELECT x.*, r.username AS requester, d.username AS decider FROM aigov_exceptions x "
            "JOIN users r ON r.id = x.requested_by LEFT JOIN users d ON d.id = x.decided_by "
            "WHERE (x.expires_at IS NULL OR x.expires_at > ?)")


def _exc(r: sqlite3.Row, now: datetime, interval: Interval | None) -> ExceptionView:
    start = datetime.fromisoformat(r["effective_from"])
    end = datetime.fromisoformat(r["effective_to"]) if r["effective_to"] else None
    return ExceptionView(
        exception_id=r["id"], case_id=r["case_id"], job_id=r["job_id"], subject_id=r["subject_id"],
        model_key=r["model_key"], model=ModelRef.model_validate_json(r["model_json"]), reference=r["reference"],
        reason=r["reason"], effective_from=start, effective_to=end, state=r["state"],
        status=exception_status(start, end, r["state"], now),
        overlaps_run=overlaps(start, end, interval) if interval is not None else None,
        requested_by=r["requester"], requested_at=r["requested_at"], decided_by=r["decider"],
        decided_at=r["decided_at"], decision_note=r["decision_note"])


def _case_exceptions(conn: sqlite3.Connection, case_id: str, interval: Interval | None) -> tuple[ExceptionView, ...]:
    now = now_utc()
    rows = conn.execute(_EXC_SQL + " AND x.case_id = ? ORDER BY x.effective_from, x.requested_at, x.id",
                        (ts(now), case_id))
    return tuple(_exc(r, now, interval) for r in rows)


def _one(conn: sqlite3.Connection, exception_id: str) -> sqlite3.Row | None:
    return conn.execute(_EXC_SQL + " AND x.id = ?", (ts(now_utc()), exception_id)).fetchone()


class NewException(Contract):
    subject_id: str = Field(min_length=1, max_length=200)
    model_key: str = Field(min_length=1, max_length=200)
    reference: str = Field(min_length=1, max_length=200)  # policy exception or approval reference
    reason: str = Field(min_length=1, max_length=2000)
    effective_from: UtcDatetime
    effective_to: UtcDatetime | None = None


@router.post("/investigations/{job_id}/ai-governance/exceptions", status_code=201)
def request_exception(job_id: str, body: NewException, request: Request, conn: Conn, who: Writer) -> ExceptionView:
    """An analyst member records an exception request on a subject x model of the stored review; a different
    person holding aigov.exceptions.approve decides. Nothing about the evidence changes either way."""
    row = _job(request, conn, who, job_id, action="aigov.exception.request")
    if not body.reference.strip() or not body.reason.strip():
        raise ApiError(422, "reference_required", "give the exception reference and a reason")
    if body.effective_to is not None and body.effective_to <= body.effective_from:
        raise ApiError(422, "invalid_period", "the exception must end after it starts")
    view = _view(conn, row, job_id)
    match = next((s for s in view.summaries
                  if s.model_key == body.model_key and s.summary.subject_id == body.subject_id), None)
    if match is None:
        raise ApiError(404, "summary_not_found", "no such subject x model summary in this run's stored review",
                       {"state": view.state})
    eid = f"aie-{uuid.uuid4().hex}"
    conn.execute("INSERT INTO aigov_exceptions (id, case_id, job_id, subject_id, model_key, model_json, reference, "
                 "reason, effective_from, effective_to, state, requested_by, requested_at, expires_at) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'requested', ?, ?, ?)",
                 (eid, row["case_id"], job_id, body.subject_id, body.model_key, match.summary.model.model_dump_json(),
                  body.reference.strip(), body.reason.strip(), ts(body.effective_from),
                  ts(body.effective_to) if body.effective_to else None, who.user_id, ts(now_utc()),
                  retention_expiry(conn, "aigov_exceptions")))  # own policy type (21B); unset = kept
    audit(conn, who.user_id, "aigov.exception.request", "job", job_id, "requested")
    plan = RunPlan.model_validate_json(row["plan_json"])
    return _exc(_one(conn, eid), now_utc(), plan.interval)


@router.get("/ai-governance/exceptions/pending")
def pending_exceptions(request: Request, conn: Conn, who: Approver) -> list[ExceptionView]:
    """Requests awaiting a decision that this approver did not make: references and reasons, never evidence."""
    _require_module(request)
    now = now_utc()
    rows = conn.execute(_EXC_SQL + " AND x.state = 'requested' AND x.requested_by <> ? ORDER BY x.requested_at, x.id",
                        (ts(now), who.user_id))
    return [_exc(r, now, None) for r in rows]


class Decision(Contract):
    note: str | None = Field(default=None, max_length=2000)


def _decide(request: Request, conn: sqlite3.Connection, who: Principal, exception_id: str,
            state: Literal["approved", "refused"], note: str | None) -> ExceptionView:
    _require_module(request)
    action = "aigov.exception.decide"
    r = _one(conn, exception_id)
    if r is None:
        audit(conn, who.user_id, action, "aigov_exception", exception_id, "missing")
        conn.commit()
        raise ApiError(404, "not_found", "not found")
    if r["requested_by"] == who.user_id:
        audit(conn, who.user_id, action, "aigov_exception", exception_id, "self_decision")
        conn.commit()
        raise ApiError(409, "self_decision", "the requester cannot decide their own exception")
    if r["state"] != "requested":
        raise ApiError(409, "already_decided", "this exception has already been decided", {"state": r["state"]})
    # Conditional: a concurrent decision committed after the check above wins and this one answers 409.
    cur = conn.execute("UPDATE aigov_exceptions SET state = ?, decided_by = ?, decided_at = ?, decision_note = ? "
                       "WHERE id = ? AND state = 'requested'",
                       (state, who.user_id, ts(now_utc()), (note or "").strip() or None, exception_id))
    if cur.rowcount != 1:
        raise ApiError(409, "already_decided", "this exception has already been decided")
    audit(conn, who.user_id, action, "aigov_exception", exception_id, state)
    return _exc(_one(conn, exception_id), now_utc(), None)


@router.post("/ai-governance/exceptions/{exception_id}/approve")
def approve_exception(exception_id: str, body: Decision, request: Request, conn: Conn, who: Approver
                      ) -> ExceptionView:
    return _decide(request, conn, who, exception_id, "approved", body.note)


@router.post("/ai-governance/exceptions/{exception_id}/refuse")
def refuse_exception(exception_id: str, body: Decision, request: Request, conn: Conn, who: Approver
                     ) -> ExceptionView:
    return _decide(request, conn, who, exception_id, "refused", body.note)


# ---- history: exceptions and provenance changes -----------------------------------------------------------------

class SnapshotRef(Contract):
    digest: str
    version: str
    first_loaded_at: UtcDatetime
    used_by_review: bool


class ProvenanceView(Contract):
    state: Literal["available", "no_review", "not_recorded"]  # not_recorded: review stored before 12C; re-run
    catalog_ids: tuple[str, ...] = ()  # catalog entries the run's review matched
    snapshots: tuple[SnapshotRef, ...] = ()  # snapshots listing any of them, oldest first
    changes: tuple[ProvenanceChange, ...] = ()


class HistoryView(Contract):
    job_id: str
    state: ReviewState
    reason: str | None = None
    exceptions: tuple[ExceptionView, ...]
    provenance: ProvenanceView
    statement: str = ("Exceptions and catalog changes are context beside the evidence. They do not change any "
                      "evidence state. Snapshot dates are when ARGUS first loaded that catalog content, not when "
                      "the operator changed it.")


def _snapshots(conn: sqlite3.Connection) -> list[CatalogSnapshot]:
    out = []
    for r in conn.execute("SELECT digest, entries_json, first_loaded_at FROM aigov_catalog_snapshots "
                          "ORDER BY first_loaded_at, digest"):
        cat = ModelCatalog.model_validate_json(r["entries_json"])
        out.append(CatalogSnapshot(digest=r["digest"], version=cat.version, first_loaded_at=r["first_loaded_at"],
                                   entries=cat.entries))
    return out


def _provenance(conn: sqlite3.Connection, view: AigovView) -> ProvenanceView:
    if view.state != "available" or view.stored is None:
        return ProvenanceView(state="no_review")
    ids = tuple(sorted({s.summary.model.catalog_id for s in view.summaries if s.summary.model.catalog_id}))
    if view.stored.catalog_digest is None:
        return ProvenanceView(state="not_recorded", catalog_ids=ids)
    snaps = _snapshots(conn)
    relevant = [s for s in snaps if any(e.catalog_id in ids for e in s.entries)]
    return ProvenanceView(
        state="available", catalog_ids=ids,
        snapshots=tuple(SnapshotRef(digest=s.digest, version=s.version, first_loaded_at=s.first_loaded_at,
                                    used_by_review=s.digest == view.stored.catalog_digest) for s in relevant),
        changes=provenance_changes(snaps, ids))


@router.get("/investigations/{job_id}/ai-governance/history")
def history(job_id: str, request: Request, conn: Conn, who: Reader) -> HistoryView:
    row = _job(request, conn, who, job_id)
    view = _review(request, conn, row, job_id)
    plan = RunPlan.model_validate_json(row["plan_json"])
    return HistoryView(job_id=job_id, state=view.state, reason=view.reason,
                       exceptions=_case_exceptions(conn, row["case_id"], plan.interval),
                       provenance=_provenance(conn, view))


# ---- agent tool activity ----------------------------------------------------------------------------------------

class AgentActivityView(Contract):
    job_id: str
    state: ReviewState | Literal["not_computed"]  # not_computed: review stored before 12C; re-run it
    reason: str | None = None
    activity: AgentActivity | None = None
    reads: tuple[SourceRead, ...] = ()  # how the agent-session sources were read (complete or not)
    statement: str = ("Counts are agent-session records read in this run's scope, grouped by the configured tool "
                      "categories. Tool names are shown as the records wrote them.")


@router.get("/investigations/{job_id}/ai-governance/agent-activity")
def agent_activity_view(job_id: str, request: Request, conn: Conn, who: Reader) -> AgentActivityView:
    row = _job(request, conn, who, job_id)
    view = _review(request, conn, row, job_id)
    if view.state != "available" or view.stored is None:
        return AgentActivityView(job_id=job_id, state=view.state, reason=view.reason)
    act = view.stored.agent_activity
    if act is None:
        return AgentActivityView(job_id=job_id, state="not_computed")
    return AgentActivityView(job_id=job_id, state="available", activity=act,
                             reads=tuple(r for r in view.stored.reads if r.source_id in act.sources))


# ---- cross-source AI activity timeline --------------------------------------------------------------------------

class LinkContext(Contract):
    link: Link
    earlier: Observation
    later: Observation


class CorrelationContext(Contract):
    state: Literal["available", "module_unavailable"]
    links: tuple[LinkContext, ...] = ()  # stored 09A links touching a record of this timeline


class DaySummary(Contract):
    summary_id: str
    level: str
    period: Interval
    complete: bool
    events: int | None
    unavailable: tuple[str, ...] = ()  # marker reasons


class SummaryContext(Contract):
    state: Literal["available", "module_unavailable"]
    items: tuple[DaySummary, ...] = ()  # stored 09B daily summaries of the subject over the timeline's span


class TimelineView(Contract):
    job_id: str
    state: ReviewState
    reason: str | None = None
    model_key: str
    timeline: AITimeline | None = None
    reads: tuple[SourceRead, ...] = ()
    exceptions: tuple[ExceptionView, ...] = ()
    explanations: tuple[Explanation, ...] = ()
    correlation: CorrelationContext | None = None
    summaries: SummaryContext | None = None


def _module(request: Request, name: str) -> bool:
    s = request.app.state.registry.states.get(name)
    return s is not None and s.status.value == "available"


def _links(conn: sqlite3.Connection, job_id: str, tl: AITimeline) -> tuple[LinkContext, ...]:
    refs = refs_of(tl)
    out, seen = [], set()
    for corr in correlation_store.load_all(conn, job_id):
        for chain in corr.chains:
            obs = {o.obs_id: o for o in chain.observations}
            for lk in chain.links:
                a, b = obs[lk.earlier], obs[lk.later]
                if (a.refs, b.refs) in seen or not any(same_record(r, x) for r in refs for x in a.refs + b.refs):
                    continue
                seen.add((a.refs, b.refs))
                out.append(LinkContext(link=lk, earlier=a, later=b))
    return tuple(sorted(out, key=lambda c: (c.earlier.at, c.later.at, c.link.link_id)))


def _day_summaries(conn: sqlite3.Connection, job_id: str, subject: str, tl: AITimeline) -> tuple[DaySummary, ...]:
    if not tl.entries:
        return ()
    lo, hi = min(e.at for e in tl.entries), max(e.until for e in tl.entries)
    rows = conn.execute("SELECT record_json FROM summaries WHERE job_id = ? AND subject_ref = ? AND level = 'daily' "
                        "AND period_start <= ? AND period_end > ? AND (expires_at IS NULL OR expires_at > ?) "
                        "ORDER BY period_start", (job_id, subject, ts(hi), ts(lo), ts(now_utc())))
    out = []
    for (raw,) in rows:
        s = Summary.model_validate_json(raw)
        out.append(DaySummary(summary_id=s.summary_id, level=s.level, period=s.period, complete=s.complete,
                              events=s.events, unavailable=tuple(sorted({m.reason for m in s.unavailable}))))
    return tuple(out)


@router.get("/investigations/{job_id}/ai-governance/ai-timeline")
def timeline(job_id: str, request: Request, conn: Conn, who: Reader,
             subject: Annotated[str, Query(min_length=1, max_length=200)],
             model: Annotated[str, Query(min_length=1, max_length=200)]) -> TimelineView:
    """One subject x model of the stored review: its stages in record-time order with gaps, grants, exceptions,
    explanations, stored correlation links and daily summaries beside it."""
    row = _job(request, conn, who, job_id)
    view = _review(request, conn, row, job_id)
    if view.state != "available" or view.stored is None:
        return TimelineView(job_id=job_id, state=view.state, reason=view.reason, model_key=model)
    match = next((s for s in view.summaries if s.model_key == model and s.summary.subject_id == subject), None)
    if match is None:
        raise ApiError(404, "summary_not_found", "no such subject x model summary in this run's stored review")
    tl = ai_timeline(view.stored.review, subject, match.summary.model)
    plan = RunPlan.model_validate_json(row["plan_json"])
    pair = lambda x: x.subject_id == subject and x.model_key == model
    corr_on = _module(request, "correlation")
    return TimelineView(
        job_id=job_id, state="available", model_key=model, timeline=tl, reads=view.stored.reads,
        exceptions=tuple(x for x in _case_exceptions(conn, row["case_id"], plan.interval) if pair(x)),
        explanations=tuple(x for x in _explanations(conn, row["case_id"]) if pair(x)),
        correlation=CorrelationContext(state="available", links=_links(conn, job_id, tl)) if corr_on
        else CorrelationContext(state="module_unavailable"),
        summaries=SummaryContext(state="available", items=_day_summaries(conn, job_id, subject, tl)) if corr_on
        else SummaryContext(state="module_unavailable"))
