"""Single-source investigations (05A): read-only estimate, idempotent launch of a resumable test run, measured
progress, per-day coverage from checkpoint counts, and a live event explorer with source links.

Gate order for every request that could reach a source: permission -> case membership (404 for non-members) ->
approved scope covers subject, source and interval (403 with a scope code) -> source configured and its module
available (424) -> adapter factory. A refusal at any step means no adapter was built and no query was sent.

Nothing here stores events: explorer pages are read live from the adapter within the run's frozen plan and
returned once. Coverage uses the checkpoint counts the worker already commits (expiring with them).
"""

import asyncio
import contextlib
import hashlib
import json
import sqlite3
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import Field, NonNegativeInt

from argus.auth import Conn, Principal, load_in_scope, require
from argus.cases.scopes import ScopeDenied, check_scope
from argus.contracts import (
    AggregateRequest,
    Budgets,
    Contract,
    CoverageRecord,
    ErrorEnvelope,
    EventRef,
    EvidenceStatus,
    Interval,
    JobState,
    NormalizedEvent,
    Notice,
    RunPlan,
    SourceAdapter,
    SourceRequest,
    UtcDatetime,
)
from argus.db import SourceConfig, audit, list_sources
from argus.jobs import (
    IdempotencyConflict,
    Investigation,
    create_job,
    server_run_id,
    set_state,
    to_investigation,
)
from argus.jobs.binding import (
    RUN_FIELDS,
    SourceUnavailable,
    build_adapter,
    check_plan_scope,
    load_source,
    subject_refs,
)
from argus.pipeline import KIND, day_windows

from .errors import ApiError
from .settings_routes import SourceStatus, source_statuses

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})

Reader = Annotated[Principal, Depends(require("investigations.read"))]
Writer = Annotated[Principal, Depends(require("investigations.write"))]
Evidence = Annotated[Principal, Depends(require("evidence.read"))]

SOURCE_TIMEOUT_SECONDS = 60
MAX_PAGE = 200
_SUBJECT = r"^[A-Za-z0-9_.:@-]{1,128}$"


# Request and response shapes -------------------------------------------------------------------------------

class SingleSourceDraft(Contract):
    """One subject, one source, one interval, inside an approved scope of the case."""

    case_id: str
    scope_id: str
    subject_id: str = Field(pattern=_SUBJECT)
    source_id: str
    reason: str = Field(min_length=1, max_length=500)
    interval: Interval
    budgets: Budgets = Budgets()
    test: bool = True


class EstimateView(Contract):
    """Measured figures only; None is unknown, never zero. `unknown` names the figures the source could not
    measure."""

    source_id: str
    interval: Interval
    windows: int  # UTC day windows the run will process (computed from the interval, not estimated)
    rows: NonNegativeInt | None
    transfer_bytes: NonNegativeInt | None
    queries: NonNegativeInt | None
    basis: tuple[str, ...]
    unknown: tuple[str, ...]
    truncated: bool
    warnings: tuple[Notice, ...]
    test: bool


class SourceOption(Contract):
    id: str
    kind: str
    name: str
    module_available: bool


class Progress(Contract):
    job_id: str
    state: JobState
    test: bool
    windows_committed: int
    windows_total: int | None  # None: not measured yet
    usage: dict[str, int]  # spent counters (rows, source_requests, ...)
    error_code: str | None
    cancel_requested: bool
    reason: str | None


class WindowCoverage(Contract):
    source_id: str
    start: UtcDatetime
    end: UtcDatetime
    state: Literal["examined", "incomplete", "not_committed"]
    committed_at: UtcDatetime | None = None
    events: int | None = None  # examined windows only: an incomplete or failed window is never a zero count
    events_observed: int | None = None  # rows accepted in an incomplete window (a lower bound, not a total)
    reason: str | None = None  # why a committed window is incomplete when known, e.g. before_retention (04D)
    invalid_rows: int | None = None
    source_rejected: int | None = None
    subjects_incomplete: int | None = None
    truncated: bool | None = None


