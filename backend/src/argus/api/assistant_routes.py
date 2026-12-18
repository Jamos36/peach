"""Assistant plan proposals (16A). Typed plans from natural language, checked by the same policy and shared plan
service as the investigation wizard (argus.jobs.planning).

    POST /assistant/plan                         {case_id, request} -> proposal | clarification | rejected |
                                                 unavailable | failed (investigations.write)
    POST /assistant/plan/{pid}/launch            {launch_token, plan} + Idempotency-Key -> queued run
    POST /assistant/plan/{pid}/request-scope     {valid_until} -> scope request (pending; a different approver)

The request text is sent to the model once and never stored; a proposal keeps only the typed plan, its hash and a
hashed launch token, and expires after PROPOSAL_TTL. Out-of-scope plans never reach a source: they become scope
requests for exactly the plan's subjects, sources and interval. A launch must present the proposal's token and the
unmodified plan (same hash); it is gated again (membership, scope, sources) and queued by the shared service.
The structured wizard (argus.api.runs, argus.api.selections) works whether or not the assistant is available.
"""

import asyncio
import hmac
import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Request, Response
from pydantic import Field

from argus.assistant.plans import (
    MAX_REQUEST_CHARS,
    Cost,
    PlanProposal,
    ProposedPlan,
    Rejection,
    SourceRefusal,
    build_context,
    check_draft,
    default_changes,
    draft_plan,
    load_proposal,
    plan_hash,
    save_proposal,
    token_digest,
    total_cost,
)
from argus.auth import Conn, Principal, load_in_scope, require
from argus.cases import is_member
from argus.cases.scopes import Scope, ScopeRequest, get_scope, request_scope
from argus.contracts import Contract, ErrorEnvelope, RunPlan, UtcDatetime
from argus.db import audit, now_utc, ts
from argus.db.idempotency import serialize
from argus.inference.errors import InferenceError, ModelRouteUnavailable
from argus.inference.scheduler import CallContext, shared
from argus.inference.scoped import SessionLimits
from argus.inference.service import Inference, Limits
from argus.jobs import Investigation, get_job, planning, server_run_id, to_investigation
from argus.jobs.runners import _load_site_config
from argus.pipeline.planner import KIND as PLANNED
from argus.settings import Settings

from .errors import ApiError

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})

Writer = Annotated[Principal, Depends(require("investigations.write"))]
ASSISTANT_FILE = "assistant.json"


class AssistantConfig(Contract):
    """Site configuration `<config_dir>/assistant.json` (approved envelope). No defaults (P-007)."""

    plan: Limits | None = None  # None: plan proposals are not configured
    ask: SessionLimits | None = None  # None: contextual questions (16B, conversation_routes) are not configured


class AssistantSiteConfig(Contract):
    approved: bool
    approved_by: str | None = Field(default=None, min_length=1)
    version: str = Field(min_length=1)
    config: AssistantConfig


def load_assistant_config(settings: Settings) -> AssistantConfig | None:
    return _load_site_config(settings, ASSISTANT_FILE, AssistantSiteConfig, "assistant")


class PlanRequest(Contract):
    case_id: str = Field(min_length=1, max_length=128)
    request: str = Field(min_length=1, max_length=MAX_REQUEST_CHARS)


class PlanView(Contract):
    state: Literal["proposal", "clarification", "rejected", "unavailable", "failed"]
    reason: str | None = None
    missing: tuple[str, ...] = ()        # clarification: plan fields the request did not give
    rejected: tuple[Rejection, ...] = ()  # ids that do not exist, are not accessible or were not named
    proposal: PlanProposal | None = None


class LaunchRequest(Contract):
    launch_token: str = Field(min_length=1, max_length=200)
    plan: ProposedPlan  # the plan as shown; any change alters its hash and is refused


class ScopeChangeRequest(Contract):
    valid_until: UtcDatetime


def _inference(request: Request, conn: sqlite3.Connection) -> Inference:
    factory = getattr(request.app.state, "inference_factory", None)  # tests replace the model route
    if factory is not None:
        return factory(conn, request.app.state.settings)
    return Inference.from_db(conn, request.app.state.settings,
                             transport=getattr(request.app.state, "inference_transport", None),
                             scheduler=getattr(request.app.state, "inference_scheduler", None) or shared())


def _config(request: Request) -> AssistantConfig | None:
    if not hasattr(request.app.state, "assistant_config"):
        request.app.state.assistant_config = load_assistant_config(request.app.state.settings)
    return request.app.state.assistant_config


