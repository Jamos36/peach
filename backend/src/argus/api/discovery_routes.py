"""AI discovery (08A): ranked candidate review periods, on-demand model review and analyst-selected findings.

    GET  /investigations/{job_id}/candidates                    ranked windows, components, model review state
    POST /investigations/{job_id}/candidates/{cid}/review       bounded model review of one top-K candidate
    POST /investigations/{job_id}/findings                      keep a finding (Idempotency-Key)
    POST /investigations/{job_id}/findings/selection            keep one from analyst-selected evidence (21B)
    GET  /findings/{fid}[?version=n]   /findings/{fid}/versions   POST /findings/{fid}/versions (edit)
    GET  /findings/{fid}/evidence                               each reference re-read live, or why not
    GET  /cases/{case_id}/findings                              latest version of each finding of the case
    GET  /investigations/{job_id}/usage                         measured inference spend per route (07C)
    POST /inference/requests/{request_id}/cancel                cancel the caller's own running review (07C)
    GET  /investigations/{job_id}/coverage-policy               policy, stage accounting, exhaustive|partial (08B)
    GET  /investigations/{job_id}/exploration   POST (draw)     recorded exploration sample and its reviews (08B)
    GET  /investigations/{job_id}/sequences     POST (mine)     rare action sequences of mined days (08B)

Gate: permission -> case membership (404) -> discovery module available (424). Candidates and reviews are
temporary (computed from the job's expiring deviations; reviews expire with its checkpoints). Findings keep event
references and metadata only. There is no publication path here: every view reports publishable=false.
Site configuration: `app.state.discovery_config` (DiscoveryConfig; None reports config_unset).

Inference (07C): reviews run at interactive priority on the process scheduler (`app.state.inference_scheduler`, else
argus.inference.scheduler.shared()), charged to the job's inference budget in `job_usage` like background work. A
client may send `Inference-Request-Id` and cancel that review with POST /inference/requests/{id}/cancel. An
unreachable model is reported as review state unavailable; candidates and statistics never depend on a model.
"""

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import Field, NonNegativeInt, PositiveInt

from argus.auth import Conn, Principal, load_in_scope, require
from argus.cases.preservation import live_excerpts
from argus.cases.preservation import ref_key as preservation_key
from argus.cases.scopes import ScopeDenied
from argus.contracts import (
    Claim,
    Contract,
    Disposition,
    ErrorEnvelope,
    EventRef,
    Finding,
    Interval,
    Level,
    RunPlan,
    UtcDatetime,
    config_hash,
)
from argus.db import audit
from argus.db.idempotency import IdempotencyConflict, replay, serialize
from argus.discovery import Candidate, DiscoveryConfig, publication_block
from argus.discovery import findings as store
from argus.discovery.background import TRANSIENT, error_state, load_candidates, record_in
from argus.discovery.coverage import CoverageReport, coverage_report, load_record, save_record
from argus.discovery.exploration import ExplorationSample, ExplorationWindow
from argus.discovery.review import Review, load_reviews, review, review_key, save_review
from argus.discovery.semantic import availability as semantic_availability
from argus.discovery.sequences import SequenceRun, eligible_days, mine_job, select_days
from argus.inference.errors import InferenceError
from argus.inference.scheduler import (
    CallContext,
    Counters,
    RouteSpend,
    UsageLedger,
    read_spend,
    shared,
)
from argus.inference.scoped import FindingDraft, open_scope
from argus.inference.service import Inference
from argus.jobs.binding import SourceUnavailable
from argus.jobs.budgets import job_budget

from . import runs
from .errors import ApiError

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})

Reader = Annotated[Principal, Depends(require("investigations.read"))]
Writer = Annotated[Principal, Depends(require("investigations.write"))]
Evidence = Annotated[Principal, Depends(require("evidence.read"))]

STATISTICAL_ONLY = ("Statistical basis only: this period was not reviewed by a model. The deviations show that "
                    "values differ from this account's comparable history, not why.")
