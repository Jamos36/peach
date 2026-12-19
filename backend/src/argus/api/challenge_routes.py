"""Finding challenge, verification and analyst correction (08C).

    POST /findings/{fid}/challenge                   deterministic verification + independent model challenge
    GET  /findings/{fid}/challenges                  log of challenges and decisions, consequential reasons
    POST /findings/{fid}/claims/{idx}/decision       accept | remove | unresolved | correct, with a reason
    POST /findings/{fid}/reject                      disposition rejected, with a reason
    POST /findings/{fid}/deepen                      bounded wider context (inside the run), then re-challenge

Every change writes a new finding version; `base_version` must be the latest (409 version_conflict otherwise, the
same check frameworks mapping and edits use). Deterministic verification needs no model and always runs; the model
challenge is a separate scoped session (task discovery.challenge) that never sees the drafting session's transcript.
When no model can run, the record says so (state unavailable / not_configured with a code) and the deterministic
result still applies. Gate: permission -> case membership (404) -> discovery module available (424). Site
configuration: `discovery_config.challenge` (ChallengeConfig, no defaults). There is no publication path here.
"""

import asyncio
import dataclasses
import sqlite3
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Request
from pydantic import Field, NonNegativeInt, PositiveInt

from argus.auth import Conn, Principal, require
from argus.cases.preservation import live_excerpts
from argus.cases.preservation import ref_key as preservation_key
from argus.cases.scopes import ScopeDenied
from argus.contracts import Contract, Disposition, ErrorEnvelope, Interval, Level, RunPlan
from argus.db import audit
from argus.discovery import challenge as ch
from argus.discovery import findings as store
from argus.discovery.background import TRANSIENT, error_state
from argus.discovery.candidates import ChallengeConfig
from argus.inference.errors import InferenceError, ModelRouteUnavailable
from argus.inference.scheduler import CallContext
from argus.inference.scoped import CHALLENGE_TASK, ChallengeDraft, challenge, load_window_counts, open_scope
from argus.jobs.binding import SourceUnavailable

from . import discovery_routes as dr
from . import runs
from .errors import ApiError

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})

