"""Command and script review (11B). Case members with evidence.read only (load_in_scope: 404 otherwise, audited).

    GET  /investigations/{job_id}/commands             one page of parsed launches read live within the frozen scope
    GET  /investigations/{job_id}/commands/frequency   per-shape counts: window vs the rest of the run, peers optional
    POST /investigations/{job_id}/commands/summary     optional model hypothesis for one record (re-read at the source)

Gate: permission -> case membership -> commands module available (424) -> frozen scope covers source, subject and
day (403, the 05A explorer gate) -> site configuration (`config_unset`) -> source adapter. Records are read live
like the event explorer and parsed in memory (11A); every text in a response is redacted, bounded, inert plain
text. Nothing is stored: no parsed command, shape, count or summary is written to the database, scratch or logs
(audit rows carry action codes only). Captured script text is not part of the normalized event contract yet, so
pages carry launch evidence only and say so (`captures: not_mapped`).

Encoded content and obfuscation flags are review reasons only; nothing here raises an alert (see
argus.commands.policy.may_alert, used by alerts).

Site configuration: `<config_dir>/commands.json`, the approved envelope `{"approved", "approved_by", "version",
"config": ReviewConfig}`; loaded once into `app.state.commands_config` (tests may set it directly).
"""

import asyncio
import contextlib
import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Query, Request
from pydantic import Field

from argus.auth import Conn, Principal, require
from argus.cases.scopes import ScopeDenied
from argus.commands import (
    ParsedCapture,
    ParsedCommand,
    ReviewConfig,
    launch_from_event,
    parse_launch,
    parse_records,
)
from argus.commands.review import HistoryState, ShapeFrequency, Tally, compare, outside, shape
from argus.commands.summary import CommandSummary, summarize
from argus.contracts import (
    Contract,
    ErrorEnvelope,
    EventRef,
    EvidenceStatus,
    Interval,
    NormalizedEvent,
    Notice,
    SourceAdapter,
    SourceRequest,
    UtcDatetime,
)
from argus.db import audit
from argus.inference.errors import (
    InferenceBusy,
    InferenceCancelled,
    InferenceError,
    InferenceQueueFull,
    ModelRouteUnavailable,
)
from argus.inference.redact import Redactor
from argus.inference.scheduler import CallContext, UsageLedger, shared
from argus.inference.service import Inference
from argus.jobs.binding import RUN_FIELDS, SourceUnavailable, subject_refs
from argus.jobs.budgets import job_budget
from argus.jobs.runners import _load_site_config
from argus.pipeline import day_windows
from argus.settings import Settings

from . import runs
from .errors import ApiError

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})

Evidence = Annotated[Principal, Depends(require("evidence.read"))]
Writer = Annotated[Principal, Depends(require("investigations.write"))]

COMMANDS_FILE = "commands.json"
MAX_PAGE = 200
_SUBJECT = r"^[A-Za-z0-9_.:@-]{1,128}$"
_UNSET = object()
TRANSIENT = (InferenceBusy, InferenceCancelled, InferenceQueueFull)


class CommandsSiteConfig(Contract):
    approved: bool
    approved_by: str | None = Field(default=None, min_length=1)
    version: str = Field(min_length=1)
    config: ReviewConfig


def load_commands_config(settings: Settings) -> ReviewConfig | None:
    """The approved site command review configuration, or None (missing, not approved or invalid)."""
    return _load_site_config(settings, COMMANDS_FILE, CommandsSiteConfig, "commands")


# Views -----------------------------------------------------------------------------------------------------

State = Literal["available", "expired", "config_unset"]


class CommandRow(Contract):
    timestamp: UtcDatetime
    day: date  # UTC day: the timeline link target
    subject_ref: str | None
    device_ref: str | None
    shape: str  # executable + option skeleton without values
    parsed: ParsedCommand  # redacted, bounded, inert text; lineage resolved among this page's records only
    link: runs.SourceLink


