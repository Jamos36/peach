"""Framework mapping of findings (13B): candidate ATT&CK / ATLAS techniques, abstention and analyst decisions.

    POST /findings/{fid}/mappings/suggest[?model=true]   rule (and optional model) suggestions, or abstention
    POST /findings/{fid}/mappings/decide                 accept / reject / edit -> new finding version
    GET  /findings/{fid}/mappings[?version=n]            decided mappings with their snapshot and the active ones

Gate: permission -> finding case membership (404) -> frameworks module available (424) -> site configuration
(`config_unset`). Evidence facts are rebuilt on every request (argus.frameworks.mapping): the finding's statistical
basis, the job's stored AI governance review and case explanations for the finding's subject, and up to
`max_records` of the finding's event references re-read live within the frozen scope (callers with evidence.read
only) and parsed in memory when they carry process data. Facts and suggestions are not stored: only decisions
are, as FrameworkMapping entries on a new finding version with the catalog version and sha256. No path here
labels, alerts or publishes.

Site configuration (P-007, no defaults): `<config_dir>/frameworks.json`, the approved envelope
`{"approved", "approved_by", "version", "config": MappingConfig}`; loaded once into
`app.state.mapping_config` (tests set it directly). Catalogs: `Settings.frameworks_dir` (13A), or
`app.state.framework_catalog`.
"""

import asyncio
import sqlite3
from collections import defaultdict
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Request
from pydantic import Field, PositiveInt

from argus.auth import Conn, Principal, load_in_scope, require
from argus.commands import launch_from_event, parse_launch
from argus.contracts import (
    Contract,
    ErrorEnvelope,
    EventRef,
    Finding,
    FrameworkMapping,
    RunPlan,
    SourceRequest,
)
from argus.db import audit, now_utc, ts
from argus.discovery import Candidate
from argus.discovery import findings as store
from argus.frameworks import FrameworkCatalog, SnapshotRef
from argus.frameworks import mapping as fm
from argus.inference.errors import InferenceCancelled, InferenceError, ModelRouteUnavailable
from argus.inference.scheduler import CallContext, UsageLedger
from argus.inference.service import Limits
from argus.jobs.binding import RUN_FIELDS
from argus.jobs.budgets import job_budget
from argus.jobs.runners import _load_site_config
from argus.settings import Settings

from . import commands_routes, runs
from .aigov_routes import StoredReview
from .commands_routes import TRANSIENT
from .discovery_routes import FindingView, _view
from .errors import ApiError

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})

Reader = Annotated[Principal, Depends(require("investigations.read"))]
Writer = Annotated[Principal, Depends(require("investigations.write"))]
MODULE = "frameworks"
MAPPING_FILE = "frameworks.json"
_UNSET = object()


class MappingConfig(Contract):
    max_records: PositiveInt  # finding event references re-read per request
    model: Limits | None = None  # None: model suggestions unavailable (model_unset); rules still run


class MappingSiteConfig(Contract):
    approved: bool
    approved_by: str | None = Field(default=None, min_length=1)
    version: str = Field(min_length=1)
    config: MappingConfig


def load_mapping_config(settings: Settings) -> MappingConfig | None:
    return _load_site_config(settings, MAPPING_FILE, MappingSiteConfig, "frameworks mapping")


def _config(request: Request) -> MappingConfig | None:
    cfg = getattr(request.app.state, "mapping_config", _UNSET)
    if cfg is _UNSET:
        cfg = request.app.state.mapping_config = load_mapping_config(request.app.state.settings)
    return cfg


def _catalog(request: Request) -> FrameworkCatalog:
    cat = getattr(request.app.state, "framework_catalog", None)
    if cat is None:
        cat = request.app.state.framework_catalog = FrameworkCatalog(request.app.state.settings.frameworks_dir)
    return cat


def _available(request: Request, module: str) -> bool:
    state = request.app.state.registry.states.get(module)
    return state is not None and state.status.value == "available"


def _finding(conn: sqlite3.Connection, request: Request, who: Principal, fid: str, version: int | None = None,
             action: str = "read") -> store.StoredFinding:
    load_in_scope(conn, who, "finding", fid, action=action)
    if not _available(request, MODULE):
        raise ApiError(424, "module_unavailable", "the frameworks module is not available", {"module": MODULE})
    found = store.load(conn, fid, version)
    if found is None:
        raise ApiError(404, "not_found", "not found")
    return found


# Evidence facts --------------------------------------------------------------------------------------------

