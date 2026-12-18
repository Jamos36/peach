"""AI governance review (12B): the 12A evidence states of a run, the approved model catalog and analyst explanations.

    POST /investigations/{job_id}/ai-governance               run argus.aigov.review over the run's frozen scope
    GET  /investigations/{job_id}/ai-governance               the stored review, reference status and explanations
    POST /investigations/{job_id}/ai-governance/explanations  record an explanation on a subject x model summary
    GET  /ai-governance/catalog                               the configured approved catalog (inventory)

Gate: permission -> case membership (404) -> ai_governance module available (424) -> approved scope re-checked when
binding the run's sources (403 / expired). Events are read live (07B EvidenceScope, like 09A context expansion) and
never stored. The review (states, catalog ids, artifact identifiers the records named, event references, counts) is
stored job-scoped and expires with the checkpoints. Explanations are case-scoped analyst annotations shown beside
the evidence; they never change an evidence state.

Site configuration (P-007, no defaults): `<config_dir>/aigov.json`, the approved envelope used by analytics,

    {"approved": true, "approved_by": "<approval reference>", "version": "<label>", "config": {AigovConfig}}

with the catalog (and optionally grant and delegation) reference exports, each a file inside the import directory
read through its approved AigovMapping, and the approved ObservationMapping. Missing, unapproved or invalid: the
endpoints report config_unset. Read per request, so an operator change applies to the next review.

Coverage: a declared source read completely for the whole run interval counts as examined for each run subject the
source can name over that interval (direct sources: every subject; directory sources: subjects without identity
shortages). Anything else stays unknown, so "not observed" is only claimed where the run looked everywhere.
"""

import asyncio
import dataclasses
import hashlib
import logging
import sqlite3
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Literal

import polars as pl
from fastapi import APIRouter, Depends, Request
from pydantic import Field, PositiveFloat, PositiveInt

from argus.adapters.common import DefinitionUnavailable, MappingNotApproved
from argus.adapters.file_export.config import FileFormat, ImportBounds
from argus.adapters.file_export.factory import export_path
from argus.adapters.file_export.reader import RowReader
from argus.adapters.file_export.staging import FileRejected
from argus.aigov import (
    AgentActivity,
    AigovMapping,
    AIReview,
    AISummary,
    CatalogEntry,
    ModelCatalog,
    ModelRef,
    ObservationMapping,
    agent_activity,
    catalog_digest,
    load_catalog,
    load_delegations,
    load_grants,
    review,
)
from argus.auth import Conn, CurrentPrincipal, Principal, load_in_scope, require
from argus.cases.scopes import ScopeDenied
from argus.contracts import (
    Contract,
    CoverageRecord,
    CoverageState,
    ErrorEnvelope,
    NormalizedEvent,
    RunPlan,
    UtcDatetime,
)
from argus.correlation.model import SourceRead
from argus.correlation.retrieve import retrieve
from argus.db import audit, now_utc, retention_expiry, ts
from argus.identity import Directory, scope_aliases
from argus.identity.directory import Resolved
from argus.inference.scoped import open_scope
from argus.jobs.binding import SourceUnavailable, load_source
from argus.jobs.runners import _load_site_config
from argus.pipeline import to_frame
from argus.settings import Settings

from . import runs
from .errors import ApiError

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})

Reader = Annotated[Principal, Depends(require("investigations.read"))]
Writer = Annotated[Principal, Depends(require("investigations.write"))]
AIGOV_FILE = "aigov.json"
MODULE = "ai_governance"


# ---- site configuration -----------------------------------------------------------------------------------------

class ReferenceExport(Contract):
    """An operator export of reference rows: absolute path inside the import directory, read with these bounds."""

    path: str = Field(min_length=1)
    format: FileFormat
    bounds: ImportBounds
    mapping: AigovMapping


class AigovConfig(Contract):
    catalog: ReferenceExport
    catalog_version: str = Field(min_length=1)  # snapshot reference recorded with every review
    grants: ReferenceExport | None = None  # None: authorized stays unknown (grants_not_loaded)
    delegations: ReferenceExport | None = None  # None: no identity is shown as a delegated agent
    observation: ObservationMapping
    max_events: PositiveInt  # rows read per review across the run's declared sources
    source_timeout_seconds: PositiveFloat
    max_refs: PositiveInt  # event references kept per evidence item