class CommandPage(Contract):
    job_id: str
    state: State
    reason: str | None = None
    source_id: str
    interval: Interval
    subject: str | None = None
    commands: tuple[CommandRow, ...] = ()
    captures: tuple[ParsedCapture, ...] = ()
    captures_state: Literal["not_mapped"] = "not_mapped"  # normalized events carry no captured script text yet
    lineage_basis: Literal["page"] = "page"  # parents are looked up among the records of this page only
    without_process: int = 0  # in-scope records of this page with no process data
    uncitable: int = 0  # process records without an event id or locator: not shown (no evidence link)
    withheld: int = 0  # rows the adapter returned outside the frozen scope; dropped, never shown
    next_cursor: str | None = None
    truncated: bool = False
    returned: int = 0
    warnings: tuple[Notice, ...] = ()


class FrequencyView(Contract):
    job_id: str
    state: State
    reason: str | None = None
    source_id: str
    subject: str | None = None
    window: Interval | None = None
    comparison: tuple[Interval, ...] = ()  # the run interval outside the window
    history: HistoryState | None = None  # covered: comparison counts and first-seen labels are measured
    peers: Literal["off", "compared", "unknown", "none"] | None = None
    scanned_events: int = 0
    max_scan_events: int | None = None
    shapes: tuple[ShapeFrequency, ...] = ()


class SummaryRequest(Contract):
    source_id: str | None = Field(default=None, max_length=64)
    raw_locator: str | None = Field(default=None, max_length=500)
    source_event_id: str | None = Field(default=None, max_length=500)


class SummaryView(Contract):
    state: Literal["complete", "unavailable", "failed", "busy", "cancelled"]
    reason: str | None = None
    label: Literal["model_hypothesis"] = "model_hypothesis"
    summary: CommandSummary | None = None


# Shared ----------------------------------------------------------------------------------------------------

def _require_module(request: Request, module: str = "commands") -> None:
    state = request.app.state.registry.states.get(module)
    if state is None or state.status.value != "available":
        raise ApiError(424, "module_unavailable", f"the {module} module is not available", {"module": module})


def _config(request: Request) -> ReviewConfig | None:
    cfg = getattr(request.app.state, "commands_config", _UNSET)
    if cfg is _UNSET:
        cfg = request.app.state.commands_config = load_commands_config(request.app.state.settings)
    return cfg


def _gate(conn: sqlite3.Connection, request: Request, who: Principal, job_id: str, source: str | None,
          window: date | None, subject: str | None, action: str) -> runs._Gated:
    g = runs._gate_job(conn, request, who, job_id, source, window, action)
    if subject is not None and subject not in g.plan.subject_ids:
        raise runs._deny(conn, who, action, g.plan.scope_ref, "subject_out_of_scope")
    _require_module(request)
    return g


def _inside(source_id: str, refs: tuple[str, ...], interval: Interval, e: NormalizedEvent) -> bool:
    return e.source_id == source_id and e.subject_ref in refs and interval.contains(e.timestamp)


def _ref(e: NormalizedEvent) -> EventRef:
    return EventRef(source_id=e.source_id, source_event_id=e.source_event_id, raw_locator=e.raw_locator)


async def _one_page(adapter: SourceAdapter, req: SourceRequest):
    pages = adapter.stream_pages(req)
    try:
        return await runs._bounded(anext(pages, None))
    finally:
        with contextlib.suppress(Exception):
            await pages.aclose()


# Page of parsed launches -----------------------------------------------------------------------------------

