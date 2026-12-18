"""AI discovery (08A): ranked candidate review periods, on-demand model review and analyst-selected findings.

    GET  /investigations/{job_id}/candidates                    ranked windows, components, model review state
    POST /investigations/{job_id}/candidates/{cid}/review       bounded model review of one top-K candidate
    POST /investigations/{job_id}/findings                      keep a finding (Idempotency-Key)
    GET  /findings/{fid}[?version=n]   /findings/{fid}/versions   POST /findings/{fid}/versions (edit)
    GET  /findings/{fid}/evidence                               each reference re-read live, or why not
    GET  /cases/{case_id}/findings                              latest version of each finding of the case

Gate: permission -> case membership (404) -> discovery module available (424). Candidates and reviews are
temporary (computed from the job's expiring deviations; reviews expire with its checkpoints). Findings keep event
references and metadata only. There is no publication path here: every view reports publishable=false.
Site configuration: `app.state.discovery_config` (DiscoveryConfig; None reports config_unset).
"""

import asyncio
import sqlite3
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import Field, NonNegativeInt, PositiveInt

from argus.analytics import Deviation
from argus.analytics.store import load as load_analytics
from argus.analytics.store import query_changes
from argus.auth import Conn, Principal, load_in_scope, require
from argus.cases.scopes import ScopeDenied
from argus.contracts import (
    Claim,
    Contract,
    Disposition,
    ErrorEnvelope,
    EventRef,
    Finding,
    Level,
    RunPlan,
    UtcDatetime,
    config_hash,
)
from argus.db import audit, list_sources, now_utc, ts
from argus.discovery import Candidate, DiscoveryConfig, publication_block, rank
from argus.discovery import findings as store
from argus.discovery.review import Review, load_reviews, review, save_review
from argus.inference.errors import InferenceError, ModelRouteUnavailable
from argus.inference.scoped import FindingDraft, open_scope
from argus.inference.service import Inference
from argus.jobs.binding import SourceUnavailable

from . import runs
from .errors import ApiError

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})

Reader = Annotated[Principal, Depends(require("investigations.read"))]
Writer = Annotated[Principal, Depends(require("investigations.write"))]
Evidence = Annotated[Principal, Depends(require("evidence.read"))]

STATISTICAL_ONLY = ("Statistical basis only: this period was not reviewed by a model. The deviations show that "
                    "values differ from this account's comparable history, not why.")
MAX_EVIDENCE_PAGE = 20
# shortcut: change points are bounded per series by ChangeConfig.max_change_points; page if jobs grow past this.
MAX_CHANGE_POINTS = 100_000


# Shapes ----------------------------------------------------------------------------------------------------

class ReviewAvailability(Contract):
    available: bool
    reason: str | None  # module_unavailable | review_unset
    top_k: int


class ReviewView(Contract):
    state: Literal["not_requested", "outside_review_bound", "unavailable", "failed", "complete"]
    reason: str | None = None  # machine code
    draft: FindingDraft | None = None
    reviewed_at: UtcDatetime | None = None


class CandidateView(Contract):
    candidate: Candidate
    review: ReviewView
    publishable: bool = False
    publication_block: str


class CandidatesView(Contract):
    job_id: str
    state: Literal["available", "expired", "not_run", "config_unset", "failed"]
    review: ReviewAvailability | None = None
    candidates: tuple[CandidateView, ...] = ()


class NewFinding(Contract):
    candidate_id: str = Field(max_length=64)
    reason: str = Field(min_length=1, max_length=2000)  # analyst reason, kept as the disposition reason
    claims: tuple[NonNegativeInt, ...] = Field(default=(), max_length=30)  # indices of the review's claims
    evidence: tuple[EventRef, ...] = Field(default=(), max_length=50)  # analyst-selected events (explorer)
    disposition: Literal["pending", "confirmed", "rejected", "needs_context", "benign_explained"] = "pending"
    uncertainty: str | None = Field(default=None, min_length=1, max_length=2000)
    severity: Level | None = None
    evidence_confidence: Level | None = None
    novelty: Level | None = None


