"""Temporary summaries (09B): session, daily and monthly summaries of the run's approved subjects with links back
to source windows, change-point drill-down and comparisons across subjects of the same run.

    GET  /investigations/{job_id}/summaries?level=session|daily|monthly[&subject=&from=&to=&offset=&limit=]
         daily/monthly: from the job's committed windows and stored analytics (no source contact); session: the
         subject's events read live inside the frozen scope (subject, from and to required; evidence.read)
    GET  /investigations/{job_id}/changes/{change_id}/drill[?live=true]
         both windows of a stored change point (window roll-ups and their days) and, live, the change day's
         sessions and 09A chains (evidence.read)
    POST /investigations/{job_id}/compare-subjects   {subjects, window?, level, narrative}
         side-by-side summaries of subjects of this run only; optional model narrative (a hypothesis)
    POST /investigations/{job_id}/summaries/{summary_id}/retain   {reason}
         copy one daily or monthly summary into the case's retained evidence with its sha256; session summaries
         are refused (409 session_not_retainable): record content is kept only by excerpt preservation (D-015)

Gate: permission -> case membership (404) -> correlation module available (424) -> subjects of the run (any other
subject: 403 scope_expansion_refused, audited; nothing is read) -> run data not expired (state expired). Windows
are clipped to the run interval, never widened (window_clipped). Summaries are temporary (see
argus.correlation.summaries); only a retained copy outlives the job's checkpoints. Site configuration:
`app.state.summary_config` (`<config_dir>/summaries.json`, approved envelope; None: sessions and narrative report
config_unset, daily and monthly need none).
"""

import asyncio
import sqlite3
from datetime import UTC, datetime, time, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import Field

from argus.analytics import ChangePoint
from argus.auth import Conn, Principal, load_in_scope, require
from argus.cases.scopes import ScopeDenied
from argus.contracts import Contract, ErrorEnvelope, Interval, NormalizedEvent, RunPlan
from argus.correlation import Anchor, Correlation, correlate
from argus.correlation import summaries as sm
from argus.correlation.links import run_key
from argus.correlation.model import SourceRead
from argus.correlation.narrative import Narrative, narrate
from argus.correlation.retrieve import resolved_frame, retrieve, subject_map
from argus.db import audit, now_utc, ts
from argus.inference.errors import InferenceError, ScopeExpansionRefused
from argus.inference.scheduler import CallContext
from argus.inference.scoped import ScopeViolation, open_scope
from argus.jobs.binding import SourceUnavailable
from argus.jobs.runners import _load_site_config
from argus.settings import Settings

from . import runs
from .correlation_routes import _lineage, _require_module
from .discovery_routes import _inference, _ledger
from .errors import ApiError

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})

Reader = Annotated[Principal, Depends(require("investigations.read"))]
Writer = Annotated[Principal, Depends(require("investigations.write"))]
Evidence = Annotated[Principal, Depends(require("evidence.read"))]
SUMMARY_FILE = "summaries.json"
MAX_PAGE = 1000
DAY = timedelta(days=1)
State = Literal["available", "expired", "config_unset"]


class SummarySiteConfig(Contract):
    approved: bool
    approved_by: str | None = None
    version: str
    config: sm.SummaryConfig


def load_summary_config(settings: Settings) -> sm.SummaryConfig | None:
    """The approved site summary configuration, or None (missing, not approved or invalid)."""
    return _load_site_config(settings, SUMMARY_FILE, SummarySiteConfig, "summaries")


# Shared gate -------------------------------------------------------------------------------------------------