@router.get("/investigations/{job_id}/commands")
def commands_page(job_id: str, request: Request, conn: Conn, who: Evidence,
                  subject: Annotated[str | None, Query(pattern=_SUBJECT)] = None,
                  source: Annotated[str | None, Query(max_length=64)] = None,
                  window: Annotated[date | None, Query(description="UTC day inside the run interval")] = None,
                  cursor: Annotated[str | None, Query(max_length=2000)] = None,
                  limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 50) -> CommandPage:
    """One page read live within the frozen scope (like the event explorer); process records are parsed in memory
    and returned once. Records without process data are counted, not shown."""
    g = _gate(conn, request, who, job_id, source, window, subject, "commands.browse")
    source_id = source or g.plan.source_ids[0]
    base = {"job_id": job_id, "source_id": source_id, "interval": g.interval, "subject": subject}
    if g.expired:
        return CommandPage(state="expired", reason=g.expired, **base)
    cfg = _config(request)
    if cfg is None:
        return CommandPage(state="config_unset", **base)
    adapter, refs = runs._adapter(request, g.cfg, (subject,) if subject else g.plan.subject_ids, g.plan.interval,
                                  g.plan.run_id)
    audit(conn, who.user_id, "commands.browse", "job", job_id, "granted")
    conn.commit()
    req = SourceRequest(run_id=g.plan.run_id, source_id=source_id, subject_refs=refs, fields=RUN_FIELDS,
                        interval=g.interval, cursor=cursor, page_size=limit)
    try:
        page = asyncio.run(_one_page(adapter, req))
    except ValueError:
        raise ApiError(409, "cursor_invalid", "the cursor does not belong to this source snapshot; reload the "
                                              "first page") from None
    except Exception as e:  # noqa: BLE001
        raise runs._source_failure(e) from None
    if page is None:
        return CommandPage(state="available", **base)
    inside = [e for e in page.events if _inside(source_id, refs, g.interval, e)]
    launches = [(e, launch_from_event(e)) for e in inside if e.process is not None]
    cited = [(e, r) for e, r in launches if r is not None]
    parsed, _ = parse_records([r for _, r in cited], (), cfg.parse)
    rows = tuple(CommandRow(timestamp=e.timestamp, day=e.timestamp.astimezone(UTC).date(), subject_ref=e.subject_ref,
                            device_ref=e.device_ref, shape=shape(p), parsed=p, link=runs._link(g.cfg, _ref(e)))
                 for (e, _), p in zip(cited, parsed, strict=True))
    return CommandPage(state="available", commands=rows, without_process=len(inside) - len(launches),
                       uncitable=len(launches) - len(cited), withheld=len(page.events) - len(inside),
                       next_cursor=page.next_cursor, truncated=page.truncated, returned=page.counts.returned,
                       warnings=page.warnings, **base)


# Frequency comparison --------------------------------------------------------------------------------------

def _covered(conn: sqlite3.Connection, job_id: str, source_id: str, periods: tuple[Interval, ...]) -> bool:
    """Every UTC day of `periods` lies inside committed, complete windows of the run for this source."""
    spans = []
    for cp in conn.execute("SELECT window_start, window_end, meta_json FROM checkpoints WHERE job_id = ? AND "
                           "source_id = ?", (job_id, source_id)):
        meta = json.loads(cp["meta_json"] or "{}")
        if not meta.get("subjects_incomplete") and not meta.get("truncated"):
            spans.append((datetime.fromisoformat(cp["window_start"]), datetime.fromisoformat(cp["window_end"])))
    for period in periods:
        for w in day_windows(period, source_id):
            covered = sum((min(e, w.end) - max(s, w.start) for s, e in spans if s < w.end and e > w.start),
                          timedelta())
            if covered < w.end - w.start:
                return False
    return True


async def _scan(adapter: SourceAdapter, req: SourceRequest, source_id: str, owner: dict[str, str], cfg: ReviewConfig,
                tally: Tally, budget: list[int]) -> None:
    """Count launches per subject and shape over one interval. Stops (unknown) at the source's truncation or the
    shared scan bound. Events and parsed text are dropped as soon as they are counted."""
    pages = adapter.stream_pages(req)
    try:
        while True:
            page = await runs._bounded(anext(pages, None))
            if page is None:
                return
            for e in page.events:
                if e.source_id != source_id or e.subject_ref not in owner or not req.interval.contains(e.timestamp):
                    continue
                budget[0] += 1
                if budget[0] > cfg.max_scan_events:
                    tally.stop("scan_bound")
                    return
                record = launch_from_event(e) if e.process is not None else None
                if record is not None:
                    tally.add(owner[e.subject_ref], parse_launch(record, cfg.parse), e.timestamp)
            if page.truncated:
                tally.stop("source_truncated")
                return
    finally:
        with contextlib.suppress(Exception):
            await pages.aclose()