def _stored_facts(conn: sqlite3.Connection, request: Request, f: store.StoredFinding) -> tuple[list, list[str]]:
    # a finding kept from analyst selection (21B) has no statistical basis to contribute facts
    facts, missing = (fm.candidate_facts(f.basis) if isinstance(f.basis, Candidate) else []), []
    now = ts(now_utc())
    row = conn.execute("SELECT record_json FROM aigov_reviews WHERE job_id = ? AND (expires_at IS NULL OR "
                       "expires_at > ?)", (f.job_id, now)).fetchone()
    if row is not None:
        rv = StoredReview.model_validate_json(row[0]).review
        facts += fm.aigov_facts(rv.evidence, f.finding.subject_ref, f.finding.period)
    elif _available(request, "ai_governance"):
        missing.append("aigov_review_not_available")
    kinds = [r[0] for r in conn.execute(
        "SELECT DISTINCT kind FROM aigov_explanations WHERE case_id = ? AND subject_id = ? AND "
        "(expires_at IS NULL OR expires_at > ?) ORDER BY kind", (f.case_id, f.finding.subject_ref, now))]
    return facts + fm.explanation_facts(kinds), missing


def _record_facts(conn: sqlite3.Connection, request: Request, who: Principal, f: store.StoredFinding,
                  cfg: MappingConfig) -> tuple[list, list[str]]:
    """Facts of the finding's records, re-read live within the frozen scope. Nothing read here is kept."""
    if "evidence.read" not in who.permissions:
        return [], ["records_need_evidence_read"]
    refs = f.finding.event_refs
    missing = ["records_bounded"] if len(refs) > cfg.max_records else []
    by_source: dict[str, list[EventRef]] = defaultdict(list)
    for r in refs[:cfg.max_records]:
        by_source[r.source_id].append(r)
    parse_cfg = commands_routes._config(request) if _available(request, "commands") else None
    facts = []
    for source_id, items in by_source.items():
        try:
            g = runs._gate_job(conn, request, who, f.job_id, source_id, None, "mapping.evidence")
        except ApiError as e:
            missing.append(f"records_{e.envelope.code}")
            continue
        if g.expired:
            missing.append(f"records_{g.expired}")
            continue
        adapter, subj = runs._adapter(request, g.cfg, g.plan.subject_ids, g.plan.interval, g.plan.run_id)
        req = SourceRequest(run_id=g.plan.run_id, source_id=source_id, subject_refs=subj, fields=RUN_FIELDS,
                            interval=g.plan.interval)
        conn.commit()  # no write lock while the source is read
        for ref in items:
            try:
                found = asyncio.run(runs._bounded(adapter.evidence_lookup(ref, req)))
            except Exception:  # noqa: BLE001
                missing.append("records_source_unavailable")
                continue
            e = found.event
            if e is None or not commands_routes._inside(source_id, subj, g.plan.interval, e):
                missing.append(f"records_{found.status.value}" if e is None else "records_outside_frozen_scope")
                continue
            parsed = None
            if e.process is not None and (launch := launch_from_event(e)) is not None:
                if parse_cfg is None:
                    missing.append("commands_config_unset")
                else:
                    parsed = parse_launch(launch, parse_cfg.parse)
            facts += fm.event_facts(e, parsed)
    return facts, missing


def _evidence(conn: sqlite3.Connection, request: Request, who: Principal, f: store.StoredFinding,
              cfg: MappingConfig) -> fm.Evidence:
    stored, m1 = _stored_facts(conn, request, f)
    records, m2 = _record_facts(conn, request, who, f, cfg)
    return fm.evidence(stored + records, m1 + m2)


# Suggest ---------------------------------------------------------------------------------------------------

def _model(request: Request, conn: sqlite3.Connection, who: Principal, f: store.StoredFinding, ev: fm.Evidence,
           cfg: MappingConfig, catalog: FrameworkCatalog, request_id: str | None
           ) -> tuple[fm.ModelOutput | None, fm.ModelState]:
    if cfg.model is None:
        return None, fm.ModelState(state="unavailable", reason="model_unset")
    if not _available(request, "inference"):
        return None, fm.ModelState(state="unavailable", reason="module_unavailable")
    active = fm.active_catalogs(catalog)
    if not any(active.values()):
        return None, fm.ModelState(state="skipped", reason="frameworks_not_imported")
    if blocked := fm.guard(ev.facts):
        return None, fm.ModelState(state="skipped", reason=blocked[0])
    plan = RunPlan.model_validate_json(conn.execute("SELECT plan_json FROM jobs WHERE id = ?",
                                                         (f.job_id,)).fetchone()[0])
    ledger = UsageLedger(request.app.state.db, f.job_id, job_budget(conn, f.job_id, plan))
    budget, spent = ledger.budget, ledger.totals()
    if (budget.tokens is not None and spent.tokens >= budget.tokens) or (
            budget.requests is not None and spent.requests >= budget.requests):
        return None, fm.ModelState(state="unavailable", reason="inference_budget_exhausted")
    call = CallContext.interactive(owner=who.user_id, request_id=request_id, job_id=f.job_id, ledger=ledger)
    conn.commit()  # no write lock while the model is called
    try:
        out, prov = asyncio.run(fm.ask_model(commands_routes._inference(request, conn), ev, active, cfg.model,
                                             call=call))
    except TRANSIENT as e:
        return None, fm.ModelState(state="unavailable", reason=e.code if not isinstance(e, InferenceCancelled)
                                   else "cancelled")
    except InferenceError as e:
        unusable = isinstance(e, ModelRouteUnavailable) or e.code == "data_class_not_allowed" or e.fallback_eligible
        return None, fm.ModelState(state="unavailable" if unusable else "failed", reason=e.code)
    return out, fm.ModelState(state="abstained" if out.abstain else "complete", provenance=prov)