class AigovSiteConfig(Contract):
    approved: bool
    approved_by: str | None = Field(default=None, min_length=1)
    version: str = Field(min_length=1)
    config: AigovConfig


def load_aigov_config(settings: Settings) -> AigovConfig | None:
    """The approved site AI governance configuration, or None (missing, not approved or invalid)."""
    cfg = _load_site_config(settings, AIGOV_FILE, AigovSiteConfig, "aigov")
    if cfg is not None and not (cfg.observation.approved and cfg.observation.approved_by):
        log.warning("aigov observation mapping not approved")
        return None
    return cfg


# ---- reference exports ------------------------------------------------------------------------------------------

class ReferenceStatus(Contract):
    record: Literal["catalog", "grant", "delegation"]
    state: Literal["loaded", "not_configured", "unavailable", "truncated"]
    reason: str | None = None
    mapping_version: str | None = None
    loaded: int | None = None
    rejected: dict[str, int] = Field(default_factory=dict)  # reason -> rows (counts only)


def _read(export: ReferenceExport | None, record: str, settings: Settings, loader: Callable
          ) -> tuple[object | None, ReferenceStatus]:
    if export is None:
        return None, ReferenceStatus(record=record, state="not_configured")
    try:
        path = export_path(Path(export.path), settings)
        reader = RowReader(path, export.format, export.bounds)
        rows, bad = [], {}
        for _, values, reason in reader:
            if values is None:
                bad[reason] = bad.get(reason, 0) + 1
            else:
                rows.append(values)
        result, report = loader(rows, export.mapping)
    except MappingNotApproved:
        return None, ReferenceStatus(record=record, state="unavailable", reason="mapping_not_approved")
    except ValueError:  # a mapping for another record kind
        return None, ReferenceStatus(record=record, state="unavailable", reason="mapping_record_mismatch")
    except (DefinitionUnavailable, FileRejected) as e:
        return None, ReferenceStatus(record=record, state="unavailable", reason=getattr(e, "code", None)
                                     or getattr(e, "reason", None) or type(e).__name__)
    rejected = dict(report.rejected)
    for k, v in bad.items():
        rejected[k] = rejected.get(k, 0) + v
    status = ReferenceStatus(record=record, state="truncated" if reader.truncated else "loaded",
                             mapping_version=report.mapping_version, loaded=report.loaded, rejected=rejected)
    return (None if reader.truncated else result), status


def _catalog(cfg: AigovConfig, settings: Settings) -> tuple[ModelCatalog | None, ReferenceStatus]:
    return _read(cfg.catalog, "catalog", settings,
                 lambda rows, m: load_catalog(rows, m, cfg.catalog_version))  # type: ignore[return-value]


# ---- storage ----------------------------------------------------------------------------------------------------

class StoredReview(Contract):
    review: AIReview
    references: tuple[ReferenceStatus, ...]
    reads: tuple[SourceRead, ...]
    config_version: str
    # 12C, None on reviews stored before it (re-run the review): tool activity of agent-session records and the
    # digest of the catalog snapshot the review loaded (aigov_catalog_snapshots).
    agent_activity: AgentActivity | None = None
    catalog_digest: str | None = None


ExplanationKind = Literal["approved_local_development", "approved_exception", "other"]


class Explanation(Contract):
    explanation_id: str
    job_id: str
    subject_id: str
    model_key: str
    model: ModelRef
    kind: ExplanationKind
    reference: str
    note: str | None
    author: str
    created_at: UtcDatetime


class SummaryRow(Contract):
    model_key: str
    summary: AISummary


class AigovView(Contract):
    job_id: str
    state: Literal["available", "not_run", "expired", "config_unset"]
    reason: str | None = None
    computed_at: UtcDatetime | None = None
    computed_by: str | None = None
    stored: StoredReview | None = None
    summaries: tuple[SummaryRow, ...] = ()
    explanations: tuple[Explanation, ...] = ()  # every live explanation of the case, beside the evidence


def model_key(model: ModelRef) -> str:
    if model.catalog_id:
        return f"cat:{model.catalog_id}"
    return "obs:" + hashlib.sha256(model.model_dump_json().encode()).hexdigest()[:24]