MAX_EVIDENCE_PAGE = 20


# Shapes ----------------------------------------------------------------------------------------------------

class ReviewAvailability(Contract):
    available: bool
    reason: str | None  # module_unavailable | review_unset
    top_k: int


class ReviewView(Contract):
    # cancelled / busy: this request ended without a review outcome (nothing stored; may be requested again)
    state: Literal["not_requested", "outside_review_bound", "unavailable", "failed", "complete", "cancelled",
                   "busy"]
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


class NewSelectionFinding(Contract):
    """21B: keep a finding from analyst-selected evidence of the run without a ranked window (a day or period the
    analyst chose). Inside the frozen plan: one of its subjects, its interval and its sources."""
    subject_ref: str = Field(min_length=1, max_length=128)
    period: Interval
    evidence: tuple[EventRef, ...] = Field(min_length=1, max_length=50)
    reason: str = Field(min_length=1, max_length=2000)
    disposition: Literal["pending", "confirmed", "rejected", "needs_context", "benign_explained"] = "pending"
    uncertainty: str | None = Field(default=None, min_length=1, max_length=2000)
    severity: Level | None = None
    evidence_confidence: Level | None = None
    novelty: Level | None = None


SELECTION_ONLY = ("Kept from analyst-selected evidence: no ranked window, statistical comparison or model review is "
                  "attached to this period.")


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
    status: str  # found | preserved | expired | unauthorized | not_found | unavailable
    reason: str | None = None  # preserved: why the live lookup did not answer (e.g. expired)
    evidence_id: str | None = None  # preserved: the excerpt (GET /evidence/{evidence_id})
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
    state, items = load_candidates(conn, job_id, cfg)
    return _Loaded(row, state, cfg, items)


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


def _scheduler(request: Request):
    return getattr(request.app.state, "inference_scheduler", None) or shared()


def _inference(request: Request, conn: sqlite3.Connection) -> Inference:
    factory = getattr(request.app.state, "inference_factory", None)  # tests replace the model route
    if factory is not None:
        return factory(conn, request.app.state.settings)
    return Inference.from_db(conn, request.app.state.settings,
                             transport=getattr(request.app.state, "inference_transport", None),
                             scheduler=_scheduler(request))


def _ledger(request: Request, job_id: str, plan: RunPlan) -> UsageLedger:
    """The job's inference ledger under its latest budget revision (05C)."""
    db = request.app.state.db
    with db.transaction() as conn:
        return UsageLedger(db, job_id, job_budget(conn, job_id, plan))


