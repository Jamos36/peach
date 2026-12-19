"""Versioned detection rules (15B). Needs the rules module. Rules are deployment-wide definitions; run outputs they
are replayed on and shadow samples are visible to members of the run's case only.

    GET  /rules                                            latest revision of every rule (rules.read)
    POST /rules                                            new rule, draft revision 1 (rules.write)
    POST /rules/proposals                                  model-drafted proposal from an analyst request (rules.write)
    GET  /rules/{rule_id}                                  all revisions with approvals
    POST /rules/{rule_id}/revisions                        edit: a new draft revision; earlier approvals revoked
    GET  /rules/{rule_id}/revisions/{rev}
    POST /rules/{rule_id}/revisions/{rev}/propose          draft -> proposed (rules.write)
    POST /rules/{rule_id}/revisions/{rev}/approve          proposed -> approved_for_shadow (rules.approve, not author)
    POST /rules/{rule_id}/revisions/{rev}/replay           replay over completed runs of the user's cases
    GET  /rules/{rule_id}/revisions/{rev}/replays          replays as counts (approvers: all; others: own cases)
    GET  /rules/{rule_id}/revisions/{rev}/replays/{id}     stored replay result (counts per day, forecast)
    GET  /rules/{rule_id}/revisions/{rev}/replays/{id}/forecast
    GET  /rules/{rule_id}/revisions/{rev}/shadow           shadow counts per day; runs and samples of the user's cases

Editors (15D):
    GET  /rules/catalog                                    typed attributes per fact kind, step types, sources, modules
    POST /rules/validate                                   definition -> issues with paths (optionally against a scope)
    GET  /rules/{rule_id}/revisions/{rev}/replays/{id}/metrics   matches, daily load, duplicates, analyst time
    GET  /rules/workflows                                  latest revision of workflows bound to scopes of the user's cases
    POST /rules/workflows/validate                         definition -> issues with paths (cycles, missing, scope)
    POST /rules/workflows                                  new workflow, draft revision 1 (422 with issues if invalid)
    GET  /rules/workflows/{workflow_id}                    all revisions with approvals
    POST /rules/workflows/{workflow_id}/revisions          edit: a new draft revision; earlier approvals revoked
    POST /rules/workflows/{workflow_id}/revisions/{rev}/propose
    POST /rules/workflows/{workflow_id}/revisions/{rev}/approve  re-validated; approver is not the author

Saving a rule (create or edit) refuses missing sources and unavailable modules (422 invalid_definition with issues).
A model proposal is always stored as a draft, with its issues reported, so it opens as a testable draft.

Nothing here creates, raises or publishes an alert. Approval for limited rollout and activation: rollout_routes
(15C). A replay of an active revision whose forecast exceeds its daily ceiling pauses that rule's publisher.
"""

import asyncio
import json
import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import Field, PositiveInt

from argus.auth import Conn, Principal, load_in_scope, require
from argus.cases import is_member
from argus.cases.scopes import to_scope
from argus.contracts import Contract, ErrorEnvelope
from argus.db import audit, list_sources, now_utc, ts
from argus.inference.errors import InferenceError, ModelRouteUnavailable
from argus.inference.scheduler import CallContext, shared
from argus.inference.service import Inference
from argus.jobs.runners import _load_site_config
from argus.rules import RuleDefinition, RuleError, content_hash, rollout, store
from argus.rules import workflow as wf
from argus.rules.metrics import RevisionMetrics, metrics, review_minutes
from argus.rules.model import FIELDS, OPS
from argus.rules.proposal import Proposal, ProposalRequest, RulesConfig, propose
from argus.rules.replay import Forecast, ReplayResult, replay
from argus.rules.replay import load as load_replay
from argus.rules.replay import save as save_replay
from argus.rules.shadow import ShadowResults, results
from argus.rules.validate import (
    JUDGMENT_CAPABILITY,
    KIND_CAPABILITY,
    Issue,
    RuleContext,
    rule_issues,
    validate_rule,
)
from argus.settings import Settings

from .deps import require_capabilities
from .errors import ApiError

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}},
                   dependencies=[Depends(require_capabilities("rules.versioned", analysis="detection rules"))])