class _Job:
    def __init__(self, conn: sqlite3.Connection, request: Request, row: sqlite3.Row):
        self.conn, self.request, self.row = conn, request, row
        self.id, self.case_id = row["id"], row["case_id"]
        self.plan = RunPlan.model_validate_json(row["plan_json"])
        self.directory = getattr(request.app.state, "identity_directory", None)
        self.expired = runs._run_data_expired(conn, row)
        self._map: dict[tuple[str, str], str] | None = None
        self._avail: dict[str, str | None] | None = None

    @property
    def subjects_by_ref(self) -> dict[tuple[str, str], str]:
        """(source id, subject reference) -> approved subject id; sources that cannot be bound use direct ids."""
        if self._map is None:
            self._map = {}
            for source_id in self.plan.source_ids:
                one = self.plan.model_copy(update={"source_ids": (source_id,)})
                try:
                    self._map.update(subject_map(self.conn, one, self.directory))
                except SourceUnavailable:
                    self._map.update({(source_id, s): s for s in self.plan.subject_ids})
        return self._map

    def refs(self, subject: str) -> dict[str, tuple[str, ...]]:
        out: dict[str, list[str]] = {s: [] for s in self.plan.source_ids}
        for (source_id, ref), sid in self.subjects_by_ref.items():
            if sid == subject:
                out.setdefault(source_id, []).append(ref)
        return {k: tuple(v) for k, v in out.items()}

    @property
    def avail(self) -> dict[str, str | None]:
        if self._avail is None:
            states = {k: v.status.value for k, v in self.request.app.state.registry.states.items()}
            self._avail = sm.availability(self.conn, self.plan, self.case_id, states)
        return self._avail

    def data(self, subject: str) -> sm.SubjectData:
        return sm.load_subject(self.conn, self.id, self.plan, subject, self.refs(subject),
                               getattr(self.request.app.state, "discovery_config", None))

    def days(self, subject: str, period: Interval, data: sm.SubjectData | None = None) -> list[sm.Summary]:
        return sm.daily(self.id, self.plan, subject, data or self.data(subject), period, self.avail)


def _job(conn: sqlite3.Connection, request: Request, who: Principal, job_id: str, action: str) -> _Job:
    row = load_in_scope(conn, who, "job", job_id, action=action)
    _require_module(request)
    return _Job(conn, request, row)


def _subjects(j: _Job, who: Principal, action: str, asked: tuple[str, ...]) -> tuple[str, ...]:
    """Subjects of the approved run only; anything else is refused, audited and never read."""
    try:
        return sm.check_subjects(j.plan, asked)
    except sm.SubjectOutOfRun as e:
        audit(j.conn, who.user_id, action, "job", j.id, e.code)
        j.conn.commit()
        raise ApiError(403, e.code, "only subjects of the approved run can be summarized; the run cannot be widened",
                       {"refused": len(e.refused)}) from None


def _window(j: _Job, start: datetime | None, end: datetime | None) -> tuple[Interval, bool]:
    if (start is not None and start.tzinfo is None) or (end is not None and end.tzinfo is None):
        raise ApiError(422, "invalid_window", "give times with a UTC offset")
    lo, hi = start or j.plan.interval.start, end or j.plan.interval.end
    if lo >= hi:
        raise ApiError(422, "invalid_window", "from must be before to")
    clipped = sm.clip(Interval(start=lo, end=hi), j.plan)
    if clipped is None:
        raise ApiError(422, "window_outside_run", "the window does not overlap the run interval")
    return clipped, (clipped.start, clipped.end) != (lo, hi)


def _need_evidence(who: Principal) -> None:
    if "evidence.read" not in who.permissions:
        raise ApiError(403, "forbidden", "permission required", {"permission": "evidence.read"})


async def _read_live(j: _Job, window: Interval, max_events: int, timeout: float
                     ) -> tuple[list[NormalizedEvent], tuple[SourceRead, ...]] | str:
    """Events of the run's sources in `window`, or the scope code when the approved scope no longer holds."""
    try:
        scope = open_scope(j.conn, j.plan, j.case_id, j.request.app.state.settings,
                           factory=j.request.app.state.adapter_factory, directory=j.directory)
    except ScopeDenied as e:
        return e.code
    except SourceUnavailable as e:
        raise ApiError(424, e.code, "a source of this run cannot be used with its current configuration") from None
    j.conn.commit()  # no write lock while sources are read
    try:
        return await retrieve(scope, window, max_events, timeout)
    finally:
        await scope.release()