@router.get("/investigations/{job_id}/commands/frequency")
def commands_frequency(job_id: str, request: Request, conn: Conn, who: Evidence,
                       subject: Annotated[str | None, Query(pattern=_SUBJECT)] = None,
                       source: Annotated[str | None, Query(max_length=64)] = None,
                       window: Annotated[date | None, Query(description="UTC day inside the run interval")] = None
                       ) -> FrequencyView:
    """Per shape of the subject's launches in the window: count / launches in the window, count / launches in the
    rest of the run, first seen in the run, and optionally how many other subjects of the run used the shape.
    Comparison figures are given only when the run covered every day of the comparison period and the live read
    finished inside the scan bound; otherwise `history` names why they are unknown."""
    g = _gate(conn, request, who, job_id, source, None, subject, "commands.frequency")  # whole run: history
    source_id = source or g.plan.source_ids[0]
    try:
        win = runs._window(g.plan, window)
    except ScopeDenied as e:
        raise runs._deny(conn, who, "commands.frequency", g.plan.scope_ref, e.code) from None
    if subject is None and len(g.plan.subject_ids) != 1:
        raise ApiError(422, "subject_required", "choose a subject of the run")
    subject = subject or g.plan.subject_ids[0]
    base = {"job_id": job_id, "source_id": source_id, "subject": subject}
    if g.expired:
        return FrequencyView(state="expired", reason=g.expired, **base)
    cfg = _config(request)
    if cfg is None:
        return FrequencyView(state="config_unset", **base)
    scanned = g.plan.subject_ids if cfg.compare_peers else (subject,)
    directory = getattr(request.app.state, "identity_directory", None)
    try:
        owner = {ref: s for s in scanned for ref in subject_refs(g.cfg, (s,), g.plan.interval, directory)}
    except SourceUnavailable as e:
        raise ApiError(424, e.code, "source cannot be used with its current configuration") from None
    adapter, refs = runs._adapter(request, g.cfg, tuple(scanned), g.plan.interval, g.plan.run_id)
    audit(conn, who.user_id, "commands.frequency", "job", job_id, "granted")
    conn.commit()
    periods = outside(g.plan.interval, win)

    def req(interval: Interval) -> SourceRequest:
        return SourceRequest(run_id=g.plan.run_id, source_id=source_id, subject_refs=refs, fields=RUN_FIELDS,
                             interval=interval, page_size=cfg.scan_page_size)

    async def scan() -> tuple[Tally, Tally | None, int]:
        budget = [0]
        try:
            w = Tally()
            await _scan(adapter, req(win), source_id, owner, cfg, w, budget)
            h = Tally() if periods else None
            for p in periods:
                if h is None or not w.complete:
                    break
                await _scan(adapter, req(p), source_id, owner, cfg, h, budget)
                if not h.complete:
                    break
            return w, h, min(budget[0], cfg.max_scan_events)
        finally:
            with contextlib.suppress(Exception):
                await adapter.cancel(g.plan.run_id)

    try:
        w, h, n = asyncio.run(scan())
    except Exception as e:  # noqa: BLE001
        raise runs._source_failure(e) from None
    if h is not None and not w.complete:
        h.stop(w.reason or "scan_bound")
    state, shapes = compare(subject, w, h, bool(periods) and _covered(conn, job_id, source_id, periods),
                            peers=scanned)
    peers = "off" if not cfg.compare_peers else "none" if len(scanned) < 2 else \
        "compared" if w.complete and (h is None or h.complete) else "unknown"
    return FrequencyView(state="available", window=win, comparison=periods, history=state, peers=peers,
                         scanned_events=n, max_scan_events=cfg.max_scan_events, shapes=shapes, **base)


# Model summary ---------------------------------------------------------------------------------------------

def _inference(request: Request, conn: sqlite3.Connection) -> Inference:
    factory = getattr(request.app.state, "inference_factory", None)  # tests replace the model route
    if factory is not None:
        return factory(conn, request.app.state.settings)
    return Inference.from_db(conn, request.app.state.settings,
                             transport=getattr(request.app.state, "inference_transport", None),
                             scheduler=getattr(request.app.state, "inference_scheduler", None) or shared())