def _explanations(conn: sqlite3.Connection, case_id: str) -> tuple[Explanation, ...]:
    rows = conn.execute(
        "SELECT e.*, u.username FROM aigov_explanations e JOIN users u ON u.id = e.author WHERE e.case_id = ? "
        "AND (e.expires_at IS NULL OR e.expires_at > ?) ORDER BY e.created_at, e.id", (case_id, ts(now_utc())))
    return tuple(Explanation(explanation_id=r["id"], job_id=r["job_id"], subject_id=r["subject_id"],
                             model_key=r["model_key"], model=ModelRef.model_validate_json(r["model_json"]),
                             kind=r["kind"], reference=r["reference"], note=r["note"], author=r["username"],
                             created_at=r["created_at"]) for r in rows)


def _view(conn: sqlite3.Connection, row: sqlite3.Row, job_id: str) -> AigovView:
    explanations = _explanations(conn, row["case_id"])
    if runs._run_data_expired(conn, row):
        return AigovView(job_id=job_id, state="expired", reason="run_data_expired", explanations=explanations)
    kept = conn.execute("SELECT a.record_json, a.computed_at, u.username FROM aigov_reviews a "
                        "JOIN users u ON u.id = a.computed_by WHERE a.job_id = ? "
                        "AND (a.expires_at IS NULL OR a.expires_at > ?)", (job_id, ts(now_utc()))).fetchone()
    if kept is None:
        return AigovView(job_id=job_id, state="not_run", explanations=explanations)
    stored = StoredReview.model_validate_json(kept["record_json"])
    return AigovView(job_id=job_id, state="available", computed_at=kept["computed_at"], computed_by=kept["username"],
                     stored=stored, explanations=explanations,
                     summaries=tuple(SummaryRow(model_key=model_key(s.model), summary=s)
                                     for s in stored.review.summaries))


# ---- gates ------------------------------------------------------------------------------------------------------

def _require_module(request: Request) -> None:
    state = request.app.state.registry.states.get(MODULE)
    if state is None or state.status.value != "available":
        raise ApiError(424, "module_unavailable", "the ai_governance module is not available", {"module": MODULE})


def _catalog_reader(who: CurrentPrincipal) -> Principal:
    if not {"investigations.read", "admin.settings"} & who.permissions:
        raise ApiError(403, "forbidden", "permission required", {"permission": "investigations.read"})
    return who


# ---- review -----------------------------------------------------------------------------------------------------

def _identity(conn: sqlite3.Connection, plan: RunPlan, directory: Directory | None, declared: set[str]
              ) -> tuple[dict[str, str | None], list[CoverageRecord]]:
    """source -> identity namespace (None: direct), plus the identity shortages of directory sources."""
    namespaces: dict[str, str | None] = {}
    for source_id in plan.source_ids:
        if source_id not in declared:
            continue
        opts = load_source(conn, source_id).options
        namespaces[source_id] = None if opts.get("subject_identity") == "direct" else opts.get("identity_namespace")
    by_dir = {s: ns for s, ns in namespaces.items() if ns}
    shortages = (list(scope_aliases(directory, plan.subject_ids, plan.interval, by_dir).shortages)
                 if directory is not None and by_dir else [])
    return namespaces, shortages


def _frame(events: list[NormalizedEvent], plan: RunPlan, namespaces: dict[str, str | None],
           directory: Directory | None) -> pl.DataFrame:
    """Events with resolved_subject, account_type and resolution_status at each event's time. Direct sources name
    the subject id itself (account type not stated); directory sources resolve the alias through the directory."""
    approved = set(plan.subject_ids)
    subjects, accounts, statuses = [], [], []
    for e in events:
        sid = acct = None
        status = "unknown_alias"
        ns = namespaces.get(e.source_id)
        if ns is None:
            if e.subject_ref in approved:
                sid, status = e.subject_ref, "resolved"
        elif directory is None:
            status = "unmapped_source"
        elif e.subject_ref is None:
            status = "missing_alias"
        else:
            res = directory.resolve(e.subject_ref, ns, e.timestamp)
            if isinstance(res, Resolved) and res.subject_id in approved:
                sid, acct, status = res.subject_id, res.account_type, "resolved"
            elif not isinstance(res, Resolved):
                status = res.reason
        subjects.append(sid)
        accounts.append(acct)
        statuses.append(status)
    return to_frame(events).with_columns(
        resolved_subject=pl.Series(subjects, dtype=pl.String()), account_type=pl.Series(accounts, dtype=pl.String()),
        resolution_status=pl.Series(statuses, dtype=pl.String()))