def _estimate(conn: sqlite3.Connection, request: Request, who: Principal, plan: ProposedPlan) -> Cost:
    """Read-only estimate of each source through the shared service (gated by the caller)."""
    estimates, refused = [], []
    for source_id in plan.source_ids:
        try:
            cfg = planning.usable_source(conn, request.app.state, source_id)
            estimates.append(planning.estimate_source(conn, request.app.state, who, cfg, plan.subject_ids,
                                                      plan.interval, plan.budgets, action="assistant.estimate"))
        except ApiError as e:
            refused.append(SourceRefusal(source_id=source_id, code=e.envelope.code))
    return total_cost(estimates, refused)


@router.post("/assistant/plan")
def propose_plan(body: PlanRequest, request: Request, conn: Conn, who: Writer) -> PlanView:
    """Draft a typed plan from the analyst's request and check it. In scope: estimate, delta and a launch token.
    Outside the approved scope: a scope-change proposal (no source is contacted, nothing can be launched)."""
    load_in_scope(conn, who, "case", body.case_id, action="assistant.plan")
    state = request.app.state
    cfg = _config(request)
    if not planning.module_available(state, "assistant"):
        return PlanView(state="unavailable", reason="module_unavailable")
    if cfg is None or cfg.plan is None:
        return PlanView(state="unavailable", reason="config_unset" if cfg is None else "plan_unset")
    available = planning.available_modules(state)[1:]
    context = build_context(conn, body.case_id, available)
    audit(conn, who.user_id, "assistant.plan", "case", body.case_id, "started")
    conn.commit()  # no write lock is held while the model is called
    try:
        draft, provenance = asyncio.run(draft_plan(_inference(request, conn), body.request, context, cfg.plan,
                                                   call=CallContext.interactive(owner=who.user_id)))
    except InferenceError as e:
        unusable = isinstance(e, ModelRouteUnavailable) or e.code == "data_class_not_allowed" or e.fallback_eligible
        audit(conn, who.user_id, "assistant.plan", "case", body.case_id, e.code)
        return PlanView(state="unavailable" if unusable else "failed", reason=e.code)
    checked = check_draft(conn, draft, body.case_id, body.request, available)
    if checked.rejected:
        audit(conn, who.user_id, "assistant.plan", "case", body.case_id, "rejected")
        return PlanView(state="rejected", reason=checked.rejected[0].code, rejected=checked.rejected)
    if checked.missing:
        audit(conn, who.user_id, "assistant.plan", "case", body.case_id, "clarification")
        return PlanView(state="clarification", reason="incomplete", missing=checked.missing)
    plan, delta = checked.plan, checked.delta
    cost = None
    if delta.empty:  # gate again through the shared service, exactly as the wizard does, before any source call
        planning.gate(conn, who, case_id=plan.case_id, scope_id=plan.scope_id, subject_ids=plan.subject_ids,
                      source_ids=plan.source_ids, interval=plan.interval, action="assistant.estimate")
        cost = _estimate(conn, request, who, plan)
    proposal = save_proposal(conn, who.user_id, plan, delta, cost, default_changes(plan, available), provenance)
    audit(conn, who.user_id, "assistant.plan", "assistant_proposal", proposal.proposal_id, proposal.outcome)
    return PlanView(state="proposal", proposal=proposal)


def _own(conn: sqlite3.Connection, who: Principal, proposal_id: str, action: str
         ) -> tuple[sqlite3.Row, PlanProposal]:
    """The caller's own proposal in a case they are still a member of; otherwise 404 (ids cannot be probed)."""
    found = load_proposal(conn, proposal_id)
    if found is None or found[0]["user_id"] != who.user_id or not is_member(conn, found[0]["case_id"], who.user_id):
        audit(conn, who.user_id, action, "assistant_proposal", proposal_id, "denied" if found else "missing")
        conn.commit()
        raise ApiError(404, "not_found", "not found")
    return found


def _refuse(conn: sqlite3.Connection, who: Principal, action: str, proposal_id: str, status: int, code: str,
            message: str) -> ApiError:
    audit(conn, who.user_id, action, "assistant_proposal", proposal_id, code)
    conn.commit()
    return ApiError(status, code, message)