Reader = Annotated[Principal, Depends(require("investigations.read"))]
Writer = Annotated[Principal, Depends(require("investigations.write"))]
RequestId = Annotated[str | None, Header(max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")]
_LEVEL = {Level.low: 1, Level.medium: 2, Level.high: 3}


class ChallengeRequest(Contract):
    base_version: PositiveInt
    reason: str | None = Field(default=None, min_length=1, max_length=2000)


class DeepenRequest(Contract):
    base_version: PositiveInt
    before: NonNegativeInt  # days before the finding period
    after: NonNegativeInt  # days after it
    reason: str = Field(min_length=1, max_length=2000)


class DecisionRequest(Contract):
    base_version: PositiveInt
    decision: Literal["accept", "remove", "unresolved", "correct"]
    reason: str = Field(min_length=1, max_length=2000)
    target: Literal["active", "removed"] = "active"
    text: str | None = Field(default=None, min_length=1, max_length=1000)
    period: Interval | None = None


class RejectRequest(Contract):
    base_version: PositiveInt
    reason: str = Field(min_length=1, max_length=2000)


class ModelAvailability(Contract):
    available: bool
    reason: str | None  # config_unset | module_unavailable | challenge_unset | route_not_configured | route_ambiguous


class DeepenBound(Contract):
    max_days: int
    remaining: int


class ChallengesView(Contract):
    finding_id: str
    latest_version: int
    consequential: tuple[str, ...]  # reasons; empty: not consequential (a challenge can still be requested)
    model: ModelAvailability
    deepen: DeepenBound | None  # None: challenge configuration unset
    records: tuple[ch.ChallengeRecord, ...]


class ChallengeResult(Contract):
    record: ch.ChallengeRecord
    finding: dr.FindingView


# Shared ------------------------------------------------------------------------------------------------------

def _config(request: Request) -> ChallengeConfig | None:
    cfg = getattr(request.app.state, "discovery_config", None)
    return cfg.challenge if cfg is not None else None


def _availability(request: Request, cfg: ChallengeConfig | None) -> ModelAvailability:
    reason = ("config_unset" if cfg is None else "module_unavailable" if not dr._available(request, "inference")
              else "challenge_unset" if cfg.session is None else None)
    return ModelAvailability(available=reason is None, reason=reason)


def _current(conn: sqlite3.Connection, request: Request, who: Principal, fid: str, base_version: int | None,
             action: str) -> store.StoredFinding:
    f = dr._finding(conn, who, fid, None, action=action)
    dr._require_discovery(request)
    if base_version is not None and base_version != f.latest_version:
        raise ApiError(409, "version_conflict", "the finding has a newer version",
                       {"latest_version": f.latest_version})
    return f


def _plan(conn: sqlite3.Connection, f: store.StoredFinding) -> tuple[sqlite3.Row, RunPlan]:
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (f.job_id,)).fetchone()
    return row, RunPlan.model_validate_json(row["plan_json"])


def consequential(conn: sqlite3.Connection, f: store.StoredFinding, cfg: ChallengeConfig | None) -> tuple[str, ...]:
    """Why a finding counts as consequential: an analyst challenged it, or (per site policy) an alert references
    it, or its analyst-set severity / evidence confidence reaches the configured level."""
    out = []
    if ch.count(conn, f.finding.finding_id, "challenge") or ch.count(conn, f.finding.finding_id, "deepen"):
        out.append("analyst_marked")
    if cfg is None:
        return tuple(out)
    p, x = cfg.consequential, f.finding
    if p.alert_referenced and conn.execute("SELECT 1 FROM alerts WHERE finding_id = ? LIMIT 1",
                                           (x.finding_id,)).fetchone():
        out.append("alert_referenced")
    if p.min_severity is not None and x.severity is not None and _LEVEL[x.severity] >= _LEVEL[p.min_severity]:
        out.append("severity")
    if (p.min_evidence_confidence is not None and x.evidence_confidence is not None
            and _LEVEL[x.evidence_confidence] >= _LEVEL[p.min_evidence_confidence]):
        out.append("evidence_confidence")
    return tuple(out)


def _ref_checks(conn: sqlite3.Connection, request: Request, who: Principal, f: store.StoredFinding
                ) -> tuple[ch.RefCheck, ...]:
    """Each cited reference read again through the run's evidence lookup; else a preserved excerpt; else
    unresolved with the code. Content read here is used for its time only and never stored."""
    preserved = live_excerpts(conn, f.case_id)
    out = []
    for ref in ch.refs_of(f.finding.claims):
        try:
            v = runs.evidence_lookup(f.job_id, request, conn, who, source=ref.source_id, locator=ref.raw_locator,
                                     event_id=ref.source_event_id)
            status, reason, event = str(v.status), v.reason, v.event
        except ApiError as e:
            status, reason, event = "unavailable", e.envelope.code, None
        if status == "found" and event is not None:
            out.append(ch.RefCheck(ref=ref, state="live", timestamp=event.timestamp))
        elif (f.job_id, preservation_key(ref)) in preserved:
            out.append(ch.RefCheck(ref=ref, state="preserved", reason=reason or status))
        else:
            out.append(ch.RefCheck(ref=ref, state="unresolved", reason=reason or status))
    return tuple(out)


def _model(conn: sqlite3.Connection, request: Request, who: Principal, f: store.StoredFinding, row: sqlite3.Row,
           plan: RunPlan, cfg: ChallengeConfig | None, interval: Interval | None, request_id: str | None
           ) -> ch.ModelChallenge:
    avail = _availability(request, cfg)
    if not avail.available:
        return ch.ModelChallenge(state="not_configured" if avail.reason != "module_unavailable" else "unavailable",
                                 reason=avail.reason)
    try:
        scope = open_scope(conn, plan, row["case_id"], request.app.state.settings,
                           factory=request.app.state.adapter_factory,
                           directory=getattr(request.app.state, "identity_directory", None), job_id=f.job_id)
    except ScopeDenied as e:
        if e.code != "scope_expired":
            raise runs._deny(conn, who, "finding.challenge", plan.scope_ref, e.code) from None
        return ch.ModelChallenge(state="unavailable", reason=e.code)
    except SourceUnavailable as e:
        return ch.ModelChallenge(state="unavailable", reason=e.code)
    scope = dataclasses.replace(scope, interval=interval)
    ledger = dr._ledger(request, f.job_id, plan)
    budget, spent = ledger.budget, ledger.totals()
    if (budget.tokens is not None and spent.tokens >= budget.tokens) or (
            budget.requests is not None and spent.requests >= budget.requests):
        asyncio.run(scope.release())
        return ch.ModelChallenge(state="unavailable", reason="inference_budget_exhausted")
    call = CallContext.interactive(owner=who.user_id, request_id=request_id, job_id=f.job_id, ledger=ledger)
    inference = dr._inference(request, conn)
    audit(conn, who.user_id, "finding.challenge", "finding", f.finding.finding_id, "model_started")
    conn.commit()  # no write lock is held while the model runs

    async def session() -> ChallengeDraft:
        try:
            return await challenge(inference, scope, f.finding.claims, ch.question(f.finding, interval),
                                   cfg.session, prompt_version=ch.PROMPT_VERSION,
                                   call=call)
        finally:
            await scope.release()

    try:
        return ch.ModelChallenge(state="complete", draft=asyncio.run(session()))
    except TRANSIENT as e:
        return ch.ModelChallenge(state="cancelled" if e.code == "inference_cancelled" else "busy", reason=e.code)
    except InferenceError as e:
        return ch.ModelChallenge(state=error_state(e), reason=e.code)


def _commit_version(conn: sqlite3.Connection, current: store.StoredFinding, finding, removed, who: Principal) -> None:
    if store.latest_version(conn, current.finding.finding_id) != current.latest_version:
        raise ApiError(409, "version_conflict", "the finding has a newer version")
    prior = store.body(conn, current.finding.finding_id, current.finding.version)
    try:
        store.insert(conn, current.case_id, current.job_id,
                     prior.model_copy(update={"finding": finding, "removed_claims": removed}), who.user_id)
    except sqlite3.IntegrityError:
        raise ApiError(409, "version_conflict", "the finding has a newer version") from None


def _result(conn: sqlite3.Connection, record: ch.ChallengeRecord) -> ChallengeResult:
    return ChallengeResult(record=record, finding=dr._view(store.load(conn, record.finding_id)))


def _run(conn: sqlite3.Connection, request: Request, who: Principal, f: store.StoredFinding, *,
         kind: Literal["challenge", "deepen"], interval: Interval | None, reason: str | None,
         request_id: str | None, requested: tuple[int, int] | None = None, clipped: bool = False) -> ChallengeResult:
    cfg = _config(request)
    row, plan = _plan(conn, f)
    marked = tuple(dict.fromkeys(("analyst_requested", *consequential(conn, f, cfg))))
    refs = _ref_checks(conn, request, who, f)
    windows = load_window_counts(conn, f.job_id)
    checks = ch.verify(f.finding, plan.interval, plan.source_ids, {ch.ref_key(r.ref): r for r in refs}, windows)
    model = _model(conn, request, who, f, row, plan, cfg, interval, request_id) if interval is not None else \
        ch.ModelChallenge(state="not_configured", reason="config_unset")
    outcomes = ch.merge(f.finding, checks, model.draft)
    record_id, now = ch.new_record_id(), datetime.now(UTC)
    applied = ch.apply_challenge(f, outcomes, model.draft, record_id, now)
    if applied is not None:
        _commit_version(conn, f, *applied, who)
    record = ch.ChallengeRecord(
        record_id=record_id, finding_id=f.finding.finding_id, kind=kind, base_version=f.latest_version,
        result_version=applied[0].version if applied else None, analyst=who.username, at=now, reason=reason,
        consequential=marked, interval=interval, requested=requested, clipped=clipped,
        context=ch.context(windows, interval) if kind == "deepen" and interval else (), refs=refs,
        outcomes=outcomes, model=model)
    ch.save(conn, record, who.user_id)
    audit(conn, who.user_id, f"finding.{kind}", "finding", f.finding.finding_id,
          f"version_{record.result_version}" if applied else "unchanged")
    return _result(conn, record)


def _need_evidence(who: Principal) -> None:
    if "evidence.read" not in who.permissions:
        raise ApiError(403, "forbidden", "permission required", {"permission": "evidence.read"})


# Routes ------------------------------------------------------------------------------------------------------

@router.post("/findings/{fid}/challenge")
def challenge_finding(fid: str, body: ChallengeRequest, request: Request, conn: Conn, who: Writer,
                      inference_request_id: RequestId = None) -> ChallengeResult:
    """Deterministic verification of every active claim, then (when configured and reachable) an independent model
    challenge over the finding period plus the configured context days, inside the run. Contradicted claims are
    removed, unsupported or unresolved ones labeled unresolved, conflicting evidence attached: a new version."""
    _need_evidence(who)
    f = _current(conn, request, who, fid, body.base_version, "finding.challenge")
    cfg = _config(request)
    _, plan = _plan(conn, f)
    interval = None if cfg is None else ch.challenge_interval(f.finding.period, plan.interval, cfg.context_days,
                                                              cfg.context_days)[0]
    return _run(conn, request, who, f, kind="challenge", interval=interval, reason=body.reason,
                request_id=inference_request_id)


@router.post("/findings/{fid}/deepen")
def deepen_finding(fid: str, body: DeepenRequest, request: Request, conn: Conn, who: Writer,
                   inference_request_id: RequestId = None) -> ChallengeResult:
    """Deeper context: the finding period extended by `before` / `after` days (each at most deepen_max_days, at
    most deepen_max_requests per finding), cut at the run interval (never past the approved scope). Records the
    committed windows of the extended interval (measured counts or unknown) and re-challenges over it."""
    _need_evidence(who)
    f = _current(conn, request, who, fid, body.base_version, "finding.deepen")
    cfg = _config(request)
    if cfg is None:
        raise ApiError(409, "config_unset", "challenge configuration is not set")
    if max(body.before, body.after) > cfg.deepen_max_days:
        raise ApiError(422, "deepen_out_of_bound", "the requested extension exceeds the configured bound",
                       {"max_days": cfg.deepen_max_days})
    _, plan = _plan(conn, f)
    interval, clipped = ch.challenge_interval(f.finding.period, plan.interval, body.before, body.after)
    if not ch.reserve_deepen(conn, fid, cfg.deepen_max_requests):
        raise ApiError(409, "deepen_limit_reached", "no deeper-context requests remain for this finding",
                       {"max_requests": cfg.deepen_max_requests})
    conn.commit()  # the slot is taken before the model call; a concurrent request sees it (spent on any outcome)
    return _run(conn, request, who, f, kind="deepen", interval=interval, reason=body.reason,
                request_id=inference_request_id, requested=(body.before, body.after), clipped=clipped)


@router.get("/findings/{fid}/challenges")
def finding_challenges(fid: str, request: Request, conn: Conn, who: Reader) -> ChallengesView:
    f = _current(conn, request, who, fid, None, "read")
    cfg = _config(request)
    deepen = None if cfg is None else DeepenBound(
        max_days=cfg.deepen_max_days, remaining=max(cfg.deepen_max_requests - ch.deepen_used(conn, fid), 0))
    model = _availability(request, cfg)
    if model.available:  # say up front when no provider serves the challenge task (nothing is contacted here)
        try:
            dr._inference(request, conn).routes(CHALLENGE_TASK)
        except ModelRouteUnavailable as e:
            model = ModelAvailability(available=False, reason=e.code)
    return ChallengesView(finding_id=fid, latest_version=f.latest_version, consequential=consequential(conn, f, cfg),
                          model=model, deepen=deepen, records=tuple(ch.records(conn, fid)))


@router.post("/findings/{fid}/claims/{idx}/decision", status_code=201)
def claim_decision(fid: str, idx: NonNegativeInt, body: DecisionRequest, request: Request, conn: Conn,
                   who: Writer) -> ChallengeResult:
    """Analyst decision on one claim (target active: index into the latest claims; removed: index into
    removed_claims): accept overrides a challenge label, remove takes it out, unresolved labels it, correct edits
    its text and/or the finding period. The reason is recorded with the decision and on the claim."""
    f = _current(conn, request, who, fid, body.base_version, "finding.edit")
    _, plan = _plan(conn, f)
    d = ch.Decision(claim=idx, target=body.target, decision=body.decision, text=body.text, period=body.period)
    record_id, now = ch.new_record_id(), datetime.now(UTC)
    try:
        finding, removed = ch.apply_decision(f, d, body.reason, record_id, now, plan.interval)
    except ch.DecisionError as e:
        raise ApiError(404 if e.code == "claim_not_found" else 422, e.code, e.message) from None
    _commit_version(conn, f, finding, removed, who)
    record = ch.ChallengeRecord(record_id=record_id, finding_id=fid, kind="decision", base_version=f.latest_version,
                                result_version=finding.version, analyst=who.username, at=now, reason=body.reason,
                                decision=d)
    ch.save(conn, record, who.user_id)
    audit(conn, who.user_id, "finding.claim_decision", "finding", fid, f"{body.decision}_version_{finding.version}")
    return _result(conn, record)


@router.post("/findings/{fid}/reject", status_code=201)
def reject_finding(fid: str, body: RejectRequest, request: Request, conn: Conn, who: Writer) -> ChallengeResult:
    """Disposition rejected with the analyst's reason, as a new version (earlier versions stay readable)."""
    f = _current(conn, request, who, fid, body.base_version, "finding.edit")
    now = datetime.now(UTC)
    finding = f.finding.model_copy(update={"version": f.latest_version + 1, "disposition": Disposition(
        state="rejected", analyst=who.username, decided_at=now, reason=body.reason)})
    _commit_version(conn, f, finding, f.removed_claims, who)
    record = ch.ChallengeRecord(record_id=ch.new_record_id(), finding_id=fid, kind="reject",
                                base_version=f.latest_version, result_version=finding.version, analyst=who.username,
                                at=now, reason=body.reason)
    ch.save(conn, record, who.user_id)
    audit(conn, who.user_id, "finding.reject", "finding", fid, f"version_{finding.version}")
    return _result(conn, record)