@router.post("/investigations/{job_id}/candidates/{cid}/review")
def review_candidate(job_id: str, cid: str, request: Request, conn: Conn, who: Writer,
                     inference_request_id: Annotated[str | None, Header(max_length=64,
                                                                        pattern=r"^[A-Za-z0-9_.-]+$")] = None
                     ) -> ReviewView:
    """Model review of one candidate ranked within review_top_k: context, missing evidence and legitimate
    explanations, every observed claim citing events re-verified at the source. A stored complete review for the
    same prompt version and inputs is returned as is (no model call). When no model can run, the answer is state
    unavailable with a code and no text. Runs at interactive priority and is charged to the job's inference
    budget; a spent budget is refused with 409 inference_budget_exhausted before any model call."""
    if "evidence.read" not in who.permissions:
        raise ApiError(403, "forbidden", "permission required", {"permission": "evidence.read"})
    loaded = _load(conn, request, who, job_id, "discovery.review")
    c = _candidate(loaded, cid)
    avail = _availability(request, loaded.cfg)
    if c.rank > avail.top_k:
        raise ApiError(409, "review_out_of_bound", "only candidates ranked within the review bound can be reviewed",
                       {"rank": c.rank, "top_k": avail.top_k})
    stored = load_reviews(conn, job_id).get(cid)
    if stored is not None and stored.state == "complete" and stored.fingerprint is None:
        return _review_view(c, avail, stored)  # stored before 07C: kept as is
    if not avail.available:
        if stored is not None and stored.state == "complete":
            return _review_view(c, avail, stored)
        return ReviewView(state="unavailable", reason=avail.reason)
    key: tuple[str, str] | None = None

    def done(state: str, reason: str | None = None, draft: FindingDraft | None = None) -> ReviewView:
        pv, fp = key or (None, None)
        r = Review(candidate_id=cid, period=c.period, state=state, reason=reason, draft=draft,
                   reviewed_at=datetime.now(UTC), prompt_version=pv, fingerprint=fp)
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
    key = review_key(scope, c, loaded.cfg)
    if stored is not None and stored.reusable(*key):
        asyncio.run(scope.release())
        return _review_view(c, avail, stored)
    ledger = _ledger(request, job_id, loaded.plan)
    budget, spent = ledger.budget, ledger.totals()
    if (budget.tokens is not None and spent.tokens >= budget.tokens) or (
            budget.requests is not None and spent.requests >= budget.requests):
        asyncio.run(scope.release())
        raise ApiError(409, "inference_budget_exhausted", "the job's inference budget is spent")
    call = CallContext.interactive(owner=who.user_id, request_id=inference_request_id, job_id=job_id, ledger=ledger)
    inference = _inference(request, conn)
    audit(conn, who.user_id, "discovery.review", "job", job_id, "started")
    conn.commit()  # no write lock is held while the model runs

    async def session():
        try:
            return await review(inference, scope, c, loaded.cfg, call=call)
        finally:
            await scope.release()

    try:
        draft = asyncio.run(session())
    except TRANSIENT as e:  # cancelled, busy: no review outcome, nothing stored
        audit(conn, who.user_id, "discovery.review", "job", job_id, e.code)
        return ReviewView(state="cancelled" if e.code == "inference_cancelled" else "busy", reason=e.code)
    except InferenceError as e:
        return done(error_state(e), e.code)
    return done("complete", draft=draft)


class CancelView(Contract):
    request_id: str
    cancelled: int  # calls of this request that were queued or running


@router.post("/inference/requests/{request_id}/cancel")
def cancel_inference_request(request_id: str, request: Request, who: Reader) -> CancelView:
    """Cancel the caller's own interactive model request (sent with the Inference-Request-Id header). Calls of
    other users are never touched; an unknown or finished id cancels nothing."""
    return CancelView(request_id=request_id, cancelled=_scheduler(request).cancel_request(who.user_id, request_id))


# Usage -----------------------------------------------------------------------------------------------------

class InferenceBudgetView(Contract):
    tokens: int | None  # None: no token budget in the plan
    requests: int | None  # None: no model-request budget
    tokens_remaining: int | None
    requests_remaining: int | None


class UsageView(Contract):
    job_id: str
    totals: Counters  # measured; unmeasured_requests answered without token counts
    routes: tuple[RouteSpend, ...]
    budget: InferenceBudgetView


@router.get("/investigations/{job_id}/usage")
def inference_usage(job_id: str, conn: Conn, who: Reader) -> UsageView:
    """Measured inference spend of the job (background and interactive, every attempt, durable across resumes)
    per route: requests, input/output tokens, tool calls, model time and unmeasured responses."""
    row = load_in_scope(conn, who, "job", job_id)
    totals, routes = read_spend(conn, job_id)
    b = job_budget(conn, job_id, RunPlan.model_validate_json(row["plan_json"]))
    return UsageView(job_id=job_id, totals=totals, routes=routes, budget=InferenceBudgetView(
        tokens=b.tokens, requests=b.requests,
        tokens_remaining=None if b.tokens is None else max(b.tokens - totals.tokens, 0),
        requests_remaining=None if b.requests is None else max(b.requests - totals.requests, 0)))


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
    serialize(conn)  # replay check and insert as one unit (concurrent identical requests replay)
    loaded = _load(conn, request, who, job_id, "finding.create")
    fid = store.finding_id(who.user_id, idempotency_key)
    request_hash = config_hash({"job_id": job_id, **body.model_dump(mode="json")})
    existing = store.body(conn, fid, 1)
    try:
        replayed = replay(existing.request_hash if existing else None, request_hash)
    except IdempotencyConflict:
        raise ApiError(409, "idempotency_conflict", "Idempotency-Key was used for a different request") from None
    if replayed:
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


