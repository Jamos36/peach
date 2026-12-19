"""Historical correlation (09A): context expansion around an anchor and stored links of an event.

    GET /investigations/{job_id}/correlation?anchor=&before=&after=[&co_occurrence=&refresh=]
        anchor: a candidate id (cand-...), a retained finding of this job (fnd-...), or `event` with
        source and event_id and/or locator. before/after: seconds around the anchor period, at most the configured
        maximum (422 otherwise). The window is clipped to the run interval, never widened (window_clipped).
    GET /investigations/{job_id}/correlation/links?source=&event_id=&locator=
        followed links touching one event reference in the job's stored summaries (no source contact).

Gate (expansion reads records live): evidence.read -> case membership (404) -> correlation module available (424)
-> approved scope re-checked when binding the run's sources (403 / expired). Events are never stored; the summary
(references, times, counts, key digests, link metadata) is stored job-scoped and expires with the checkpoints. A
stored summary for the same anchor, window and configuration is returned without contacting sources unless
refresh=true. Site configuration: `app.state.correlation_config` (`<config_dir>/correlation.json`, approved
envelope like analytics; None reports config_unset).
"""

import asyncio
import sqlite3
from datetime import timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request

from argus.auth import Conn, Principal, load_in_scope, require
from argus.cases.scopes import ScopeDenied
from argus.contracts import (
    Contract,
    ErrorEnvelope,
    EventRef,
    EvidenceStatus,
    Interval,
    RunPlan,
    SourceRequest,
    config_hash,
)
from argus.correlation import Anchor, Correlation, CorrelationConfig, Link, Observation, correlate
from argus.correlation import store as summaries
from argus.correlation.links import run_key
from argus.correlation.retrieve import clip, resolved_frame, retrieve, subject_map
from argus.db import audit, list_sources
from argus.discovery import findings as finding_store
from argus.discovery.background import load_candidates
from argus.inference.scoped import EvidenceScope, open_scope
from argus.jobs.binding import SourceUnavailable
from argus.jobs.runners import _load_site_config
from argus.settings import Settings

from . import runs
from .errors import ApiError

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})

Reader = Annotated[Principal, Depends(require("investigations.read"))]
Evidence = Annotated[Principal, Depends(require("evidence.read"))]
CORRELATION_FILE = "correlation.json"
_TICK = timedelta(microseconds=1)


class CorrelationSiteConfig(Contract):
    approved: bool
    approved_by: str | None = None
    version: str
    config: CorrelationConfig


def load_correlation_config(settings: Settings) -> CorrelationConfig | None:
    """The approved site correlation configuration, or None (missing, not approved or invalid)."""
    return _load_site_config(settings, CORRELATION_FILE, CorrelationSiteConfig, "correlation")


class CorrelationView(Contract):
    job_id: str
    state: Literal["available", "expired", "config_unset"]
    reason: str | None = None
    stored: bool = False  # returned from the stored summary without contacting sources
    correlation: Correlation | None = None


class LinkView(Contract):
    link: Link
    earlier: Observation
    later: Observation


class LinksView(Contract):
    job_id: str
    state: Literal["available", "expired", "config_unset"]
    ref: EventRef
    links: tuple[LinkView, ...] = ()


def _require_module(request: Request) -> CorrelationConfig | None:
    state = request.app.state.registry.states.get("correlation")
    if state is None or state.status.value != "available":
        raise ApiError(424, "module_unavailable", "the correlation module is not available",
                       {"module": "correlation"})
    return getattr(request.app.state, "correlation_config", None)


def _lineage(conn: sqlite3.Connection) -> dict[str, str]:
    return {c.id: v for c in list_sources(conn) if isinstance(v := c.options.get("derived_from"), str)}


def _ref(source: str | None, event_id: str | None, locator: str | None) -> EventRef:
    if not source or not (event_id or locator):
        raise ApiError(422, "reference_required", "give a source and a source event id or raw locator")
    return EventRef(source_id=source, source_event_id=event_id, raw_locator=locator)