@router.post("/investigations/{job_id}/commands/summary")
def commands_summary(job_id: str, body: SummaryRequest, request: Request, conn: Conn, who: Writer,
                     inference_request_id: Annotated[str | None, Header(max_length=64,
                                                                        pattern=r"^[A-Za-z0-9_.-]+$")] = None
                     ) -> SummaryView:
    """Model hypothesis for one launch record of the run, re-read at the source within the frozen scope and
    parsed again (the client never supplies command text). The model gets the redacted structure only, never
    decoded content. Unavailable (with a code, no text) when no route, data-class approval, limits or module."""
    if "evidence.read" not in who.permissions:
        raise ApiError(403, "forbidden", "permission required", {"permission": "evidence.read"})
    if not body.raw_locator and not body.source_event_id:
        raise ApiError(422, "reference_required", "give a raw locator or a source event id")
    g = _gate(conn, request, who, job_id, body.source_id, None, None, "commands.summary")
    source_id = body.source_id or g.plan.source_ids[0]
    if g.expired:
        return SummaryView(state="unavailable", reason=g.expired)
    cfg = _config(request)
    if cfg is None:
        return SummaryView(state="unavailable", reason="config_unset")
    if cfg.summary is None:
        return SummaryView(state="unavailable", reason="summary_unset")
    state = request.app.state.registry.states.get("inference")
    if state is None or state.status.value != "available":
        return SummaryView(state="unavailable", reason="module_unavailable")
    adapter, refs = runs._adapter(request, g.cfg, g.plan.subject_ids, g.plan.interval, g.plan.run_id)
    audit(conn, who.user_id, "commands.summary", "job", job_id, "started")
    conn.commit()  # no write lock is held while the source or the model is called
    ref = EventRef(source_id=source_id, source_event_id=body.source_event_id, raw_locator=body.raw_locator)
    req = SourceRequest(run_id=g.plan.run_id, source_id=source_id, subject_refs=refs, fields=RUN_FIELDS,
                        interval=g.plan.interval)
    try:
        found = asyncio.run(runs._bounded(adapter.evidence_lookup(ref, req)))
    except Exception as e:  # noqa: BLE001
        raise runs._source_failure(e) from None
    event = found.event
    if event is None or found.status is not EvidenceStatus.found:
        return SummaryView(state="unavailable", reason=f"record_{found.status.value}")
    if not _inside(source_id, refs, g.plan.interval, event):
        return SummaryView(state="unavailable", reason="outside_frozen_scope")
    record = launch_from_event(event) if event.process is not None else None
    if record is None:
        return SummaryView(state="unavailable", reason="no_process_record")
    parsed = parse_launch(record, cfg.parse)

    ledger = UsageLedger(request.app.state.db, job_id, job_budget(conn, job_id, g.plan))
    budget, spent = ledger.budget, ledger.totals()
    if (budget.tokens is not None and spent.tokens >= budget.tokens) or (
            budget.requests is not None and spent.requests >= budget.requests):
        raise ApiError(409, "inference_budget_exhausted", "the job's inference budget is spent")

    call = CallContext.interactive(owner=who.user_id, request_id=inference_request_id, job_id=job_id, ledger=ledger)
    redactor = Redactor(g.plan.subject_ids, refs, max_chars=cfg.summary.field_chars)
    try:
        result = asyncio.run(summarize(_inference(request, conn), parsed, redactor, cfg.summary, call=call))
    except TRANSIENT as e:
        outcome = SummaryView(state="cancelled" if isinstance(e, InferenceCancelled) else "busy", reason=e.code)
    except InferenceError as e:
        unusable = isinstance(e, ModelRouteUnavailable) or e.code == "data_class_not_allowed" or e.fallback_eligible
        outcome = SummaryView(state="unavailable" if unusable else "failed", reason=e.code)
    else:
        outcome = SummaryView(state="complete", summary=result)
    audit(conn, who.user_id, "commands.summary", "job", job_id, outcome.reason or outcome.state)
    return outcome