def _coverage(plan: RunPlan, reads: tuple[SourceRead, ...], shortages: list[CoverageRecord]
              ) -> list[CoverageRecord]:
    out = list(shortages)
    for r in reads:
        if r.state == "complete":
            out += [CoverageRecord(source_id=r.source_id, subject_ref=s, interval=plan.interval, stage="aigov",
                                   state=CoverageState.examined) for s in plan.subject_ids]
    return out


def _snapshot(conn: sqlite3.Connection, catalog: ModelCatalog) -> str:
    """Record the loaded catalog content once (12C provenance history); returns its digest."""
    digest, now = catalog_digest(catalog), ts(now_utc())
    entries = sorted(catalog.entries, key=lambda e: e.catalog_id)
    conn.execute("INSERT INTO aigov_catalog_snapshots (digest, version, entries_json, first_loaded_at, last_loaded_at) "
                 "VALUES (?, ?, ?, ?, ?) ON CONFLICT (digest) DO UPDATE SET last_loaded_at = excluded.last_loaded_at",
                 (digest, catalog.version, ModelCatalog(version=catalog.version, entries=tuple(entries))
                  .model_dump_json(), now, now))
    return digest


@router.post("/investigations/{job_id}/ai-governance")
def run_review(job_id: str, request: Request, conn: Conn, who: Writer) -> AigovView:
    row = load_in_scope(conn, who, "job", job_id, action="aigov.review")
    _require_module(request)
    settings = request.app.state.settings
    cfg = load_aigov_config(settings)
    if cfg is None:
        return AigovView(job_id=job_id, state="config_unset", explanations=_explanations(conn, row["case_id"]))
    if runs._run_data_expired(conn, row):
        return _view(conn, row, job_id)
    catalog, cat_status = _catalog(cfg, settings)
    if catalog is None:
        raise ApiError(424, "catalog_unavailable", "the approved model catalog export cannot be read in full",
                       {"state": cat_status.state, "reason": cat_status.reason})
    grants, grant_status = _read(cfg.grants, "grant", settings, load_grants)
    delegations, del_status = _read(cfg.delegations, "delegation", settings, load_delegations)
    if cfg.delegations is not None and delegations is None:
        raise ApiError(424, "delegations_unavailable", "the delegation export cannot be read in full",
                       {"state": del_status.state, "reason": del_status.reason})
    plan = RunPlan.model_validate_json(row["plan_json"])
    provider = getattr(request.app.state, "identity_directory", None)
    directory = provider() if provider else None
    if grants and directory is None and any(g.principal_kind == "group" for g in grants):
        raise ApiError(424, "directory_required", "group grants need the identity directory's memberships")
    declared = {s.source_id for s in cfg.observation.sources}
    try:
        scope = open_scope(conn, plan, row["case_id"], settings, factory=request.app.state.adapter_factory,
                           directory=provider)
    except ScopeDenied as e:
        if e.code == "scope_expired":
            return AigovView(job_id=job_id, state="expired", reason=e.code,
                             explanations=_explanations(conn, row["case_id"]))
        raise runs._deny(conn, who, "aigov.review", plan.scope_ref, e.code) from None
    except SourceUnavailable as e:
        raise ApiError(424, e.code, "a source of this run cannot be used with its current configuration") from None
    namespaces, shortages = _identity(conn, plan, directory, declared)
    audit(conn, who.user_id, "aigov.review", "job", job_id, "granted")
    conn.commit()  # no write lock while sources are read

    async def read():
        try:
            if not (declared & set(scope.sources)):
                return [], ()
            only = dataclasses.replace(scope, sources={k: v for k, v in scope.sources.items() if k in declared})
            return await retrieve(only, plan.interval, cfg.max_events, cfg.source_timeout_seconds)
        finally:
            await scope.release()

    events, reads = asyncio.run(read())
    frame = _frame(events, plan, namespaces, directory)
    result = review(frame, catalog, cfg.observation, plan.interval,
                    _coverage(plan, reads, shortages), grants=grants, directory=directory,
                    delegations=delegations or (), subjects=plan.subject_ids, max_refs=cfg.max_refs)
    activity = agent_activity(frame, cfg.observation, plan.interval, delegations or (), max_refs=cfg.max_refs)
    digest = _snapshot(conn, catalog)
    stored = StoredReview(review=result, references=(cat_status, grant_status, del_status), reads=reads,
                          config_version=cfg.observation.mapping_version, agent_activity=activity,
                          catalog_digest=digest)
    conn.execute("INSERT INTO aigov_reviews (job_id, record_json, computed_by, computed_at, expires_at) "
                 "VALUES (?, ?, ?, ?, ?) ON CONFLICT (job_id) DO UPDATE SET record_json = excluded.record_json, "
                 "computed_by = excluded.computed_by, computed_at = excluded.computed_at, "
                 "expires_at = excluded.expires_at",
                 (job_id, stored.model_dump_json(), who.user_id, ts(now_utc()),
                  retention_expiry(conn, "checkpoints")))
    return _view(conn, row, job_id)


