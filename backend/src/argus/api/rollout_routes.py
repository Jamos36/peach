"""Limited rollout of rule revisions (15C). Needs the rules and alerts modules.

    POST /rules/{rule_id}/revisions/{rev}/rollout-approval   approve for limited rollout (rules.approve, not author):
                                                             reviewed hash, replay id, limited scope, optional 18B ref
    GET  /rollout                                            production state, global pause and ceiling, every current
                                                             activation with today's counts, open warnings (rules.pause)
    GET  /rollout/rules/{rule_id}                            activation history, counts per day and reason, warnings
    POST /rollout/rules/{rule_id}/activate                   {revision, daily_ceiling?} (rules.rollout)
    POST /rollout/rules/{rule_id}/pause                      {reason} (rules.pause)
    POST /rollout/rules/{rule_id}/resume                     (rules.rollout)
    POST /rollout/rules/{rule_id}/deactivate                 {reason?} (rules.rollout); created alerts stay
    POST /rollout/rules/{rule_id}/rollback                   {revision} (rules.rollout)
    POST /rollout/pause                                      {reason} pause every rule publisher (rules.pause)
    POST /rollout/resume                                     (rules.rollout)
    POST /rollout/warnings/{id}/acknowledge                  (rules.pause)

Pausing is open to analysts, approvers and admins (stopping is always safe); activating, resuming and rolling back
need an approver. None of these routes creates an alert: rule alerts are created only by the worker
(argus.alerts.rollout), and only while production publication is authorized for the deployment (D-014).
"""

import sqlite3
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import Field, PositiveInt

from argus.auth import Conn, Principal, require
from argus.contracts import Contract, ErrorEnvelope
from argus.db import now_utc
from argus.rules import RuleError, get_revision
from argus.rules import rollout as ro

from .deps import require_capabilities
from .errors import ApiError

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}},
                   dependencies=[Depends(require_capabilities("rules.versioned", "alerts.manual",
                                                              analysis="limited rule rollout"))])

Approver = Annotated[Principal, Depends(require("rules.approve"))]
Operator = Annotated[Principal, Depends(require("rules.rollout"))]
Pauser = Annotated[Principal, Depends(require("rules.pause"))]
Reason = Annotated[str, Field(min_length=1, max_length=500)]


def _api(e: RuleError) -> ApiError:
    return ApiError(e.status, e.code, e.message)


class RolloutApprovalRequest(Contract):
    revision_hash: str = Field(min_length=1, max_length=80)
    replay_id: str = Field(min_length=1, max_length=80)
    scope: ro.RolloutScope
    evaluation_ref: str | None = Field(default=None, min_length=1, max_length=128,
                                       pattern=r"^[A-Za-z0-9_.:/-]+$")


@router.post("/rules/{rule_id}/revisions/{revision}/rollout-approval", status_code=201)
def approve_rollout(rule_id: str, revision: int, body: RolloutApprovalRequest, conn: Conn,
                    who: Approver) -> ro.RolloutApproval:
    try:
        return ro.approve_rollout(conn, who.user_id, rule_id, revision, body.revision_hash, body.replay_id,
                                  body.scope, body.evaluation_ref)
    except RuleError as e:
        raise _api(e) from None


class RuleRollout(Contract):
    rule_id: str
    name: str
    activation: ro.Activation
    scope: ro.RolloutScope | None
    created_today: int
    suppressed_today: dict[str, int]  # reason -> count, this UTC day
    suppressed_total: int  # every suppressed match of this activation's revision so far


class RolloutOverview(Contract):
    production_enabled: bool
    global_ceiling: int | None  # None: unset, no rule alert is created
    global_control: ro.GlobalControl
    created_today: int  # rule alerts of every rule this UTC day
    rules: tuple[RuleRollout, ...]
    warnings: tuple[ro.OperationalWarning, ...]  # open (unacknowledged)


def _rule_rollout(conn: sqlite3.Connection, act: ro.Activation) -> RuleRollout:
    today = now_utc().date().isoformat()
    rows = ro.counts(conn, act.rule_id, act.revision)
    ra = ro.rollout_approval(conn, act.approval_id)
    return RuleRollout(
        rule_id=act.rule_id, name=get_revision(conn, act.rule_id, act.revision).definition.name, activation=act,
        scope=ra.scope if ra else None,
        created_today=ro.created_on(conn, now_utc().date(), f"{act.rule_id}@{act.revision}"),
        suppressed_today={r["outcome"]: r["count"] for r in rows if r["day"] == today and r["outcome"] != "created"},
        suppressed_total=sum(r["count"] for r in rows if r["outcome"] != "created"))