@router.post("/findings/{fid}/mappings/suggest")
def suggest_mappings(fid: str, request: Request, conn: Conn, who: Writer,
                     model: Annotated[bool, Query(description="also ask the detection.mapping model")] = False,
                     inference_request_id: Annotated[str | None, Header(max_length=64,
                                                                        pattern=r"^[A-Za-z0-9_.-]+$")] = None
                     ) -> fm.MappingResult:
    """Candidate techniques with matched and contrary facts, or abstention with reasons. Nothing is stored."""
    f = _finding(conn, request, who, fid, action="finding.map")
    catalog = _catalog(request)
    cfg = _config(request)
    if cfg is None:
        return fm.MappingResult(state="unavailable", reasons=("config_unset",), catalogs=fm.active_catalogs(catalog),
                                local_mappings_version=catalog.local_mappings().version, facts=())
    ev = _evidence(conn, request, who, f, cfg)
    out, state = _model(request, conn, who, f, ev, cfg, catalog, inference_request_id) if model else (None, None)
    result = fm.suggest(ev, catalog, model=out, model_state=state)
    audit(conn, who.user_id, "finding.map_suggest", "finding", fid, result.state)
    return result


# Decide ----------------------------------------------------------------------------------------------------

class Decisions(Contract):
    base_version: PositiveInt
    decisions: tuple[fm.Decision, ...] = Field(min_length=1, max_length=20)


@router.post("/findings/{fid}/mappings/decide", status_code=201)
def decide_mappings(fid: str, body: Decisions, request: Request, conn: Conn, who: Writer) -> FindingView:
    """Accept, reject or edit mappings: a new finding version whose mappings carry the active snapshot version and
    sha256, matched and contrary facts (re-checked against the evidence now), source and the analyst decision."""
    current = _finding(conn, request, who, fid, action="finding.map")
    if body.base_version != current.latest_version:
        raise ApiError(409, "version_conflict", "the finding has a newer version",
                       {"latest_version": current.latest_version})
    cfg = _config(request)
    if cfg is None:
        raise ApiError(409, "config_unset", "framework mapping is not configured")
    catalog = _catalog(request)
    if not any(fm.active_catalogs(catalog).values()):
        raise ApiError(409, "frameworks_not_imported", "no framework snapshot is imported")
    ev = _evidence(conn, request, who, current, cfg)
    try:
        mappings = fm.decide(ev, catalog, body.decisions, current.finding.framework_mappings, who.username,
                             datetime.now(UTC))
    except fm.DecisionRejected as e:
        r = e.rejected
        raise ApiError(422, "mapping_rejected", f"{r.framework} {r.external_id}: {r.reason}",
                       {"reason": r.reason, "framework": r.framework, "external_id": r.external_id,
                        "detail": list(r.detail)}) from None
    old = current.finding
    finding = Finding.model_validate({**dict(old), "version": old.version + 1, "framework_mappings": mappings})
    prior = store.body(conn, fid, old.version)
    try:
        store.insert(conn, current.case_id, current.job_id, prior.model_copy(update={"finding": finding}), who.user_id)
    except sqlite3.IntegrityError:
        raise ApiError(409, "version_conflict", "the finding has a newer version") from None
    audit(conn, who.user_id, "finding.map", "finding", fid, f"version_{finding.version}")
    return _view(store.load(conn, fid))


# Read ------------------------------------------------------------------------------------------------------

class MappingRow(Contract):
    mapping: FrameworkMapping
    snapshot_active: bool  # the mapping was made against the snapshot that is active now


class MappingsView(Contract):
    finding_id: str
    version: int
    latest_version: int
    catalogs: dict[str, SnapshotRef | None]  # active snapshot per framework (None: not imported)
    mappings: tuple[MappingRow, ...]


@router.get("/findings/{fid}/mappings")
def finding_mappings(fid: str, request: Request, conn: Conn, who: Reader,
                     version: Annotated[int | None, Query(ge=1)] = None) -> MappingsView:
    f = _finding(conn, request, who, fid, version)
    active = fm.active_catalogs(_catalog(request))
    rows = tuple(MappingRow(mapping=m, snapshot_active=(a := active.get(m.framework)) is not None
                            and (a.version, a.sha256) == (m.catalog_version, m.catalog_sha256))
                 for m in f.finding.framework_mappings)
    return MappingsView(finding_id=fid, version=f.finding.version, latest_version=f.latest_version,
                        catalogs=active, mappings=rows)