class FindingEdit(Contract):
    base_version: PositiveInt
    reason: str = Field(min_length=1, max_length=2000)
    disposition: Literal["pending", "confirmed", "rejected", "needs_context", "benign_explained"] | None = None
    drop_claims: tuple[NonNegativeInt, ...] = Field(default=(), max_length=60)
    uncertainty: str | None = Field(default=None, min_length=1, max_length=2000)
    severity: Level | None = None
    evidence_confidence: Level | None = None
    novelty: Level | None = None


class FindingView(store.StoredFinding):
    publishable: bool = False
    publication_block: str


class RefEvidence(Contract):
    ref: EventRef
    claims: tuple[int, ...]  # indices of the claims citing it
    status: str  # found | expired | unauthorized | not_found | unavailable
    reason: str | None = None
    link: runs.SourceLink | None = None
    event: runs.EventRow | None = None  # read live for this response, never stored


class EvidenceTrail(Contract):
    finding_id: str
    version: int
    job_id: str
    total: int
    offset: int
    items: tuple[RefEvidence, ...]


# Candidates ------------------------------------------------------------------------------------------------

def _available(request: Request, module: str) -> bool:
    state = request.app.state.registry.states.get(module)
    return state is not None and state.status.value == "available"


def _require_discovery(request: Request) -> None:
    if not _available(request, "discovery"):
        raise ApiError(424, "module_unavailable", "the discovery module is not available", {"module": "discovery"})


def _deviations(conn: sqlite3.Connection, job_id: str, cfg: DiscoveryConfig) -> list[Deviation]:
    """Stored, unexpired deviations that can qualify (or mark a gap); the rest never reach Python."""
    rows = conn.execute(
        "SELECT record_json FROM analytics_deviations WHERE job_id = ? AND (expires_at IS NULL OR expires_at > ?) "
        "AND (label IN ('excluded_gap', 'flat_baseline', 'limited_support') OR "
        "(label = 'scored' AND abs(robust_z) >= ?))", (job_id, ts(now_utc()), cfg.min_robust_z))
    return [Deviation.model_validate_json(raw) for (raw,) in rows]


def _lineage(conn: sqlite3.Connection) -> dict[str, str]:
    return {c.id: v for c in list_sources(conn) if isinstance(v := c.options.get("derived_from"), str)}


class _Loaded:
    def __init__(self, row: sqlite3.Row, state: str, cfg: DiscoveryConfig | None, items: tuple[Candidate, ...]):
        self.row, self.state, self.cfg, self.items = row, state, cfg, items
        self.plan = RunPlan.model_validate_json(row["plan_json"])


def _load(conn: sqlite3.Connection, request: Request, who: Principal, job_id: str, action: str) -> _Loaded:
    row = load_in_scope(conn, who, "job", job_id, action=action)
    _require_discovery(request)
    cfg = getattr(request.app.state, "discovery_config", None)
    if cfg is None:
        return _Loaded(row, "config_unset", None, ())
    run = load_analytics(conn, job_id)
    if run is None:
        return _Loaded(row, "not_run", cfg, ())
    if run.status != "stored":
        return _Loaded(row, run.status, cfg, ())
    _, changes = query_changes(conn, job_id, limit=MAX_CHANGE_POINTS)
    return _Loaded(row, "available", cfg,
                   rank(job_id, _deviations(conn, job_id, cfg), changes, cfg, derived_from=_lineage(conn)))


def _availability(request: Request, cfg: DiscoveryConfig) -> ReviewAvailability:
    reason = None if _available(request, "inference") else "module_unavailable"
    if reason is None and cfg.review is None:
        reason = "review_unset"
    return ReviewAvailability(available=reason is None, reason=reason, top_k=cfg.review_top_k)


def _review_view(c: Candidate, avail: ReviewAvailability, stored: Review | None) -> ReviewView:
    if stored is not None:
        return ReviewView(state=stored.state, reason=stored.reason, draft=stored.draft, reviewed_at=stored.reviewed_at)
    if not avail.available:
        return ReviewView(state="unavailable", reason=avail.reason)
    if c.rank > avail.top_k:
        return ReviewView(state="outside_review_bound")
    return ReviewView(state="not_requested")