@router.get("/rollout")
def overview(request: Request, conn: Conn, who: Pauser) -> RolloutOverview:
    settings = request.app.state.settings
    return RolloutOverview(
        production_enabled=settings.alerts_production_enabled, global_ceiling=settings.alerts_rule_daily_ceiling,
        global_control=ro.global_control(conn), created_today=ro.created_on(conn, now_utc().date()),
        rules=tuple(_rule_rollout(conn, a) for a in ro.current_activations(conn)),
        warnings=tuple(ro.warnings(conn, open_only=True)))


class DayCounts(Contract):
    day: str
    revision: int
    outcome: str  # created, or the suppression reason
    count: int


class RuleRolloutDetail(Contract):
    rule_id: str
    activations: tuple[ro.Activation, ...]  # history, oldest first
    days: tuple[DayCounts, ...]
    warnings: tuple[ro.OperationalWarning, ...]


@router.get("/rollout/rules/{rule_id}")
def rule_detail(rule_id: str, conn: Conn, who: Pauser) -> RuleRolloutDetail:
    if not conn.execute("SELECT 1 FROM rules WHERE id = ?", (rule_id,)).fetchone():
        raise ApiError(404, "not_found", "not found")
    return RuleRolloutDetail(rule_id=rule_id, activations=tuple(ro.history(conn, rule_id)),
                             days=tuple(DayCounts(day=r["day"], revision=r["revision"], outcome=r["outcome"],
                                                  count=r["count"]) for r in ro.counts(conn, rule_id)),
                             warnings=tuple(ro.warnings(conn, rule_id=rule_id)))


class ActivateRequest(Contract):
    revision: PositiveInt
    daily_ceiling: PositiveInt | None = None  # default: the approved maximum alerts per day


class PauseRequest(Contract):
    reason: Reason


class DeactivateRequest(Contract):
    reason: Reason = "deactivated"


class RollbackRequest(Contract):
    revision: PositiveInt


def _run(fn, *args) -> ro.Activation:
    try:
        return fn(*args)
    except RuleError as e:
        raise _api(e) from None


@router.post("/rollout/rules/{rule_id}/activate", status_code=201)
def activate(rule_id: str, body: ActivateRequest, conn: Conn, who: Operator) -> ro.Activation:
    return _run(ro.activate, conn, who.user_id, rule_id, body.revision, body.daily_ceiling)


@router.post("/rollout/rules/{rule_id}/pause")
def pause(rule_id: str, body: PauseRequest, conn: Conn, who: Pauser) -> ro.Activation:
    return _run(ro.pause, conn, who.user_id, rule_id, body.reason)


@router.post("/rollout/rules/{rule_id}/resume")
def resume(rule_id: str, conn: Conn, who: Operator) -> ro.Activation:
    return _run(ro.resume, conn, who.user_id, rule_id)


@router.post("/rollout/rules/{rule_id}/deactivate")
def deactivate(rule_id: str, body: DeactivateRequest, conn: Conn, who: Operator) -> ro.Activation:
    return _run(ro.deactivate, conn, who.user_id, rule_id, body.reason)


@router.post("/rollout/rules/{rule_id}/rollback", status_code=201)
def rollback(rule_id: str, body: RollbackRequest, conn: Conn, who: Operator) -> ro.Activation:
    return _run(ro.rollback, conn, who.user_id, rule_id, body.revision)


@router.post("/rollout/pause")
def pause_all(body: PauseRequest, conn: Conn, who: Pauser) -> ro.GlobalControl:
    return ro.set_global_pause(conn, who.user_id, True, body.reason)


@router.post("/rollout/resume")
def resume_all(conn: Conn, who: Operator) -> ro.GlobalControl:
    return ro.set_global_pause(conn, who.user_id, False)


@router.post("/rollout/warnings/{warning_id}/acknowledge", status_code=204)
def acknowledge(warning_id: int, conn: Conn, who: Pauser) -> None:
    try:
        ro.acknowledge(conn, who.user_id, warning_id)
    except RuleError as e:
        raise _api(e) from None