@router.get("/investigations/{job_id}/ai-governance")
def get_review(job_id: str, request: Request, conn: Conn, who: Reader) -> AigovView:
    row = load_in_scope(conn, who, "job", job_id)
    _require_module(request)
    if load_aigov_config(request.app.state.settings) is None:
        return AigovView(job_id=job_id, state="config_unset", explanations=_explanations(conn, row["case_id"]))
    return _view(conn, row, job_id)


# ---- explanations -----------------------------------------------------------------------------------------------

class NewExplanation(Contract):
    subject_id: str = Field(min_length=1, max_length=200)
    model_key: str = Field(min_length=1, max_length=200)
    kind: ExplanationKind
    reference: str = Field(min_length=1, max_length=200)  # approval or ticket id
    note: str | None = Field(default=None, max_length=2000)


@router.post("/investigations/{job_id}/ai-governance/explanations", status_code=201)
def record_explanation(job_id: str, body: NewExplanation, request: Request, conn: Conn,
                       who: Writer) -> Explanation:
    """Annotates a summary of the stored review; the evidence and its states are not touched."""
    row = load_in_scope(conn, who, "job", job_id, action="aigov.explain")
    _require_module(request)
    if not body.reference.strip():
        raise ApiError(422, "reference_required", "give the approval or ticket reference")
    view = _view(conn, row, job_id)
    match = next((s for s in view.summaries
                  if s.model_key == body.model_key and s.summary.subject_id == body.subject_id), None)
    if match is None:
        raise ApiError(404, "summary_not_found", "no such subject x model summary in this run's stored review",
                       {"state": view.state})
    eid = f"aix-{uuid.uuid4().hex}"
    conn.execute("INSERT INTO aigov_explanations (id, case_id, job_id, subject_id, model_key, model_json, kind, "
                 "reference, note, author, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (eid, row["case_id"], job_id, body.subject_id, body.model_key, match.summary.model.model_dump_json(),
                  body.kind, body.reference.strip(), (body.note or "").strip() or None, who.user_id, ts(now_utc()),
                  retention_expiry(conn, "aigov_explanations")))  # own policy type (21B); unset = kept
    audit(conn, who.user_id, "aigov.explain", "job", job_id, "granted")
    return next(e for e in _explanations(conn, row["case_id"]) if e.explanation_id == eid)


# ---- catalog inventory ------------------------------------------------------------------------------------------

class CatalogView(Contract):
    state: Literal["available", "config_unset", "unavailable", "truncated"]
    catalog_version: str | None = None
    reference: ReferenceStatus | None = None
    entries: tuple[CatalogEntry, ...] = ()


@router.get("/ai-governance/catalog")
def catalog_inventory(request: Request, who: Annotated[Principal, Depends(_catalog_reader)]) -> CatalogView:
    """The approved catalog as the operator wrote it (approval status and license are not interpreted)."""
    _require_module(request)
    settings = request.app.state.settings
    cfg = load_aigov_config(settings)
    if cfg is None:
        return CatalogView(state="config_unset")
    catalog, status = _catalog(cfg, settings)
    if catalog is None:
        return CatalogView(state="truncated" if status.state == "truncated" else "unavailable",
                           catalog_version=cfg.catalog_version, reference=status)
    return CatalogView(state="available", catalog_version=catalog.version, reference=status,
                       entries=tuple(sorted(catalog.entries, key=lambda e: (e.model, e.version, e.catalog_id))))