@router.get("/investigations/{job_id}/candidates")
def job_candidates(job_id: str, request: Request, conn: Conn, who: Reader) -> CandidatesView:
    """Ranked candidate windows (see argus.discovery.candidates for the components and their ordering). An empty
    list is a valid result. Statistical reasons are shown whether or not a model can review."""
    loaded = _load(conn, request, who, job_id, "discovery.candidates")
    if loaded.state != "available":
        return CandidatesView(job_id=job_id, state=loaded.state)
    avail = _availability(request, loaded.cfg)
    reviews = load_reviews(conn, job_id)
    return CandidatesView(job_id=job_id, state="available", review=avail, candidates=tuple(
        CandidateView(candidate=c, review=_review_view(c, avail, reviews.get(c.candidate_id)),
                      publication_block=publication_block(c)) for c in loaded.items))


def _candidate(loaded: _Loaded, cid: str) -> Candidate:
    if loaded.state != "available":
        raise ApiError(409, "candidates_unavailable", "candidates are not available for this job",
                       {"state": loaded.state})
    found = next((c for c in loaded.items if c.candidate_id == cid), None)
    if found is None:
        raise ApiError(404, "candidate_not_found", "no such candidate for this job")
    return found


def _inference(request: Request, conn: sqlite3.Connection) -> Inference:
    factory = getattr(request.app.state, "inference_factory", None)  # tests replace the model route
    if factory is not None:
        return factory(conn, request.app.state.settings)
    return Inference.from_db(conn, request.app.state.settings,
                             transport=getattr(request.app.state, "inference_transport", None))


@router.post("/investigations/{job_id}/candidates/{cid}/review")
def review_candidate(job_id: str, cid: str, request: Request, conn: Conn, who: Writer) -> ReviewView:
    """Model review of one candidate ranked within review_top_k: context, missing evidence and legitimate
    explanations, every observed claim citing events re-verified at the source. A stored review is returned as
    is. When no model can run, the answer is state unavailable with a code and no text."""
    if "evidence.read" not in who.permissions:
        raise ApiError(403, "forbidden", "permission required", {"permission": "evidence.read"})
    loaded = _load(conn, request, who, job_id, "discovery.review")
    c = _candidate(loaded, cid)
    avail = _availability(request, loaded.cfg)
    if c.rank > avail.top_k:
        raise ApiError(409, "review_out_of_bound", "only candidates ranked within the review bound can be reviewed",
                       {"rank": c.rank, "top_k": avail.top_k})
    stored = load_reviews(conn, job_id).get(cid)
    if stored is not None and stored.state == "complete":
        return _review_view(c, avail, stored)
    if not avail.available:
        return ReviewView(state="unavailable", reason=avail.reason)

    def done(state: str, reason: str | None = None, draft: FindingDraft | None = None) -> ReviewView:
        r = Review(candidate_id=cid, period=c.period, state=state, reason=reason, draft=draft,
                   reviewed_at=datetime.now(UTC))
        save_review(conn, job_id, r)
        audit(conn, who.user_id, "discovery.review", "job", job_id, state)
        return _review_view(c, avail, r)

    try:
        scope = open_scope(conn, loaded.plan, loaded.row["case_id"], request.app.state.settings,
                           factory=request.app.state.adapter_factory,
                           directory=getattr(request.app.state, "identity_directory", None), job_id=job_id)
    except ScopeDenied as e:
        if e.code != "scope_expired":
            raise runs._deny(conn, who, "discovery.review", loaded.plan.scope_ref, e.code) from None
        return done("unavailable", e.code)
    except SourceUnavailable as e:
        return done("unavailable", e.code)
    inference = _inference(request, conn)
    audit(conn, who.user_id, "discovery.review", "job", job_id, "started")
    conn.commit()  # no write lock is held while the model runs

    async def session():
        try:
            return await review(inference, scope, c, loaded.cfg)
        finally:
            await scope.release()

    try:
        draft = asyncio.run(session())
    except ModelRouteUnavailable as e:
        return done("unavailable", e.code)
    except InferenceError as e:
        return done("failed", e.code)
    return done("complete", draft=draft)


# Findings --------------------------------------------------------------------------------------------------

def _view(f: store.StoredFinding) -> FindingView:
    return FindingView(**dict(f), publication_block=publication_block(f))