@router.post("/assistant/plan/{proposal_id}/launch", status_code=201)
def launch_proposal(proposal_id: str, body: LaunchRequest, request: Request, response: Response, conn: Conn,
                    who: Writer, idempotency_key: Annotated[str | None, Header(max_length=200)] = None
                    ) -> Investigation:
    """Queue the confirmed in-scope plan as one planned run. Requires the proposal's launch token and the plan
    exactly as proposed; gated again like any launch. Repeating the Idempotency-Key returns the same run."""
    action = "assistant.launch"
    if not idempotency_key:
        raise ApiError(400, "idempotency_key_required", "Idempotency-Key header is required")
    serialize(conn)  # replay check and insert as one unit (concurrent identical requests replay)
    row, proposal = _own(conn, who, proposal_id, action)
    if proposal.outcome != "in_scope" or row["token_hash"] is None:
        raise _refuse(conn, who, action, proposal_id, 409, "scope_change_required",
                      "the plan is outside the approved scope; request the scope change and have it approved")
    if not hmac.compare_digest(token_digest(body.launch_token), row["token_hash"]):
        raise _refuse(conn, who, action, proposal_id, 403, "launch_token_invalid",
                      "the launch token does not belong to this proposal")
    if not hmac.compare_digest(plan_hash(body.plan), row["plan_hash"]):
        raise _refuse(conn, who, action, proposal_id, 409, "plan_modified",
                      "the plan differs from the proposal; ask for a new proposal")
    if row["job_id"]:
        if row["launch_key"] == idempotency_key:
            response.status_code = 200
            return to_investigation(get_job(conn, row["job_id"]))
        raise _refuse(conn, who, action, proposal_id, 409, "proposal_launched", "the proposal already launched a run")
    if row["expires_at"] <= ts(now_utc()):
        raise _refuse(conn, who, action, proposal_id, 410, "proposal_expired", "the proposal expired; ask again")
    plan = proposal.plan
    planning.gate(conn, who, case_id=plan.case_id, scope_id=plan.scope_id, subject_ids=plan.subject_ids,
                  source_ids=plan.source_ids, interval=plan.interval, action="job.create")
    for source_id in plan.source_ids:
        planning.usable_source(conn, request.app.state, source_id)
    unavailable = [m for m in plan.modules[1:] if not planning.module_available(request.app.state, m)]
    if unavailable:
        raise ApiError(424, "module_unavailable", "an analysis module of the plan is no longer available",
                       {"modules": unavailable})
    run = RunPlan(run_id=server_run_id(who.user_id, idempotency_key), purpose=plan.purpose, actor=who.username,
                  scope_ref=plan.scope_id, subject_ids=plan.subject_ids, interval=plan.interval,
                  source_ids=plan.source_ids, modules=plan.modules, analysis_mode=plan.analysis_mode,
                  budgets=plan.budgets, retention=plan.retention, test=plan.test)
    job, created = planning.queue_run(conn, plan.case_id, run, who, idempotency_key, kind=PLANNED)
    if not created:  # the key already launched a different request
        raise ApiError(409, "idempotency_conflict", "Idempotency-Key was used for a different request")
    if conn.execute("UPDATE assistant_proposals SET job_id = ?, launch_key = ? WHERE id = ? AND job_id IS NULL",
                    (job["id"], idempotency_key, proposal_id)).rowcount != 1:
        raise ApiError(409, "proposal_launched", "the proposal already launched a run")
    audit(conn, who.user_id, action, "assistant_proposal", proposal_id, job["id"])
    return to_investigation(job)


@router.post("/assistant/plan/{proposal_id}/request-scope", status_code=201)
def request_scope_change(proposal_id: str, body: ScopeChangeRequest, response: Response, conn: Conn,
                         who: Writer) -> Scope:
    """Create a pending scope request for exactly the plan's subjects, sources and interval (the normal 05A flow:
    a different principal holding scopes.approve must approve it). Repeating returns the same request."""
    action = "scope.request"
    row, proposal = _own(conn, who, proposal_id, action)
    if proposal.outcome != "scope_change":
        raise _refuse(conn, who, action, proposal_id, 409, "already_in_scope", "the plan is inside an approved scope")
    if row["scope_id"]:
        response.status_code = 200
        return get_scope(conn, row["scope_id"])
    if row["expires_at"] <= ts(now_utc()):
        raise _refuse(conn, who, action, proposal_id, 410, "proposal_expired", "the proposal expired; ask again")
    plan = proposal.plan
    scope = request_scope(conn, plan.case_id, ScopeRequest(subject_ids=plan.subject_ids, source_ids=plan.source_ids,
                                                           interval=plan.interval, purpose=plan.purpose,
                                                           valid_until=body.valid_until), who.user_id)
    conn.execute("UPDATE assistant_proposals SET scope_id = ? WHERE id = ?", (scope.scope_id, proposal_id))
    audit(conn, who.user_id, action, "scope", scope.scope_id, "created")
    return scope