class CoverageView(Contract):
    job_id: str
    state: Literal["available", "expired"]
    windows: tuple[WindowCoverage, ...]
    sources: tuple[SourceStatus, ...] = ()  # current status of the plan's sources (04D): last success, failure


class SourceLink(Contract):
    """Where the record lives. `url` is rendered from the source's link template as text; never fetched."""

    source_id: str
    source_event_id: str | None
    raw_locator: str | None
    url: str | None


class EventRow(Contract):
    timestamp: UtcDatetime
    original_offset_minutes: int | None
    precision: str
    subject_ref: str | None
    action: str | None
    resource: str | None
    outcome: str | None
    device_ref: str | None
    process_name: str | None
    mapping_version: str
    link: SourceLink


class EventPage(Contract):
    job_id: str
    state: Literal["available", "expired"]
    reason: str | None = None
    source_id: str
    interval: Interval
    events: tuple[EventRow, ...] = ()
    next_cursor: str | None = None
    truncated: bool = False
    returned: int = 0
    matched_total: int | None = None
    withheld: int = 0  # rows the adapter returned outside the frozen scope; dropped, never shown
    coverage: tuple[CoverageRecord, ...] = ()
    warnings: tuple[Notice, ...] = ()


class EvidenceView(Contract):
    job_id: str
    status: EvidenceStatus | Literal["expired"]
    reason: str | None = None
    event: EventRow | None = None
    link: SourceLink


# Shared gate -----------------------------------------------------------------------------------------------

def _deny(conn: sqlite3.Connection, who: Principal, action: str, object_id: str, code: str) -> ApiError:
    audit(conn, who.user_id, action, "scope", object_id, code)
    conn.commit()
    status = 404 if code == "scope_not_found" else 403
    return ApiError(status, code, "request is outside the approved scope", {"scope_check": code})


def _source(conn: sqlite3.Connection, request: Request, source_id: str) -> SourceConfig:
    try:
        cfg = load_source(conn, source_id)
    except SourceUnavailable as e:
        raise ApiError(424, e.code, "source is not configured") from None
    state = request.app.state.registry.states.get(cfg.kind)
    if state is None or state.status.value != "available":
        raise ApiError(424, "module_unavailable", "the source module for this source is not available",
                       {"module": cfg.kind, "status": state.status.value if state else "unknown"})
    return cfg


def _adapter(request: Request, cfg: SourceConfig, subjects: tuple[str, ...], interval: Interval, run_id: str
             ) -> tuple[SourceAdapter, tuple[str, ...]]:
    try:
        refs = subject_refs(cfg, subjects, interval, getattr(request.app.state, "identity_directory", None))
        adapter = build_adapter(request.app.state.adapter_factory, cfg, request.app.state.settings, run_id=run_id)
    except SourceUnavailable as e:
        raise ApiError(424, e.code, "source cannot be used with its current configuration") from None
    return adapter, refs


def _gate_draft(conn: sqlite3.Connection, who: Principal, body: SingleSourceDraft, action: str) -> None:
    load_in_scope(conn, who, "case", body.case_id, action=action)
    try:
        check_scope(conn, body.scope_id, case_id=body.case_id, subject_ids=(body.subject_id,),
                    source_ids=(body.source_id,), interval=body.interval)
    except ScopeDenied as e:
        raise _deny(conn, who, action, body.scope_id, e.code) from None


async def _bounded(coro):
    return await asyncio.wait_for(coro, SOURCE_TIMEOUT_SECONDS)


def _source_failure(e: Exception) -> ApiError:
    code = getattr(e, "code", None) or getattr(e, "reason", None)
    if isinstance(e, TimeoutError):
        code = "timeout"
    return ApiError(502, "source_error", "the source request failed",
                    {"source_code": code if isinstance(code, str) else type(e).__name__})


# Sources visible to analysts -------------------------------------------------------------------------------

@router.get("/investigations/sources")
def investigation_sources(request: Request, conn: Conn, _: Reader) -> list[SourceOption]:
    """Configured sources by id, kind and name only (no options, endpoints or secret references)."""
    states = request.app.state.registry.states
    return [SourceOption(id=c.id, kind=c.kind, name=c.name,
                         module_available=c.kind in states and states[c.kind].status.value == "available")
            for c in list_sources(conn)]