def _refs(claims: tuple[Claim, ...]) -> tuple[EventRef, ...]:
    return tuple(dict.fromkeys(r for c in claims for r in c.event_refs))


def _gap_notes(c: Candidate) -> tuple[str, ...]:
    return tuple(f"coverage gap {g.day.isoformat()} source {g.source_id}: {g.reason or 'unknown'}"
                 for g in c.coverage.gap_days)


@router.post("/investigations/{job_id}/findings", status_code=201)
def keep_finding(job_id: str, body: NewFinding, request: Request, response: Response, conn: Conn, who: Writer,
                 idempotency_key: Annotated[str | None, Header(max_length=200)] = None) -> FindingView:
    """Keep an analyst-selected finding for a candidate: chosen review claims and/or analyst-selected events, the
    reason and optional severity, evidence confidence and novelty (separate; there is no person score)."""
    if not idempotency_key:
        raise ApiError(400, "idempotency_key_required", "Idempotency-Key header is required")
    loaded = _load(conn, request, who, job_id, "finding.create")
    fid = store.finding_id(who.user_id, idempotency_key)
    request_hash = config_hash({"job_id": job_id, **body.model_dump(mode="json")})
    if (existing := store.body(conn, fid, 1)) is not None:
        if existing.request_hash != request_hash:
            raise ApiError(409, "idempotency_conflict", "Idempotency-Key was used for a different request")
        response.status_code = 200
        return _view(store.load(conn, fid, 1))
    c = _candidate(loaded, body.candidate_id)
    rv = load_reviews(conn, job_id).get(c.candidate_id)
    draft = rv.draft if rv is not None and rv.state == "complete" else None
    if body.claims and draft is None:
        raise ApiError(409, "review_not_available", "this candidate has no completed model review to select from")
    if draft is not None and any(i >= len(draft.claims) for i in body.claims):
        raise ApiError(422, "claim_not_found", "a selected claim index is not in the review")
    if any(r.source_id not in loaded.plan.source_ids or not (r.source_event_id or r.raw_locator)
           for r in body.evidence):
        raise ApiError(422, "evidence_out_of_scope", "evidence must reference a record of a source of this run")
    claims = tuple(draft.claims[i].claim for i in dict.fromkeys(body.claims)) if draft else ()
    if body.evidence:
        claims += (Claim(text=body.reason, kind="analyst_note", event_refs=tuple(dict.fromkeys(body.evidence))),)
    if not (refs := _refs(claims)):
        raise ApiError(422, "evidence_required", "a finding needs at least one event reference")
    peak = c.magnitude.z_signal or c.magnitude.abs_signal or (c.signals[0] if c.signals else None)
    finding = Finding(
        finding_id=fid, version=1, run_id=loaded.plan.run_id, subject_ref=c.subject_ref, period=c.period,
        claims=claims, event_refs=refs, comparison=peak.comparison if peak else None,
        uncertainty=body.uncertainty or (draft.uncertainty if draft else STATISTICAL_ONLY),
        contrary_evidence=tuple(Claim(text=t, kind="hypothesis") for t in draft.alternative_explanations)
        if draft else (),
        missing_evidence=(draft.missing_evidence if draft else ()) + _gap_notes(c),
        disposition=Disposition(state=body.disposition, analyst=who.username, decided_at=datetime.now(UTC),
                                reason=body.reason),
        model_provenance=draft.model_provenance if draft else None,
        severity=body.severity, evidence_confidence=body.evidence_confidence, novelty=body.novelty)
    store.insert(conn, loaded.row["case_id"], job_id, store.FindingBody(
        finding=finding, candidate_id=c.candidate_id, basis=c, review_state=rv.state if rv else "not_requested",
        request_hash=request_hash), who.user_id)
    audit(conn, who.user_id, "finding.create", "finding", fid, "created")
    return _view(store.load(conn, fid))


def _finding(conn: sqlite3.Connection, who: Principal, fid: str, version: int | None, action: str = "read"
             ) -> store.StoredFinding:
    load_in_scope(conn, who, "finding", fid, action=action)
    found = store.load(conn, fid, version)
    if found is None:
        raise ApiError(404, "not_found", "not found")
    return found