def _anchor(conn: sqlite3.Connection, request: Request, job_id: str, plan: RunPlan, anchor: str,
            ref: EventRef | None) -> Anchor:
    """Candidate or finding anchors; an event anchor's period is found when its event is looked up."""
    if anchor.startswith("cand-"):
        cfg = getattr(request.app.state, "discovery_config", None)
        state, items = load_candidates(conn, job_id, cfg) if cfg is not None else ("config_unset", ())
        c = next((c for c in items if c.candidate_id == anchor), None)
        if c is None:
            raise ApiError(404, "anchor_not_found", "no such candidate for this job", {"state": state})
        return Anchor(kind="candidate", id=anchor, subject_id=c.subject_ref, period=c.period)
    if anchor.startswith("fnd-"):
        f = finding_store.load(conn, anchor)
        if f is None or f.job_id != job_id:
            raise ApiError(404, "anchor_not_found", "no such finding for this job")
        return Anchor(kind="finding", id=anchor, subject_id=f.finding.subject_ref, period=f.finding.period,
                      refs=f.finding.event_refs)
    if anchor == "event":
        if ref.source_id not in plan.source_ids:
            raise ApiError(422, "evidence_out_of_scope", "the anchor event must be a record of a source of this run")
        return Anchor(kind="event", period=Interval(start=plan.interval.start, end=plan.interval.start + _TICK),
                      refs=(ref,))
    raise ApiError(422, "invalid_anchor", "anchor must be a candidate id, a finding id or 'event'")


async def _event_anchor(scope: EvidenceScope, anchor: Anchor, timeout: float) -> Anchor | str:
    """The event anchor with its own time as period, or the lookup status when it cannot be used."""
    ref = anchor.refs[0]
    src = scope.sources[ref.source_id]
    req = SourceRequest(run_id=scope.run_id, source_id=ref.source_id, subject_refs=src.subject_refs,
                        fields=src.fields, tenant=src.tenant, interval=scope.interval)
    try:
        result = await asyncio.wait_for(src.adapter.evidence_lookup(ref, req), timeout)
    except Exception:  # noqa: BLE001 - status code only
        return EvidenceStatus.unavailable.value
    if result.status != EvidenceStatus.found:
        return result.status.value
    if not scope.admits(result.event, ref.source_id):
        return "outside_frozen_scope"
    e = result.event
    return anchor.model_copy(update={"period": Interval(start=e.timestamp, end=e.timestamp + _TICK),
                                     "subject_id": e.subject_ref, "refs": (EventRef(
                                         source_id=e.source_id, source_event_id=e.source_event_id,
                                         raw_locator=e.raw_locator),)})