@router.post("/investigations/{job_id}/findings/selection", status_code=201)
def keep_selection_finding(job_id: str, body: NewSelectionFinding, request: Request, response: Response, conn: Conn,
                           who: Writer, idempotency_key: Annotated[str | None, Header(max_length=200)] = None
                           ) -> FindingView:
    """Keep a finding from analyst-selected events of a day or period without a ranked window (21B). Its basis is
    `analyst_selection`: no statistic is attached and it can never publish (`publication_block`)."""
    if not idempotency_key:
        raise ApiError(400, "idempotency_key_required", "Idempotency-Key header is required")
    serialize(conn)  # replay check and insert as one unit (concurrent identical requests replay)
    row = load_in_scope(conn, who, "job", job_id, action="finding.create")
    _require_discovery(request)
    plan = RunPlan.model_validate_json(row["plan_json"])
    fid = store.finding_id(who.user_id, idempotency_key)
    request_hash = config_hash({"job_id": job_id, "selection": body.model_dump(mode="json")})
    existing = store.body(conn, fid, 1)
    try:
        replayed = replay(existing.request_hash if existing else None, request_hash)
    except IdempotencyConflict:
        raise ApiError(409, "idempotency_conflict", "Idempotency-Key was used for a different request") from None
    if replayed:
        response.status_code = 200
        return _view(store.load(conn, fid, 1))
    if body.subject_ref not in plan.subject_ids:
        raise ApiError(422, "subject_out_of_scope", "the subject is not a subject of this run")
    if not (plan.interval.start <= body.period.start < body.period.end <= plan.interval.end):
        raise ApiError(422, "period_out_of_scope", "the period must lie inside the run interval")
    if any(r.source_id not in plan.source_ids or not (r.source_event_id or r.raw_locator) for r in body.evidence):
        raise ApiError(422, "evidence_out_of_scope", "evidence must reference a record of a source of this run")
    refs = tuple(dict.fromkeys(body.evidence))
    finding = Finding(
        finding_id=fid, version=1, run_id=plan.run_id, subject_ref=body.subject_ref, period=body.period,
        claims=(Claim(text=body.reason, kind="analyst_note", event_refs=refs),), event_refs=refs, comparison=None,
        uncertainty=body.uncertainty or SELECTION_ONLY, contrary_evidence=(), missing_evidence=(),
        disposition=Disposition(state=body.disposition, analyst=who.username, decided_at=datetime.now(UTC),
                                reason=body.reason),
        model_provenance=None, severity=body.severity, evidence_confidence=body.evidence_confidence,
        novelty=body.novelty)
    basis = store.AnalystSelection(job_id=job_id, subject_ref=body.subject_ref, period=body.period,
                                   source_ids=tuple(dict.fromkeys(r.source_id for r in refs)))
    store.insert(conn, row["case_id"], job_id, store.FindingBody(
        finding=finding, candidate_id=store.ANALYST_SELECTION, basis=basis, review_state="not_requested",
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
    reported per reference, with the reference kept. A reference the live lookup cannot answer but that has an
    unexpired preserved excerpt is `preserved` (as in the case references view and the report), the lookup's
    status as the reason."""
    f = _finding(conn, who, fid, version)
    refs = f.finding.event_refs
    excerpts = live_excerpts(conn, f.case_id)
    items = []
    for ref in refs[offset:offset + limit]:
        cited = tuple(i for i, c in enumerate(f.finding.claims) if ref in c.event_refs)
        try:
            v = runs.evidence_lookup(f.job_id, request, conn, who, source=ref.source_id, locator=ref.raw_locator,
                                     event_id=ref.source_event_id)
            item = RefEvidence(ref=ref, claims=cited, status=str(v.status), reason=v.reason, link=v.link,
                               event=v.event)
        except ApiError as e:
            if e.status_code not in (403, 424, 502):
                raise
            item = RefEvidence(ref=ref, claims=cited, status="unauthorized" if e.status_code == 403
                               else "unavailable", reason=e.envelope.code)
        if item.status != "found" and (eid := excerpts.get((f.job_id, preservation_key(ref)))):
            item = RefEvidence(ref=ref, claims=cited, status="preserved", reason=item.reason or item.status,
                               evidence_id=eid, link=item.link)
        items.append(item)
    return EvidenceTrail(finding_id=fid, version=f.finding.version, job_id=f.job_id, total=len(refs), offset=offset,
                         items=tuple(items))


# Coverage policy, exploration and sequences (08B) ----------------------------------------------------------

@router.get("/investigations/{job_id}/coverage-policy")
def coverage_policy(job_id: str, request: Request, conn: Conn, who: Reader) -> CoverageReport:
    """The job's coverage policy (survey, deep, exhaustive or custom) and, per stage, units eligible (None when
    unknown), processed, sampled (method and seed) and skipped by reason. `label` is exhaustive only when every
    declared machine stage processed all accessible units of a complete job under the exhaustive policy; otherwise
    partial with `reasons`. Model review is counted apart from machine processing (`model_review` vs `machine`)."""
    row = load_in_scope(conn, who, "job", job_id)
    _require_discovery(request)
    cfg = getattr(request.app.state, "discovery_config", None)
    return coverage_report(conn, job_id, RunPlan.model_validate_json(row["plan_json"]), row["state"], cfg,
                           semantic_availability(conn).reason)


class ExplorationItem(Contract):
    window: ExplorationWindow
    review: ReviewView


class ExplorationView(Contract):
    job_id: str
    state: Literal["available", "not_drawn", "exploration_unset", "config_unset"]
    sample: ExplorationSample | None = None  # method, seed, strata and denominators
    windows: tuple[ExplorationItem, ...] = ()


def _exploration_view(request: Request, conn: sqlite3.Connection, job_id: str) -> ExplorationView:
    cfg = getattr(request.app.state, "discovery_config", None)
    if cfg is None:
        return ExplorationView(job_id=job_id, state="config_unset")
    if cfg.coverage is None or cfg.coverage.exploration is None:
        return ExplorationView(job_id=job_id, state="exploration_unset")
    sample = load_record(conn, job_id, "exploration", ExplorationSample)
    if sample is None:
        return ExplorationView(job_id=job_id, state="not_drawn")
    reviews = load_reviews(conn, job_id)
    bound = sample.config.review_max if cfg.review is not None else 0

    def view(i: int, w: ExplorationWindow) -> ReviewView:
        if (r := reviews.get(w.window_id)) is not None:
            return ReviewView(state=r.state, reason=r.reason, draft=r.draft, reviewed_at=r.reviewed_at)
        if cfg.review is None:
            return ReviewView(state="unavailable", reason="review_unset")
        return ReviewView(state="not_requested" if i < bound else "outside_review_bound")

    return ExplorationView(job_id=job_id, state="available", sample=sample, windows=tuple(
        ExplorationItem(window=w, review=view(i, w)) for i, w in enumerate(sample.windows)))


@router.get("/investigations/{job_id}/exploration")
def exploration(job_id: str, request: Request, conn: Conn, who: Reader) -> ExplorationView:
    """The recorded exploration sample: ordinary-looking examined periods outside every candidate window, drawn
    under the recorded policy (method, seed, strata, denominators), each with its model review state. Results are
    labeled exploration, never candidate, and expire with the run."""
    load_in_scope(conn, who, "job", job_id)
    _require_discovery(request)
    return _exploration_view(request, conn, job_id)


@router.post("/investigations/{job_id}/exploration")
def draw_exploration(job_id: str, request: Request, conn: Conn, who: Writer) -> ExplorationView:
    """Draw (or redraw, deterministically) and record the exploration sample from the job's current data. No model
    call: sampled windows are reviewed by the background pass within the review bound."""
    row = load_in_scope(conn, who, "job", job_id, action="discovery.exploration")
    _require_discovery(request)
    cfg = getattr(request.app.state, "discovery_config", None)
    if cfg is not None:
        record_in(conn, job_id, RunPlan.model_validate_json(row["plan_json"]), cfg)
        audit(conn, who.user_id, "discovery.exploration", "job", job_id, "drawn")
    return _exploration_view(request, conn, job_id)


class SequencesView(Contract):
    job_id: str
    state: Literal["available", "not_run", "sequences_unset", "config_unset"]
    run: SequenceRun | None = None


@router.get("/investigations/{job_id}/sequences")
def sequences(job_id: str, request: Request, conn: Conn, who: Reader) -> SequencesView:
    """Stored sequence mining of the job: per subject, rare ordered action n-grams relative to its own mined days
    (support counts, days and a few event references), with the day selection and per-day read states."""
    load_in_scope(conn, who, "job", job_id)
    _require_discovery(request)
    cfg = getattr(request.app.state, "discovery_config", None)
    if cfg is None:
        return SequencesView(job_id=job_id, state="config_unset")
    run = load_record(conn, job_id, "sequences", SequenceRun)
    if run is not None:
        return SequencesView(job_id=job_id, state="available", run=run)
    unset = cfg.coverage is None or cfg.coverage.sequences is None
    return SequencesView(job_id=job_id, state="sequences_unset" if unset else "not_run")


@router.post("/investigations/{job_id}/sequences")
def mine_sequences(job_id: str, request: Request, conn: Conn, who: Writer) -> SequencesView:
    """Mine the job's covered days (bounded: max_days, max_events_per_day; candidate and exploration days first when
    the eligible days do not fit) by reading events live within the frozen scope. Only action tokens, counts, days
    and event references are stored, expiring with the run."""
    if "evidence.read" not in who.permissions:
        raise ApiError(403, "forbidden", "permission required", {"permission": "evidence.read"})
    row = load_in_scope(conn, who, "job", job_id, action="discovery.sequences")
    _require_discovery(request)
    cfg = getattr(request.app.state, "discovery_config", None)
    if cfg is None or cfg.coverage is None or cfg.coverage.sequences is None:
        raise ApiError(409, "sequences_unset", "sequence mining is not configured")
    seq = cfg.coverage.sequences
    plan = RunPlan.model_validate_json(row["plan_json"])
    _, candidates = load_candidates(conn, job_id, cfg)
    sample = load_record(conn, job_id, "exploration", ExplorationSample)
    first = [c.period.start.date() + timedelta(days=i) for c in candidates
             for i in range((c.period.end - c.period.start).days)]
    first += [w.period.start.date() for w in (sample.windows if sample else ())]
    selection = select_days(eligible_days(conn, job_id), first, plan.run_id, seq)
    directory = getattr(request.app.state, "identity_directory", None)
    try:
        scope = open_scope(conn, plan, row["case_id"], request.app.state.settings,
                           factory=request.app.state.adapter_factory, directory=directory, job_id=job_id)
    except ScopeDenied as e:
        raise runs._deny(conn, who, "discovery.sequences", plan.scope_ref, e.code) from None
    except SourceUnavailable as e:
        raise ApiError(424, e.code, "a source of this run is unavailable") from None
    conn.commit()  # no write lock is held while sources are read

    async def session() -> SequenceRun:
        try:
            return await mine_job(conn, plan, scope, job_id, selection, seq, directory)
        finally:
            await scope.release()

    run = asyncio.run(session())
    save_record(conn, job_id, "sequences", run)
    audit(conn, who.user_id, "discovery.sequences", "job", job_id, "mined")
    return SequencesView(job_id=job_id, state="available", run=run)