@router.get("/findings/{fid}")
def get_finding(fid: str, conn: Conn, who: Reader, version: Annotated[int | None, Query(ge=1)] = None
                ) -> FindingView:
    return _view(_finding(conn, who, fid, version))


@router.get("/findings/{fid}/versions")
def finding_versions(fid: str, conn: Conn, who: Reader) -> list[FindingView]:
    load_in_scope(conn, who, "finding", fid)
    return [_view(f) for f in store.versions(conn, fid)]


@router.post("/findings/{fid}/versions", status_code=201)
def edit_finding(fid: str, body: FindingEdit, conn: Conn, who: Writer) -> FindingView:
    """New version from the latest one: disposition and reason, dropped claims, uncertainty and the separate
    severity / evidence confidence / novelty levels. base_version must be the latest (else 409)."""
    current = _finding(conn, who, fid, None, action="finding.edit")
    if body.base_version != current.latest_version:
        raise ApiError(409, "version_conflict", "the finding has a newer version",
                       {"latest_version": current.latest_version})
    old = current.finding
    if any(i >= len(old.claims) for i in body.drop_claims):
        raise ApiError(422, "claim_not_found", "a dropped claim index is not in the finding")
    claims = tuple(c for i, c in enumerate(old.claims) if i not in set(body.drop_claims))
    if not (refs := _refs(claims)):
        raise ApiError(422, "evidence_required", "a finding needs at least one event reference")
    update = {k: getattr(body, k) for k in ("severity", "evidence_confidence", "novelty") if k in body.model_fields_set}
    if body.uncertainty:
        update["uncertainty"] = body.uncertainty
    disposition = Disposition(state=body.disposition or old.disposition.state, analyst=who.username,
                              decided_at=datetime.now(UTC), reason=body.reason)
    finding = Finding.model_validate({**dict(old), **update, "version": old.version + 1, "claims": claims,
                                      "event_refs": refs, "disposition": disposition})
    prior = store.body(conn, fid, old.version)
    try:
        store.insert(conn, current.case_id, current.job_id, prior.model_copy(update={"finding": finding}), who.user_id)
    except sqlite3.IntegrityError:
        raise ApiError(409, "version_conflict", "the finding has a newer version") from None
    audit(conn, who.user_id, "finding.edit", "finding", fid, f"version_{finding.version}")
    return _view(store.load(conn, fid))


@router.get("/cases/{case_id}/findings")
def case_findings(case_id: str, conn: Conn, who: Reader, job_id: str | None = None) -> list[FindingView]:
    load_in_scope(conn, who, "case", case_id)
    return [_view(f) for f in store.for_case(conn, case_id, job_id)]


@router.get("/findings/{fid}/evidence")
def finding_evidence(fid: str, request: Request, conn: Conn, who: Evidence,
                     version: Annotated[int | None, Query(ge=1)] = None,
                     offset: Annotated[int, Query(ge=0)] = 0,
                     limit: Annotated[int, Query(ge=1, le=MAX_EVIDENCE_PAGE)] = MAX_EVIDENCE_PAGE) -> EvidenceTrail:
    """Each event reference of the finding looked up again through the run's evidence lookup (same scope gate as
    GET /investigations/{job_id}/evidence). Expired run data or scope, unreachable sources and refused lookups are
    reported per reference, with the reference kept."""
    f = _finding(conn, who, fid, version)
    refs = f.finding.event_refs
    items = []
    for ref in refs[offset:offset + limit]:
        cited = tuple(i for i, c in enumerate(f.finding.claims) if ref in c.event_refs)
        try:
            v = runs.evidence_lookup(f.job_id, request, conn, who, source=ref.source_id, locator=ref.raw_locator,
                                     event_id=ref.source_event_id)
        except ApiError as e:
            if e.status_code not in (403, 424, 502):
                raise
            items.append(RefEvidence(ref=ref, claims=cited, status="unauthorized" if e.status_code == 403
                                     else "unavailable", reason=e.envelope.code))
            continue
        items.append(RefEvidence(ref=ref, claims=cited, status=str(v.status), reason=v.reason, link=v.link,
                                 event=v.event))
    return EvidenceTrail(finding_id=fid, version=f.finding.version, job_id=f.job_id, total=len(refs), offset=offset,
                         items=tuple(items))