Reader = Annotated[Principal, Depends(require("rules.read"))]
Writer = Annotated[Principal, Depends(require("rules.write"))]
Approver = Annotated[Principal, Depends(require("rules.approve"))]
RULES_FILE = "rules.json"
MAX_REPLAY_JOBS = 50


class RulesSiteConfig(Contract):
    approved: bool
    approved_by: str | None = Field(default=None, min_length=1)
    version: str = Field(min_length=1)
    config: RulesConfig


def load_rules_config(settings: Settings) -> RulesConfig | None:
    return _load_site_config(settings, RULES_FILE, RulesSiteConfig, "rules")


def _api(e: RuleError) -> ApiError:
    return ApiError(e.status, e.code, e.message)


def _rev(conn: sqlite3.Connection, rule_id: str, revision: int) -> store.Revision:
    try:
        return store.get_revision(conn, rule_id, revision)
    except RuleError as e:
        raise _api(e) from None


def _job_visible(conn: sqlite3.Connection, user_id: str):
    def visible(job_id: str) -> bool:
        row = conn.execute("SELECT case_id FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return row is not None and is_member(conn, row[0], user_id)

    return visible


def _rules_config(request: Request) -> RulesConfig | None:
    if not hasattr(request.app.state, "rules_config"):
        request.app.state.rules_config = load_rules_config(request.app.state.settings)
    return request.app.state.rules_config


def _capabilities(request: Request) -> frozenset[str]:
    return frozenset(request.app.state.registry.capabilities)


def _sources(conn: sqlite3.Connection) -> frozenset[str]:
    return frozenset(c.id for c in list_sources(conn))


def _rule_context(request: Request, conn: sqlite3.Connection, scope_sources=None) -> RuleContext:
    return RuleContext(sources=_sources(conn), capabilities=_capabilities(request), scope_sources=scope_sources)


def _invalid(issues: list[Issue]) -> ApiError:
    return ApiError(422, "invalid_definition", "the definition does not validate",
                    {"issues": [i.model_dump() for i in issues]})


def _checked(request: Request, conn: sqlite3.Connection, defn: RuleDefinition) -> RuleDefinition:
    issues = rule_issues(defn, _rule_context(request, conn))
    if issues:
        raise _invalid(issues)
    return defn


@router.get("/rules")
def list_rules(conn: Conn, who: Reader) -> list[store.Revision]:
    return store.list_rules(conn)


@router.post("/rules", status_code=201)
def create_rule(body: RuleDefinition, request: Request, conn: Conn, who: Writer) -> store.Revision:
    return store.create_rule(conn, who.user_id, _checked(request, conn, body))


# Editor support (15D) ------------------------------------------------------------------------------------------

class KindInfo(Contract):
    kind: str
    capability: str
    available: bool
    fields: dict[str, str]  # attribute -> num | str | bool | list


class StepTypeInfo(Contract):
    type: str
    capability: str
    available: bool


class SourceInfo(Contract):
    source_id: str
    name: str


class Catalog(Contract):
    kinds: tuple[KindInfo, ...]
    operators: dict[str, tuple[str, ...]]  # field type -> operators
    judgment_available: bool
    step_types: tuple[StepTypeInfo, ...]
    sources: tuple[SourceInfo, ...]
    analyst_minutes_configured: bool


@router.get("/rules/catalog")
def catalog(request: Request, conn: Conn, who: Reader) -> Catalog:
    """What an editor may offer: typed attributes per fact kind, operators per type, step types and configured
    sources, each with whether its module is available here."""
    caps, cfg = _capabilities(request), _rules_config(request)
    return Catalog(
        kinds=tuple(KindInfo(kind=k, capability=KIND_CAPABILITY[k], available=KIND_CAPABILITY[k] in caps,
                             fields=dict(f)) for k, f in FIELDS.items()),
        operators={t: tuple(sorted(o)) for t, o in OPS.items()}, judgment_available=JUDGMENT_CAPABILITY in caps,
        step_types=tuple(StepTypeInfo(type=t, capability=c, available=c in caps) for t, c in wf.STEP_TYPES.items()),
        sources=tuple(SourceInfo(source_id=c.id, name=c.name) for c in list_sources(conn)),
        analyst_minutes_configured=cfg is not None and cfg.analyst_minutes_per_alert is not None)


class RuleValidationRequest(Contract):
    definition: dict  # validated here, so every problem is reported with its path rather than refused as a body
    scope_id: str | None = Field(default=None, min_length=1, max_length=128)  # check sources against this scope


class ValidationView(Contract):
    valid: bool
    issues: tuple[Issue, ...]
    content_hash: str | None = None  # of the definition as it would be saved


@router.post("/rules/validate")
def validate_rule_definition(body: RuleValidationRequest, request: Request, conn: Conn,
                             who: Reader) -> ValidationView:
    scope_sources = None
    if body.scope_id is not None:
        scope_sources = frozenset(to_scope(load_in_scope(conn, who, "scope", body.scope_id, "rule.validate")).source_ids)
    defn, issues = validate_rule(body.definition, _rule_context(request, conn, scope_sources))
    return ValidationView(valid=not issues, issues=tuple(issues),
                          content_hash=content_hash(defn) if defn is not None else None)


# Workflows (15D) ------------------------------------------------------------------------------------------------

def _reviews(who: Principal, reviewing: bool) -> bool:
    """Sentinel M2: approvers are never case members (D-013). On the read and approve paths a `rules.approve`
    holder sees a workflow's definition, hash and validation issues when its scope exists; no case content, and
    never on the write paths (create, revise, propose stay member-only)."""
    return reviewing and "rules.approve" in who.permissions


def _scope_visible(conn: sqlite3.Connection, who: Principal, reviewing: bool = False):
    def visible(scope_id: str) -> bool:
        row = conn.execute("SELECT case_id FROM scopes WHERE id = ?", (scope_id,)).fetchone()
        return row is not None and (_reviews(who, reviewing) or is_member(conn, row[0], who.user_id))

    return visible


def _workflow_context(request: Request, conn: sqlite3.Connection, who: Principal, scope_id: object,
                      reviewing: bool = False) -> wf.WorkflowContext:
    row = conn.execute("SELECT * FROM scopes WHERE id = ?", (scope_id,)).fetchone() if isinstance(scope_id, str) \
        else None
    scope, assignees = None, frozenset()
    if row is not None and (_reviews(who, reviewing) or is_member(conn, row["case_id"], who.user_id)):
        s = to_scope(row)
        scope = wf.ScopeView(status=s.status, source_ids=frozenset(s.source_ids))
        assignees = frozenset(r[0] for r in conn.execute(  # alert reviewers of the case (argus.alerts.reviewers)
            "SELECT m.user_id FROM case_members m JOIN user_roles r ON r.user_id = m.user_id "
            "AND r.role = 'alert_reviewer' WHERE m.case_id = ?", (row["case_id"],)))

    def rule(rule_id: str, revision: int) -> RuleDefinition | None:
        try:
            return store.get_revision(conn, rule_id, revision).definition
        except RuleError:
            return None

    return wf.WorkflowContext(sources=_sources(conn), capabilities=_capabilities(request), scope=scope, rule=rule,
                              assignees=assignees)


def _validate_workflow(request: Request, conn: sqlite3.Connection, who: Principal, raw: dict,
                       reviewing: bool = False) -> tuple[wf.WorkflowDefinition | None, list[Issue]]:
    return wf.validate_workflow(raw, _workflow_context(request, conn, who, raw.get("scope_id"), reviewing))


def _valid_workflow(request: Request, conn: sqlite3.Connection, who: Principal, raw: dict) -> wf.WorkflowDefinition:
    defn, issues = _validate_workflow(request, conn, who, raw)
    if issues or defn is None:
        audit(conn, who.user_id, "rule_workflow.save", "rule_workflow", None, "invalid_definition")
        conn.commit()
        raise _invalid(issues)
    return defn


def _workflow_rev(conn: sqlite3.Connection, who: Principal, workflow_id: str, revision: int | None = None,
                  reviewing: bool = False):
    """Revisions (or one) of a workflow bound to a scope of the user's cases (or, reviewing, any existing scope for
    an approver); 404 otherwise."""
    try:
        revs = wf.workflow_revisions(conn, workflow_id)
    except RuleError as e:
        raise _api(e) from None
    if not _scope_visible(conn, who, reviewing)(revs[-1].definition.scope_id):
        audit(conn, who.user_id, "rule_workflow.read", "rule_workflow", workflow_id, "denied")
        conn.commit()
        raise ApiError(404, "not_found", "not found")
    if revision is None:
        return revs
    found = next((r for r in revs if r.revision == revision), None)
    if found is None:
        raise ApiError(404, "not_found", "not found")
    return found


class WorkflowBody(Contract):
    definition: dict  # validated with paths; a WorkflowDefinition once it passes


@router.get("/rules/workflows")
def list_workflows(conn: Conn, who: Reader) -> list[wf.WorkflowRevision]:
    return wf.list_workflows(conn, _scope_visible(conn, who, reviewing=True))


@router.post("/rules/workflows/validate")
def validate_workflow(body: WorkflowBody, request: Request, conn: Conn, who: Reader) -> ValidationView:
    defn, issues = _validate_workflow(request, conn, who, body.definition, reviewing=True)
    return ValidationView(valid=not issues, issues=tuple(issues),
                          content_hash=wf.content_hash(defn) if defn is not None else None)


@router.post("/rules/workflows", status_code=201)
def create_workflow(body: WorkflowBody, request: Request, conn: Conn, who: Writer) -> wf.WorkflowRevision:
    return wf.create_workflow(conn, who.user_id, _valid_workflow(request, conn, who, body.definition))


@router.get("/rules/workflows/{workflow_id}")
def workflow_revisions(workflow_id: str, conn: Conn, who: Reader) -> list[wf.WorkflowRevision]:
    return _workflow_rev(conn, who, workflow_id, reviewing=True)


@router.post("/rules/workflows/{workflow_id}/revisions", status_code=201)
def new_workflow_revision(workflow_id: str, body: WorkflowBody, request: Request, conn: Conn,
                          who: Writer) -> wf.WorkflowRevision:
    _workflow_rev(conn, who, workflow_id)
    return wf.new_workflow_revision(conn, who.user_id, workflow_id, _valid_workflow(request, conn, who, body.definition))


@router.post("/rules/workflows/{workflow_id}/revisions/{revision}/propose")
def propose_workflow(workflow_id: str, revision: int, conn: Conn, who: Writer) -> wf.WorkflowRevision:
    _workflow_rev(conn, who, workflow_id, revision)
    try:
        return wf.propose_workflow(conn, who.user_id, workflow_id, revision)
    except RuleError as e:
        raise _api(e) from None


class WorkflowApprovalRequest(Contract):
    revision_hash: str = Field(min_length=1, max_length=80)


@router.post("/rules/workflows/{workflow_id}/revisions/{revision}/approve")
def approve_workflow(workflow_id: str, revision: int, body: WorkflowApprovalRequest, request: Request, conn: Conn,
                     who: Approver) -> wf.WorkflowRevision:
    rev = _workflow_rev(conn, who, workflow_id, revision, reviewing=True)
    _, issues = _validate_workflow(request, conn, who, rev.definition.model_dump(mode="json"), reviewing=True)
    try:
        return wf.approve_workflow(conn, who.user_id, workflow_id, revision, body.revision_hash, issues)
    except RuleError as e:
        raise _api(e) from None


class ProposalView(Contract):
    state: Literal["complete", "unavailable", "failed"]
    reason: str | None = None
    revision: store.Revision | None = None
    proposal: Proposal | None = None
    issues: tuple[Issue, ...] = ()  # validation of the stored draft (e.g. a source that is not configured)


def _inference(request: Request, conn: sqlite3.Connection) -> Inference:
    factory = getattr(request.app.state, "inference_factory", None)  # tests replace the model route
    if factory is not None:
        return factory(conn, request.app.state.settings)
    return Inference.from_db(conn, request.app.state.settings,
                             transport=getattr(request.app.state, "inference_transport", None),
                             scheduler=getattr(request.app.state, "inference_scheduler", None) or shared())


@router.post("/rules/proposals")
def model_proposal(body: ProposalRequest, request: Request, conn: Conn, who: Writer) -> ProposalView:
    """A model drafts a definition from the analyst's request. Stored as a `model_proposal` draft: replayable,
    never proposed or approved; an analyst adopts it by saving it as a new revision."""
    cfg = _rules_config(request)
    if cfg is None or cfg.proposal is None:
        return ProposalView(state="unavailable", reason="config_unset" if cfg is None else "proposal_unset")
    state = request.app.state.registry.states.get("inference")
    if state is None or state.status.value != "available":
        return ProposalView(state="unavailable", reason="module_unavailable")
    audit(conn, who.user_id, "rule.proposal", None, None, "started")
    conn.commit()  # no write lock is held while the model is called
    try:
        out = asyncio.run(propose(_inference(request, conn), body.request, cfg.proposal,
                                  call=CallContext.interactive(owner=who.user_id)))
    except InferenceError as e:
        unusable = isinstance(e, ModelRouteUnavailable) or e.code == "data_class_not_allowed" or e.fallback_eligible
        audit(conn, who.user_id, "rule.proposal", None, None, e.code)
        return ProposalView(state="unavailable" if unusable else "failed", reason=e.code)
    # Always stored as a draft, even with issues: it opens in the editor where it can be validated and replayed.
    rev = store.create_rule(conn, who.user_id, out.definition, origin="model_proposal")
    return ProposalView(state="complete", revision=rev, proposal=out,
                        issues=tuple(rule_issues(out.definition, _rule_context(request, conn))))


@router.get("/rules/{rule_id}")
def rule_revisions(rule_id: str, conn: Conn, who: Reader) -> list[store.Revision]:
    try:
        return store.revisions(conn, rule_id)
    except RuleError as e:
        raise _api(e) from None


@router.post("/rules/{rule_id}/revisions", status_code=201)
def new_revision(rule_id: str, body: RuleDefinition, request: Request, conn: Conn, who: Writer) -> store.Revision:
    try:
        return store.new_revision(conn, who.user_id, rule_id, _checked(request, conn, body))
    except RuleError as e:
        raise _api(e) from None


@router.get("/rules/{rule_id}/revisions/{revision}")
def get_revision(rule_id: str, revision: int, conn: Conn, who: Reader) -> store.Revision:
    return _rev(conn, rule_id, revision)


@router.post("/rules/{rule_id}/revisions/{revision}/propose")
def propose_revision(rule_id: str, revision: int, conn: Conn, who: Writer) -> store.Revision:
    try:
        return store.propose(conn, who.user_id, rule_id, revision)
    except RuleError as e:
        raise _api(e) from None


class ApprovalRequest(Contract):
    level: Literal["shadow"]  # limited rollout: POST .../rollout-approval (15C)
    revision_hash: str = Field(min_length=1, max_length=80)


@router.post("/rules/{rule_id}/revisions/{revision}/approve")
def approve_revision(rule_id: str, revision: int, body: ApprovalRequest, conn: Conn, who: Approver) -> store.Revision:
    try:
        return store.approve_shadow(conn, who.user_id, rule_id, revision, body.revision_hash)
    except RuleError as e:
        raise _api(e) from None


class ReplayRequest(Contract):
    job_ids: tuple[Annotated[str, Field(min_length=1, max_length=128)], ...] = Field(min_length=1,
                                                                                    max_length=MAX_REPLAY_JOBS)
    min_forecast_days: PositiveInt  # examined days required before a forecast is reported (no default, P-007)


class ReplayView(Contract):
    replay_id: str
    result: ReplayResult


@router.post("/rules/{rule_id}/revisions/{revision}/replay", status_code=201)
def replay_revision(rule_id: str, revision: int, body: ReplayRequest, request: Request, conn: Conn,
                    who: Writer) -> ReplayView:
    """Evaluate the revision over the stored outputs of completed runs of the user's cases. Counts only; no
    alert is created and no source is read."""
    rev = _rev(conn, rule_id, revision)
    for job_id in body.job_ids:
        load_in_scope(conn, who, "job", job_id, "rule.replay")
    result = replay(conn, rev, body.job_ids, getattr(request.app.state, "discovery_config", None),
                    min_forecast_days=body.min_forecast_days)
    replay_id = save_replay(conn, who.user_id, result, body.job_ids)
    rollout.check_replay(conn, result)  # 15C: an over-budget forecast of the active revision pauses its publisher
    return ReplayView(replay_id=replay_id, result=result)


class ReplaySummary(Contract):
    """One stored replay of a revision as rollout evidence: counts and forecast only, never run ids or content."""

    replay_id: str
    created_at: str
    expires_at: str | None
    requested_by: str  # username
    revision_hash: str
    current: bool  # replayed the revision's current hash (the only kind limited rollout accepts)
    runs: int
    examined_days: int
    matches: int
    would_alert: int
    forecast: Forecast


@router.get("/rules/{rule_id}/revisions/{revision}/replays")
def list_replays(rule_id: str, revision: int, conn: Conn, who: Reader) -> list[ReplaySummary]:
    """Unexpired replays of the revision, newest first. Approvers (never case members, D-013) see every replay as
    counts so they can choose the limited-rollout evidence; others see replays over runs of their own cases."""
    rev = _rev(conn, rule_id, revision)
    visible = _job_visible(conn, who.user_id)
    reviewing = "rules.approve" in who.permissions
    rows = conn.execute(
        "SELECT p.id, p.job_ids_json, p.result_json, p.created_at, p.expires_at, u.username FROM rule_replays p "
        "LEFT JOIN users u ON u.id = p.requested_by WHERE p.rule_id = ? AND p.revision = ? "
        "AND (p.expires_at IS NULL OR p.expires_at > ?) ORDER BY p.created_at DESC, p.rowid DESC",
        (rule_id, revision, ts(now_utc()))).fetchall()
    out = []
    for r in rows:
        jobs = json.loads(r["job_ids_json"])
        if not reviewing and not all(visible(j) for j in jobs):
            continue
        res = ReplayResult.model_validate_json(r["result_json"])
        out.append(ReplaySummary(
            replay_id=r["id"], created_at=r["created_at"], expires_at=r["expires_at"],
            requested_by=r["username"] or "unknown", revision_hash=res.revision_hash,
            current=res.revision_hash == rev.content_hash, runs=len(jobs),
            examined_days=res.forecast.examined_days, matches=res.matches, would_alert=res.would_alert,
            forecast=res.forecast))
    return out


def _replay(conn: sqlite3.Connection, who: Principal, rule_id: str, revision: int, replay_id: str) -> ReplayResult:
    found = load_replay(conn, rule_id, revision, replay_id)
    visible = _job_visible(conn, who.user_id)
    if found is None or not all(visible(j) for j in found[0]):
        audit(conn, who.user_id, "rule.replay.read", "rule", rule_id, "missing" if found is None else "denied")
        conn.commit()
        raise ApiError(404, "not_found", "not found")
    return found[1]


@router.get("/rules/{rule_id}/revisions/{revision}/replays/{replay_id}")
def get_replay(rule_id: str, revision: int, replay_id: str, conn: Conn, who: Reader) -> ReplayResult:
    return _replay(conn, who, rule_id, revision, replay_id)


@router.get("/rules/{rule_id}/revisions/{revision}/replays/{replay_id}/forecast")
def get_forecast(rule_id: str, revision: int, replay_id: str, conn: Conn, who: Reader) -> Forecast:
    return _replay(conn, who, rule_id, revision, replay_id).forecast


@router.get("/rules/{rule_id}/revisions/{revision}/shadow")
def get_shadow(rule_id: str, revision: int, conn: Conn, who: Reader) -> ShadowResults:
    _rev(conn, rule_id, revision)
    return results(conn, rule_id, revision, _job_visible(conn, who.user_id))


@router.get("/rules/{rule_id}/revisions/{revision}/replays/{replay_id}/metrics")
def get_metrics(rule_id: str, revision: int, replay_id: str, request: Request, conn: Conn,
                who: Reader) -> RevisionMetrics:
    """Historical matches, expected daily load, duplicates and analyst time (measured, configured or unknown)."""
    result = _replay(conn, who, rule_id, revision, replay_id)
    cfg = _rules_config(request)
    return metrics(replay_id, result, review_minutes(conn, rule_id, who.user_id),
                   cfg.analyst_minutes_per_alert if cfg is not None else None)