# Estimate --------------------------------------------------------------------------------------------------

@router.post("/investigations/estimate")
def estimate(body: SingleSourceDraft, request: Request, conn: Conn, who: Writer) -> EstimateView:
    """Read-only estimate after the scope check: the adapter's own estimate, plus a daily aggregate when the
    source reports no row count and supports aggregation. Unknown figures stay null and are listed."""
    _gate_draft(conn, who, body, "investigation.estimate")
    cfg = _source(conn, request, body.source_id)
    run_id = f"estimate-{hashlib.sha256(f'{who.user_id}|{datetime.now(UTC).isoformat()}'.encode()).hexdigest()[:16]}"
    adapter, refs = _adapter(request, cfg, (body.subject_id,), body.interval, run_id)
    audit(conn, who.user_id, "investigation.estimate", "source", body.source_id, "granted")
    conn.commit()
    req = SourceRequest(run_id=run_id, source_id=cfg.id, subject_refs=refs, fields=RUN_FIELDS,
                        interval=body.interval, budget=body.budgets)

    async def measure():
        try:
            est = await _bounded(adapter.estimate(req))
            rows, basis, truncated, warnings = est.rows, [est.basis], False, list(est.warnings)
            if rows is None and adapter.capabilities().aggregate:
                agg = await _bounded(adapter.aggregate(AggregateRequest(**req.model_dump(), bucket="day")))
                truncated, warnings = agg.truncated, warnings + list(agg.warnings)
                counts = [b.count for b in agg.buckets]
                if counts and not truncated and all(c is not None for c in counts):
                    rows = sum(counts)
                    basis.append("daily aggregate over the scope")
            return est, rows, tuple(basis), truncated, tuple(warnings)
        finally:
            with contextlib.suppress(Exception):
                await adapter.cancel(run_id)

    try:
        est, rows, basis, truncated, warnings = asyncio.run(measure())
    except Exception as e:  # noqa: BLE001 - reported by code or type name only
        raise _source_failure(e) from None
    warnings += _budget_notices(body.budgets, rows, est.transfer_bytes)
    figures = {"rows": rows, "transfer_bytes": est.transfer_bytes, "queries": est.queries}
    return EstimateView(source_id=cfg.id, interval=body.interval, windows=len(day_windows(body.interval, cfg.id)),
                        basis=basis, unknown=tuple(k for k, v in figures.items() if v is None), truncated=truncated,
                        warnings=warnings, test=body.test, **figures)


def _budget_notices(b: Budgets, rows: int | None, transfer: int | None) -> tuple[Notice, ...]:
    out = []
    if rows is not None and b.max_rows is not None and rows > b.max_rows:
        out.append(Notice(code="rows_over_budget", message="measured rows exceed the row budget; the run will "
                                                           "stop with partial results"))
    if transfer is not None and b.max_transfer_bytes_per_source is not None and \
            transfer > b.max_transfer_bytes_per_source:
        out.append(Notice(code="transfer_over_budget", message="measured transfer exceeds the transfer budget"))
    return tuple(out)


# Launch ----------------------------------------------------------------------------------------------------

# Optional analysis modules frozen into a plan whenever they are available at launch.
ANALYSIS_MODULES = ("analytics", "discovery")


def launch_modules(conn: sqlite3.Connection, request: Request, user_id: str, idempotency_key: str
                   ) -> tuple[str, ...]:
    """Modules frozen into a new plan: core, plus each analysis module available now. A repeated launch
    key keeps the modules recorded in its job, so a later module status change cannot turn a replay into a
    conflict."""
    existing = conn.execute("SELECT plan_json FROM jobs WHERE created_by = ? AND idempotency_key = ?",
                            (user_id, idempotency_key)).fetchone()
    if existing:
        return RunPlan.model_validate_json(existing["plan_json"]).modules
    states = request.app.state.registry.states
    return ("core", *(m for m in ANALYSIS_MODULES if m in states and states[m].status.value == "available"))