def _of_subject(j: _Job, events: list[NormalizedEvent], subject: str) -> list[NormalizedEvent]:
    m = j.subjects_by_ref
    return [e for e in events if m.get((e.source_id, e.subject_ref)) == subject]


# Summaries ---------------------------------------------------------------------------------------------------

class SummariesView(Contract):
    job_id: str
    state: State
    reason: str | None = None
    level: Literal["session", "daily", "monthly"]
    window: Interval | None = None
    window_clipped: bool = False
    total: int = 0
    offset: int = 0
    summaries: tuple[sm.Summary, ...] = ()
    reads: tuple[SourceRead, ...] = ()  # sessions: per source read state
    statement: str = sm.STATEMENT


@router.get("/investigations/{job_id}/summaries")
def job_summaries(job_id: str, request: Request, conn: Conn, who: Reader,
                  level: Literal["session", "daily", "monthly"],
                  subject: Annotated[str | None, Query(min_length=1, max_length=256)] = None,
                  start: Annotated[datetime | None, Query(alias="from")] = None,
                  end: Annotated[datetime | None, Query(alias="to")] = None,
                  offset: Annotated[int, Query(ge=0)] = 0,
                  limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = MAX_PAGE) -> SummariesView:
    j = _job(conn, request, who, job_id, "summaries.read")
    if level == "session":
        _need_evidence(who)
    subjects = _subjects(j, who, "summaries.read", (subject,) if subject else j.plan.subject_ids)
    window, clipped = _window(j, start, end)
    view = {"job_id": job_id, "level": level, "window": window, "window_clipped": clipped}
    if j.expired:
        return SummariesView(**view, state="expired", reason="run_data_expired")
    if level == "session":
        return _sessions(j, who, subject, window, view)
    out: list[sm.Summary] = []
    for s in subjects:
        data = j.data(s)
        days = j.days(s, window, data)
        out += days if level == "daily" else sm.monthly(j.id, j.plan, s, data, window, j.avail, days)
    page = out[offset:offset + limit]
    sm.save(conn, page)
    return SummariesView(**view, state="available", total=len(out), offset=offset, summaries=tuple(page))


def _sessions(j: _Job, who: Principal, subject: str | None, window: Interval, view: dict) -> SummariesView:
    cfg: sm.SummaryConfig | None = getattr(j.request.app.state, "summary_config", None)
    if subject is None or "from" not in j.request.query_params or "to" not in j.request.query_params:
        raise ApiError(422, "session_window_required", "sessions need a subject, from and to")
    if cfg is None:
        return SummariesView(**view, state="config_unset")
    if (window.end - window.start).total_seconds() > cfg.max_span_seconds:
        raise ApiError(422, "window_too_large", "the session window exceeds the configured maximum",
                       {"max_span_seconds": cfg.max_span_seconds})
    out = asyncio.run(_read_live(j, window, cfg.max_events, cfg.source_timeout_seconds))
    if isinstance(out, str):
        if out != "scope_expired":
            raise runs._deny(j.conn, who, "summaries.sessions", j.plan.scope_ref, out)
        return SummariesView(**view, state="expired", reason=out)
    events, reads = out
    items = sm.sessions(j.id, j.plan, subject, _of_subject(j, events, subject), reads, j.data(subject), j.avail,
                        cfg.session_gap_seconds)
    sm.save(j.conn, items)
    audit(j.conn, who.user_id, "summaries.sessions", "job", j.id, "granted")
    return SummariesView(**view, state="available", total=len(items), summaries=tuple(items), reads=reads)


# Change-point drill ------------------------------------------------------------------------------------------

class DrillWindow(Contract):
    rollup: sm.Summary
    days: tuple[sm.Summary, ...]