@router.get("/investigations/{job_id}/correlation")
def job_correlation(job_id: str, request: Request, conn: Conn, who: Evidence,
                    anchor: Annotated[str, Query(min_length=1, max_length=64)],
                    before: Annotated[int, Query(ge=0)], after: Annotated[int, Query(ge=0)],
                    source: Annotated[str | None, Query(max_length=64)] = None,
                    event_id: Annotated[str | None, Query(max_length=500)] = None,
                    locator: Annotated[str | None, Query(max_length=500)] = None,
                    co_occurrence: bool = False, refresh: bool = False) -> CorrelationView:
    row = load_in_scope(conn, who, "job", job_id, action="correlation.expand")
    cfg = _require_module(request)
    if cfg is None:
        return CorrelationView(job_id=job_id, state="config_unset")
    if before > cfg.max_before_seconds or after > cfg.max_after_seconds:
        raise ApiError(422, "window_too_large", "before/after exceed the configured maximum",
                       {"max_before_seconds": cfg.max_before_seconds, "max_after_seconds": cfg.max_after_seconds})
    plan = RunPlan.model_validate_json(row["plan_json"])
    ref = _ref(source, event_id, locator) if anchor == "event" else None
    a = _anchor(conn, request, job_id, plan, anchor, ref)
    if runs._run_data_expired(conn, row):
        return CorrelationView(job_id=job_id, state="expired", reason="run_data_expired")
    key = config_hash({"anchor": anchor, "ref": ref and ref.model_dump(mode="json"), "before": before,
                       "after": after, "co_occurrence": co_occurrence, "config": cfg.model_dump(mode="json")})
    if not refresh and (kept := summaries.load(conn, job_id, key)) is not None:
        return CorrelationView(job_id=job_id, state="available", stored=True, correlation=kept)
    try:
        scope = open_scope(conn, plan, row["case_id"], request.app.state.settings,
                           factory=request.app.state.adapter_factory,
                           directory=getattr(request.app.state, "identity_directory", None))
    except ScopeDenied as e:
        if e.code == "scope_expired":
            return CorrelationView(job_id=job_id, state="expired", reason=e.code)
        raise runs._deny(conn, who, "correlation.expand", plan.scope_ref, e.code) from None
    except SourceUnavailable as e:
        raise ApiError(424, e.code, "a source of this run cannot be used with its current configuration") from None
    subjects = subject_map(conn, plan, getattr(request.app.state, "identity_directory", None))
    audit(conn, who.user_id, "correlation.expand", "job", job_id, "granted")
    conn.commit()  # no write lock while sources are read

    async def expand() -> Anchor | tuple:
        try:
            found = a
            if a.kind == "event":
                found = await _event_anchor(scope, a, cfg.source_timeout_seconds)
                if isinstance(found, str):
                    return found
            window, clipped = clip(Interval(start=found.period.start - timedelta(seconds=before),
                                            end=found.period.end + timedelta(seconds=after)), plan.interval)
            if window is None:
                return found, None, clipped, [], ()
            events, reads = await retrieve(scope, window, cfg.max_events, cfg.source_timeout_seconds)
            return found, window, clipped, events, reads
        finally:
            await scope.release()

    out = asyncio.run(expand())
    if isinstance(out, str):
        raise ApiError(404 if out in ("not_found", "expired") else 409, "anchor_unavailable",
                       "the anchor event cannot be read within the run scope", {"status": out})
    found, window, clipped, events, reads = out
    if found.kind == "event":  # the looked-up subject reference -> approved subject id
        found = found.model_copy(update={"subject_id": subjects.get((found.refs[0].source_id, found.subject_id))})
    if window is None:
        raise ApiError(409, "anchor_outside_run", "the anchor period lies outside the run interval")
    result = correlate(resolved_frame(events, subjects), found, window, cfg, _lineage(conn),
                       salt=run_key(request.app.state.settings, plan.run_id),
                       window_clipped=clipped, co_occurrence=co_occurrence, sources=reads)
    summaries.save(conn, job_id, key, result)
    return CorrelationView(job_id=job_id, state="available", correlation=result)


@router.get("/investigations/{job_id}/correlation/links")
def event_links(job_id: str, request: Request, conn: Conn, who: Reader,
                source: Annotated[str, Query(max_length=64)],
                event_id: Annotated[str | None, Query(max_length=500)] = None,
                locator: Annotated[str | None, Query(max_length=500)] = None) -> LinksView:
    row = load_in_scope(conn, who, "job", job_id)
    cfg = _require_module(request)
    ref = _ref(source, event_id, locator)
    if cfg is None:
        return LinksView(job_id=job_id, state="config_unset", ref=ref)
    if runs._run_data_expired(conn, row):
        return LinksView(job_id=job_id, state="expired", ref=ref)
    return LinksView(job_id=job_id, state="available", ref=ref, links=tuple(
        LinkView(link=lk, earlier=a, later=b) for lk, a, b in summaries.links_of(conn, job_id, ref)))