@router.post("/investigations/launch", status_code=201)
def launch(body: SingleSourceDraft, request: Request, response: Response, conn: Conn, who: Writer,
           idempotency_key: Annotated[str | None, Header(max_length=200)] = None) -> Investigation:
    """Queue a single-source run (kind investigation.single_source). The run id derives from the caller and the
    Idempotency-Key, so repeating the key with the same body returns the same run (200); a different body with
    the same key is 409. No source is contacted here."""
    if not idempotency_key:
        raise ApiError(400, "idempotency_key_required", "Idempotency-Key header is required")
    _gate_draft(conn, who, body, "job.create")
    _source(conn, request, body.source_id)
    run_id = server_run_id(who.user_id, idempotency_key)
    plan = RunPlan(run_id=run_id, purpose=body.reason, actor=who.username, scope_ref=body.scope_id,
                   subject_ids=(body.subject_id,), interval=body.interval, source_ids=(body.source_id,),
                   modules=launch_modules(conn, request, who.user_id, idempotency_key), analysis_mode="survey",
                   budgets=body.budgets, test=body.test)
    try:
        row, created = create_job(conn, body.case_id, plan, who.user_id, idempotency_key, kind=KIND)
    except IdempotencyConflict:
        raise ApiError(409, "idempotency_conflict", "Idempotency-Key was used for a different request") from None
    if not created:
        response.status_code = 200
        return to_investigation(row)
    set_state(conn, row["id"], JobState.estimated)
    row = set_state(conn, row["id"], JobState.queued, "test run" if body.test else None)
    audit(conn, who.user_id, "job.create", "job", row["id"], "queued")
    return to_investigation(row)


# Progress and coverage -------------------------------------------------------------------------------------

@router.get("/investigations/{job_id}/progress")
def progress(job_id: str, conn: Conn, who: Reader) -> Progress:
    row = load_in_scope(conn, who, "job", job_id)
    usage = dict(conn.execute("SELECT name, amount FROM job_usage WHERE job_id = ? ORDER BY name", (job_id,)))
    return Progress(job_id=job_id, state=row["state"], test=RunPlan.model_validate_json(row["plan_json"]).test,
                    windows_committed=row["windows_committed"], windows_total=row["windows_total"], usage=usage,
                    error_code=row["error_code"], cancel_requested=row["cancel_requested_at"] is not None,
                    reason=row["reason"])