class DrillView(Contract):
    job_id: str
    state: State
    reason: str | None = None
    change_id: str
    change: ChangePoint | None = None
    subject_ref: str | None = None
    before: DrillWindow | None = None
    after: DrillWindow | None = None
    change_day: sm.Summary | None = None
    live: Literal["available", "not_requested", "config_unset", "expired", "unavailable"] = "not_requested"
    live_reason: str | None = None
    sessions: tuple[sm.Summary, ...] = ()
    reads: tuple[SourceRead, ...] = ()
    correlation: Correlation | None = None  # 09A chains of the change day (None: correlation not configured)
    statement: str = sm.STATEMENT


def _change(j: _Job, cid: str) -> ChangePoint:
    for (raw,) in j.conn.execute("SELECT record_json FROM analytics_changes WHERE job_id = ? AND "
                                 "(expires_at IS NULL OR expires_at > ?)", (j.id, ts(now_utc()))):
        p = ChangePoint.model_validate_json(raw)
        if sm.change_id(p.source_id, p.subject_ref, p.feature.value, p.key, p.day) == cid:
            return p
    raise ApiError(404, "change_not_found", "no such change point for this job")


@router.get("/investigations/{job_id}/changes/{change_id}/drill")
def drill(job_id: str, change_id: str, request: Request, conn: Conn, who: Evidence, live: bool = True) -> DrillView:
    j = _job(conn, request, who, job_id, "summaries.drill")
    if j.expired:
        return DrillView(job_id=job_id, change_id=change_id, state="expired", reason="run_data_expired")
    p = _change(j, change_id)
    subject = j.subjects_by_ref.get((p.source_id, p.subject_ref))
    if subject is None:
        raise ApiError(409, "change_subject_unresolved", "the change point's subject is not a subject of this run")
    _subjects(j, who, "summaries.drill", (subject,))
    lo, hi = sm.clip(p.before.period, j.plan), sm.clip(p.after.period, j.plan)
    if lo is None or hi is None:
        raise ApiError(409, "change_outside_run", "the change point's windows lie outside the run interval")
    data = j.data(subject)
    days = j.days(subject, Interval(start=lo.start, end=hi.end), data)
    win = {w: DrillWindow(rollup=sm.rollup(j.id, j.plan, subject, "window", period, data, j.avail, days),
                          days=tuple(d for d in days if period.start <= d.period.start < period.end))
           for w, period in (("before", lo), ("after", hi))}
    day_start = datetime.combine(p.day, time(), UTC)
    change_day = next((d for d in days if d.period.start <= day_start < d.period.end), None)
    view = DrillView(job_id=job_id, state="available", change_id=change_id, change=p, subject_ref=subject,
                     before=win["before"], after=win["after"], change_day=change_day)
    stored = [win["before"].rollup, win["after"].rollup, *days]
    if live:
        view, extra = _drill_live(j, who, view, subject, change_id, day_start, data)
        stored += extra
    sm.save(conn, stored)
    return view


def _drill_live(j: _Job, who: Principal, view: DrillView, subject: str, cid: str, day_start: datetime,
                data: sm.SubjectData) -> tuple[DrillView, list[sm.Summary]]:
    scfg = getattr(j.request.app.state, "summary_config", None)
    ccfg = getattr(j.request.app.state, "correlation_config", None)
    if scfg is None and ccfg is None:
        return view.model_copy(update={"live": "config_unset"}), []
    window = sm.clip(Interval(start=day_start, end=day_start + DAY), j.plan)
    if window is None:
        return view.model_copy(update={"live": "unavailable", "live_reason": "change_day_outside_run"}), []
    cap = max(c.max_events for c in (scfg, ccfg) if c is not None)
    timeout = min(c.source_timeout_seconds for c in (scfg, ccfg) if c is not None)
    out = asyncio.run(_read_live(j, window, cap, timeout))
    if isinstance(out, str):
        if out != "scope_expired":
            raise runs._deny(j.conn, who, "summaries.drill", j.plan.scope_ref, out)
        return view.model_copy(update={"live": "expired", "live_reason": out}), []
    events, reads = out
    audit(j.conn, who.user_id, "summaries.drill", "job", j.id, "granted")
    items = [] if scfg is None else sm.sessions(j.id, j.plan, subject, _of_subject(j, events, subject), reads, data,
                                                j.avail, scfg.session_gap_seconds)
    corr = None
    if ccfg is not None:
        anchor = Anchor(kind="change_point", id=cid, subject_id=subject, period=window)
        corr = correlate(resolved_frame(events, j.subjects_by_ref), anchor, window, ccfg, _lineage(j.conn),
                         salt=run_key(j.request.app.state.settings, j.plan.run_id), sources=reads)
    return view.model_copy(update={"live": "available", "sessions": tuple(items), "reads": reads,
                                   "correlation": corr}), items


# Multi-subject comparison ------------------------------------------------------------------------------------

class CompareRequest(Contract):
    subjects: tuple[str, ...] = Field(min_length=2, max_length=50)
    window: Interval | None = None  # default: the run interval; clipped to it, never widened
    level: Literal["daily", "monthly"] = "daily"
    narrative: bool = False


class SubjectComparison(Contract):
    subject_ref: str
    rollup: sm.Summary
    periods: tuple[sm.Summary, ...]


class NarrativeView(Contract):
    state: Literal["complete", "refused", "unavailable", "failed", "busy", "cancelled"]
    reason: str | None = None
    narrative: Narrative | None = None
    scope_violations: tuple[ScopeViolation, ...] = ()


class CompareView(Contract):
    job_id: str
    state: State
    reason: str | None = None
    window: Interval
    window_clipped: bool
    subjects: tuple[SubjectComparison, ...] = ()
    narrative: NarrativeView | None = None  # None: not requested
    statement: str = sm.STATEMENT


def _question(subjects: tuple[str, ...], window: Interval) -> str:
    return (f"Compare the machine summaries of run subjects {', '.join(subjects)} over "
            f"[{window.start.isoformat()}, {window.end.isoformat()}). Note differences in measured events, coverage "
            "gaps, unavailable windows and analytics flags, and what is unknown. Cite summary ids.")


@router.post("/investigations/{job_id}/compare-subjects")
def compare_subjects(job_id: str, body: CompareRequest, request: Request, conn: Conn, who: Reader,
                     inference_request_id: Annotated[str | None, Header(max_length=64,
                                                                        pattern=r"^[A-Za-z0-9_.-]+$")] = None
                     ) -> CompareView:
    j = _job(conn, request, who, job_id, "summaries.compare")
    subjects = _subjects(j, who, "summaries.compare", body.subjects)
    if len(subjects) < 2:
        raise ApiError(422, "two_subjects_required", "compare at least two distinct subjects of the run")
    window, clipped = _window(j, body.window.start if body.window else None, body.window.end if body.window else None)
    if j.expired:
        return CompareView(job_id=job_id, state="expired", reason="run_data_expired", window=window,
                           window_clipped=clipped)
    out = []
    for s in subjects:
        data = j.data(s)
        days = j.days(s, window, data)
        periods = days if body.level == "daily" else sm.monthly(j.id, j.plan, s, data, window, j.avail, days)
        out.append(SubjectComparison(subject_ref=s, periods=tuple(periods),
                                     rollup=sm.rollup(j.id, j.plan, s, "window", window, data, j.avail, days)))
    sm.save(conn, [x for c in out for x in (c.rollup, *c.periods)])
    audit(conn, who.user_id, "summaries.compare", "job", job_id, "granted")
    view = CompareView(job_id=job_id, state="available", window=window, window_clipped=clipped, subjects=tuple(out))
    if body.narrative:
        view = view.model_copy(update={"narrative": _narrative(j, who, subjects, window, out, inference_request_id)})
    return view