def _run_data_expired(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """Committed windows whose checkpoints are gone: the run's retained counts expired."""
    kept = conn.execute("SELECT count(*) FROM checkpoints WHERE job_id = ?", (row["id"],)).fetchone()[0]
    return row["windows_committed"] > 0 and kept == 0


@router.get("/investigations/{job_id}/coverage")
def coverage(job_id: str, request: Request, conn: Conn, who: Reader) -> CoverageView:
    """Committed windows with their checkpoint counts, plus every UTC day of the plan no committed window
    overlaps as not_committed (pending or failed: a gap, never zero). Expires with the checkpoints."""
    row = load_in_scope(conn, who, "job", job_id)
    if _run_data_expired(conn, row):
        return CoverageView(job_id=job_id, state="expired", windows=())
    plan = RunPlan.model_validate_json(row["plan_json"])
    sources = tuple(source_statuses(conn, request.app.state.registry, who.user_id, tuple(plan.source_ids)))
    out = []
    for cp in conn.execute("SELECT * FROM checkpoints WHERE job_id = ?", (job_id,)):
        meta = json.loads(cp["meta_json"] or "{}")
        complete = not meta.get("subjects_incomplete") and not meta.get("truncated")
        out.append(WindowCoverage(
            source_id=cp["source_id"], start=cp["window_start"], end=cp["window_end"],
            state="examined" if complete else "incomplete", committed_at=cp["committed_at"],
            events=meta.get("events") if complete else None,
            events_observed=None if complete else meta.get("events"),
            reason="before_retention" if meta.get("before_retention") else None, invalid_rows=meta.get("invalid_rows"),
            source_rejected=meta.get("source_rejected"), subjects_incomplete=meta.get("subjects_incomplete"),
            truncated=meta.get("truncated")))
    touched = {(c.source_id, w.start.date()) for c in out for w in day_windows(Interval(start=c.start, end=c.end), "")}
    for src in plan.source_ids:
        for w in day_windows(plan.interval, src):
            if (src, w.start.date()) not in touched:
                out.append(WindowCoverage(source_id=src, start=w.start, end=w.end, state="not_committed"))
    return CoverageView(job_id=job_id, state="available",
                        windows=tuple(sorted(out, key=lambda c: (c.source_id, c.start))), sources=sources)


# Event explorer --------------------------------------------------------------------------------------------

def render_link(template: object, ref: EventRef) -> str | None:
    """Fill an http(s) link template with URL-encoded reference values. Text only; the server never fetches it."""
    if not isinstance(template, str) or not template.lower().startswith(("https://", "http://")):
        return None
    values = {"source_id": ref.source_id, "source_event_id": ref.source_event_id, "raw_locator": ref.raw_locator}
    out = template
    for key, value in values.items():
        token = "{" + key + "}"
        if token in out:
            if value is None:
                return None
            out = out.replace(token, quote(value, safe=""))
    return out


def _link(cfg: SourceConfig, ref: EventRef) -> SourceLink:
    return SourceLink(source_id=ref.source_id, source_event_id=ref.source_event_id, raw_locator=ref.raw_locator,
                      url=render_link(cfg.options.get("link_template"), ref))


def _row(cfg: SourceConfig, e: NormalizedEvent) -> EventRow:
    ref = EventRef(source_id=e.source_id, source_event_id=e.source_event_id, raw_locator=e.raw_locator)
    return EventRow(timestamp=e.timestamp, original_offset_minutes=e.original_offset_minutes,
                    precision=e.timestamp_precision.value, subject_ref=e.subject_ref, action=e.action,
                    resource=e.resource, outcome=e.outcome, device_ref=e.device_ref,
                    process_name=e.process.name if e.process else None, mapping_version=e.mapping_version,
                    link=_link(cfg, ref))


def _window(plan: RunPlan, window: date | None) -> Interval:
    if window is None:
        return plan.interval
    start = datetime.combine(window, time(), UTC)
    lo, hi = max(start, plan.interval.start), min(start + timedelta(days=1), plan.interval.end)
    if lo >= hi:
        raise ScopeDenied("interval_out_of_scope")
    return Interval(start=lo, end=hi)


class _Gated:
    def __init__(self, row: sqlite3.Row, plan: RunPlan, cfg: SourceConfig | None, interval: Interval,
                 expired: str | None):
        self.row, self.plan, self.cfg, self.interval, self.expired = row, plan, cfg, interval, expired


def _gate_job(conn: sqlite3.Connection, request: Request, who: Principal, job_id: str, source: str | None,
              window: date | None, action: str) -> _Gated:
    row = load_in_scope(conn, who, "job", job_id, action=action)
    plan = RunPlan.model_validate_json(row["plan_json"])
    source_id = source or plan.source_ids[0]
    try:
        interval = _window(plan, window)
        check_plan_scope(conn, plan, row["case_id"], source_id, interval)
    except ScopeDenied as e:
        if e.code == "scope_expired":
            return _Gated(row, plan, None, plan.interval, "scope_expired")
        raise _deny(conn, who, action, plan.scope_ref, e.code) from None
    if _run_data_expired(conn, row):
        return _Gated(row, plan, None, interval, "run_data_expired")
    return _Gated(row, plan, _source(conn, request, source_id), interval, None)


@router.get("/investigations/{job_id}/events")
def events(job_id: str, request: Request, conn: Conn, who: Evidence,
           source: Annotated[str | None, Query(max_length=64)] = None,
           window: Annotated[date | None, Query(description="UTC day (YYYY-MM-DD) inside the run interval")] = None,
           cursor: Annotated[str | None, Query(max_length=2000)] = None,
           limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 50) -> EventPage:
    """One bounded page read live from the source within the run's frozen scope. Events are not stored."""
    g = _gate_job(conn, request, who, job_id, source, window, "evidence.browse")
    source_id = source or g.plan.source_ids[0]
    if g.expired:
        return EventPage(job_id=job_id, state="expired", reason=g.expired, source_id=source_id, interval=g.interval)
    adapter, refs = _adapter(request, g.cfg, g.plan.subject_ids, g.plan.interval, g.plan.run_id)
    audit(conn, who.user_id, "evidence.browse", "job", job_id, "granted")
    conn.commit()
    req = SourceRequest(run_id=g.plan.run_id, source_id=source_id, subject_refs=refs, fields=RUN_FIELDS,
                        interval=g.interval, cursor=cursor, page_size=limit)  # one page is read, then closed

    async def first_page():
        pages = adapter.stream_pages(req)
        try:
            return await _bounded(anext(pages, None))
        finally:
            with contextlib.suppress(Exception):
                await pages.aclose()

    try:
        page = asyncio.run(first_page())
    except ValueError:
        raise ApiError(409, "cursor_invalid", "the cursor does not belong to this source snapshot; reload the "
                                              "first page") from None
    except Exception as e:  # noqa: BLE001
        raise _source_failure(e) from None
    if page is None:
        return EventPage(job_id=job_id, state="available", source_id=source_id, interval=g.interval)
    inside = [e for e in page.events if e.source_id == source_id and e.subject_ref in refs
              and g.interval.contains(e.timestamp)]
    return EventPage(job_id=job_id, state="available", source_id=source_id, interval=g.interval,
                     events=tuple(_row(g.cfg, e) for e in inside), next_cursor=page.next_cursor,
                     truncated=page.truncated, returned=page.counts.returned, matched_total=page.counts.matched_total,
                     withheld=len(page.events) - len(inside), coverage=page.coverage, warnings=page.warnings)


@router.get("/investigations/{job_id}/evidence")
def evidence_lookup(job_id: str, request: Request, conn: Conn, who: Evidence,
                    source: Annotated[str | None, Query(max_length=64)] = None,
                    locator: Annotated[str | None, Query(max_length=500)] = None,
                    event_id: Annotated[str | None, Query(max_length=500)] = None) -> EvidenceView:
    """Look one record up again through the adapter (raw locator first), within the run's frozen scope."""
    if not locator and not event_id:
        raise ApiError(422, "reference_required", "give a raw locator or a source event id")
    g = _gate_job(conn, request, who, job_id, source, None, "evidence.lookup")
    source_id = source or g.plan.source_ids[0]
    ref = EventRef(source_id=source_id, source_event_id=event_id, raw_locator=locator)
    if g.expired:
        return EvidenceView(job_id=job_id, status="expired", reason=g.expired,
                            link=SourceLink(source_id=source_id, source_event_id=event_id, raw_locator=locator,
                                            url=None))
    adapter, refs = _adapter(request, g.cfg, g.plan.subject_ids, g.plan.interval, g.plan.run_id)
    audit(conn, who.user_id, "evidence.lookup", "job", job_id, "granted")
    conn.commit()
    req = SourceRequest(run_id=g.plan.run_id, source_id=source_id, subject_refs=refs, fields=RUN_FIELDS,
                        interval=g.plan.interval)
    try:
        result = asyncio.run(_bounded(adapter.evidence_lookup(ref, req)))
    except Exception as e:  # noqa: BLE001
        raise _source_failure(e) from None
    event = result.event
    if event is not None and not (event.subject_ref in refs and g.plan.interval.contains(event.timestamp)):
        return EvidenceView(job_id=job_id, status=EvidenceStatus.unauthorized, reason="outside_frozen_scope",
                            link=_link(g.cfg, ref))
    return EvidenceView(job_id=job_id, status=result.status, reason=result.reason,
                        event=_row(g.cfg, event) if event else None, link=_link(g.cfg, ref))