def _narrative(j: _Job, who: Principal, subjects: tuple[str, ...], window: Interval, out: list[SubjectComparison],
               request_id: str | None) -> NarrativeView:
    if "investigations.write" not in who.permissions:
        raise ApiError(403, "forbidden", "permission required", {"permission": "investigations.write"})
    state = j.request.app.state.registry.states.get("inference")
    cfg: sm.SummaryConfig | None = getattr(j.request.app.state, "summary_config", None)
    if state is None or state.status.value != "available":
        return NarrativeView(state="unavailable", reason="module_unavailable")
    if cfg is None or cfg.narrative is None:
        return NarrativeView(state="unavailable", reason="narrative_unset")
    ledger = _ledger(j.request, j.id, j.plan)
    budget, spent = ledger.budget, ledger.totals()
    if (budget.tokens is not None and spent.tokens >= budget.tokens) or (
            budget.requests is not None and spent.requests >= budget.requests):
        raise ApiError(409, "inference_budget_exhausted", "the job's inference budget is spent")
    call = CallContext.interactive(owner=who.user_id, request_id=request_id, job_id=j.id, ledger=ledger)
    inference = _inference(j.request, j.conn)
    audit(j.conn, who.user_id, "summaries.narrative", "job", j.id, "started")
    j.conn.commit()  # no write lock is held while the model runs
    items = [x for c in out for x in (c.rollup, *c.periods)]
    try:
        n = asyncio.run(narrate(inference, j.plan.subject_ids, items, _question(subjects, window), cfg.narrative,
                                call=call))
    except ScopeExpansionRefused as e:
        audit(j.conn, who.user_id, "summaries.narrative", "job", j.id, e.code)
        return NarrativeView(state="refused", reason=e.code, scope_violations=tuple(e.violations))
    except InferenceError as e:
        from argus.discovery.background import TRANSIENT, error_state
        audit(j.conn, who.user_id, "summaries.narrative", "job", j.id, e.code)
        if isinstance(e, TRANSIENT):
            return NarrativeView(state="cancelled" if e.code == "inference_cancelled" else "busy", reason=e.code)
        return NarrativeView(state=error_state(e), reason=e.code)
    for v in n.scope_violations:  # refusals tolerated within the limit are recorded too
        audit(j.conn, who.user_id, "summaries.narrative", "job", j.id, f"refused:{v.code}")
    audit(j.conn, who.user_id, "summaries.narrative", "job", j.id, "complete")
    return NarrativeView(state="complete", narrative=n, scope_violations=n.scope_violations)


# Retention ---------------------------------------------------------------------------------------------------

class RetainRequest(Contract):
    reason: str = Field(min_length=1, max_length=500)


@router.post("/investigations/{job_id}/summaries/{summary_id}/retain", status_code=201)
def retain_summary(job_id: str, summary_id: str, body: RetainRequest, request: Request, response: Response,
                   conn: Conn, who: Writer) -> sm.RetainedView:
    """Keep one temporary summary as case evidence: references and counts with a SHA-256 of its canonical JSON,
    the analyst and the reason. Idempotent per case and content (200 with created=false)."""
    j = _job(conn, request, who, job_id, "summaries.retain")
    s = None if j.expired else sm.load(conn, job_id, summary_id)
    if s is None:
        raise ApiError(404, "summary_not_found", "no such summary for this job; it may have expired with the run")
    _subjects(j, who, "summaries.retain", (s.subject_ref,))
    if s.level not in sm.RETAINABLE:
        audit(conn, who.user_id, "summaries.retain", "job", job_id, sm.SessionNotRetainable.code)
        conn.commit()
        raise ApiError(409, sm.SessionNotRetainable.code, "session summaries are not retained; preserve the cited "
                       "records as evidence excerpts instead (two-step preservation)")
    out = sm.retain(conn, j.case_id, sm.with_availability(s, j.avail), who.user_id, body.reason,
                    j.plan.retention.retained_evidence_days)
    audit(conn, who.user_id, "summaries.retain", "evidence", out.evidence_id, "granted" if out.created else "exists")
    if not out.created:
        response.status_code = 200
    return out
