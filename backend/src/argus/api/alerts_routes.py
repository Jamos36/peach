"""Manual alerts (15A). Case members only (load_in_scope: 404 otherwise, audited). Needs the alerts module.

    POST /alerts                         raise a manual alert (alerts.create) from a run's evidence or a finding
    GET  /alerts                         queue of the user's cases grouped by subject, day and rule, with counts
    GET  /alerts/publication             whether production alerts are authorized for this deployment
    GET  /alerts/{id}                    one alert with notes
    GET  /alerts/{id}/evidence           its event references re-read live (expired run data is reported)
    POST /alerts/{id}/assign             assignee: case member with the alert_reviewer role (alerts.review)
    POST /alerts/{id}/status             review status along the allowed transitions (alerts.review)
    POST /alerts/{id}/notes              dated note (alerts.create or alerts.review)
    POST /alerts/bulk                    assign / status / note on selected alerts, one result per alert
    GET  /cases/{case_id}/alerts         alerts of one case
    GET  /cases/{case_id}/alert-reviewers  possible assignees

The creation route is the only path that writes an alert (Publication policy): discovery, the worker and the
background review never call it. Production mode is gated here and again in argus.alerts.
"""

import asyncio
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import Field, model_validator

from argus import alerts
from argus.alerts import AlertError, AlertView
from argus.alerts.store import Mode, Status
from argus.auth import Conn, Principal, load_in_scope, require
from argus.commands import ParsedCommand, launch_from_event, parse_launch
from argus.contracts import Contract, ErrorEnvelope, EventRef, Interval, RunPlan, SourceRequest
from argus.discovery import findings as finding_store
from argus.jobs.binding import RUN_FIELDS

from . import commands_routes, runs
from .deps import require_capabilities
from .errors import ApiError

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}},
                   dependencies=[Depends(require_capabilities("alerts.manual", analysis="manual alerts"))])

Reader = Annotated[Principal, Depends(require("alerts.read"))]
Creator = Annotated[Principal, Depends(require("alerts.create"))]
Reviewer = Annotated[Principal, Depends(require("alerts.review"))]

MAX_EVIDENCE_PAGE = 20
MAX_BULK = 200
Text = Annotated[str, Field(min_length=1, max_length=2000)]


class NewAlert(Contract):
    """Exactly one basis: a finding (its references, subject and period) or a run with selected references."""

    reason: Text
    finding_id: str | None = Field(default=None, max_length=64)
    finding_version: int | None = Field(default=None, ge=1)
    job_id: str | None = Field(default=None, max_length=128)
    evidence: tuple[EventRef, ...] = Field(default=(), max_length=50)  # run basis: required; finding: a subset
    subject_ref: str | None = Field(default=None, max_length=200)  # run basis only
    period: Interval | None = None  # run basis only; clipped to the run interval (default: all of it)
    mode: Mode = "test"  # production must be chosen explicitly and is gated
    # What the alert rests on. Default: this explicit analyst decision. Command indicator flags alone
    # (encoded_command, base64_like, ...) are refused: encoding_or_obfuscation_only.
    basis: tuple[Annotated[str, Field(min_length=1, max_length=64)], ...] = Field(
        default=("analyst_decision",), min_length=1, max_length=10)


class Assign(Contract):
    assignee: str | None = Field(max_length=64)


class StatusChange(Contract):
    status: Status


class NewNote(Contract):
    text: Text


class Bulk(Contract):
    alert_ids: tuple[str, ...] = Field(min_length=1, max_length=MAX_BULK)
    action: Literal["assign", "status", "note"]
    assignee: str | None = Field(default=None, max_length=64)
    status: Status | None = None
    text: str | None = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def _complete(self) -> "Bulk":
        if (self.action == "status" and self.status is None) or (self.action == "note" and not self.text):
            raise ValueError(f"{self.action} needs its value")
        return self


class BulkItem(Contract):
    alert_id: str
    ok: bool
    code: str | None = None  # refusal code when not ok


class BulkResult(Contract):
    action: str
    succeeded: int
    failed: int
    results: tuple[BulkItem, ...]


class AlertGroup(Contract):
    subject_ref: str | None
    day: date
    rule: str  # "manual" or the rule reference
    count: int  # measured: alerts in this group under the filters
    by_status: dict[str, int]
    alerts: tuple[AlertView, ...]


class AlertQueue(Contract):
    total: int
    production_enabled: bool
    groups: tuple[AlertGroup, ...]


class Publication(Contract):
    production_enabled: bool  # owner decision (Settings.alerts_production_enabled); off by default


class AlertRefEvidence(Contract):
    ref: EventRef
    status: str  # found | expired | unauthorized | not_found | unavailable
    reason: str | None = None
    link: runs.SourceLink | None = None
    event: runs.EventRow | None = None  # read live for this response, never stored


class AlertEvidence(Contract):
    alert_id: str
    job_id: str
    total: int
    offset: int
    items: tuple[AlertRefEvidence, ...]


class ReviewerView(Contract):
    user_id: str
    username: str


def _api(e: AlertError) -> ApiError:
    return ApiError(e.status, e.code, e.message)


# Creation ----------------------------------------------------------------------------------------------------

def _from_finding(conn: sqlite3.Connection, who: Principal, body: NewAlert):
    load_in_scope(conn, who, "finding", body.finding_id, action="alert.create")
    f = finding_store.load(conn, body.finding_id, body.finding_version)
    if f is None:
        raise ApiError(404, "not_found", "not found")
    if body.job_id not in (None, f.job_id) or body.subject_ref is not None or body.period is not None:
        raise ApiError(422, "basis_conflict", "an alert from a finding takes the finding's run, subject and period")
    refs = body.evidence or f.finding.event_refs
    if not set(refs) <= set(f.finding.event_refs):
        raise ApiError(422, "evidence_not_in_finding", "selected evidence must be references of the finding")
    job = conn.execute("SELECT plan_json FROM jobs WHERE id = ?", (f.job_id,)).fetchone()
    plan = RunPlan.model_validate_json(job["plan_json"])
    return (f.case_id, f.job_id, plan, refs, f.finding.subject_ref, f.finding.period,
            (f.finding.finding_id, f.finding.version))


def _from_run(conn: sqlite3.Connection, who: Principal, body: NewAlert):
    row = load_in_scope(conn, who, "job", body.job_id, action="alert.create")
    plan = RunPlan.model_validate_json(row["plan_json"])
    if not body.evidence:
        raise ApiError(422, "evidence_required", "select at least one event reference")
    if any(r.source_id not in plan.source_ids or not (r.raw_locator or r.source_event_id) for r in body.evidence):
        raise ApiError(422, "evidence_out_of_scope", "evidence must reference a record of a source of this run")
    subject = body.subject_ref
    if subject is None and len(plan.subject_ids) == 1:
        subject = plan.subject_ids[0]
    if subject is not None and plan.subject_ids and subject not in plan.subject_ids:
        raise ApiError(422, "subject_out_of_scope", "the subject is not one of this run's subjects")
    period = body.period or plan.interval  # clipped to the run interval; no overlap is refused
    start, end = max(period.start, plan.interval.start), min(period.end, plan.interval.end)
    if start >= end:
        raise ApiError(422, "period_out_of_scope", "the period must overlap the run interval")
    period = Interval(start=start, end=end)
    return row["case_id"], row["id"], plan, body.evidence, subject, period, None


def _parsed_commands(request: Request, conn: sqlite3.Connection, who: Principal, job_id: str,
                     refs: tuple[EventRef, ...]) -> list[ParsedCommand]:
    """The evidence's process launches re-read at the source (run scope gate) and parsed in memory (11A), for the
    command alert policy. Nothing is stored. Empty when command review is not configured; records that cannot be
    read are skipped (the basis rule in argus.alerts still refuses flag-only bases)."""
    cfg = commands_routes._config(request)
    if cfg is None:
        return []
    parsed = []
    for ref in refs:
        try:
            g = runs._gate_job(conn, request, who, job_id, ref.source_id, None, "alert.create")
            if g.expired:
                continue
            adapter, subjects = runs._adapter(request, g.cfg, g.plan.subject_ids, g.plan.interval, g.plan.run_id)
            req = SourceRequest(run_id=g.plan.run_id, source_id=ref.source_id, subject_refs=subjects,
                                fields=RUN_FIELDS, interval=g.plan.interval)
            event = asyncio.run(runs._bounded(adapter.evidence_lookup(ref, req))).event
        except Exception:  # noqa: BLE001, S112 - unreadable evidence is not parsed; see docstring
            continue
        if event is not None and event.subject_ref in subjects and g.plan.interval.contains(event.timestamp) and (
                record := launch_from_event(event)) is not None:
            parsed.append(parse_launch(record, cfg.parse))
    return parsed


@router.post("/alerts", status_code=201)
def raise_alert(body: NewAlert, request: Request, conn: Conn, who: Creator) -> AlertView:
    """An analyst's explicit manual alert. Author and reason are kept. Test mode (default): a local draft with no
    external effect. Production: refused unless authorized for the deployment, from a non-test run."""
    if body.finding_id is None and body.job_id is None:
        raise ApiError(422, "evidence_basis_required", "give a finding or a run with selected evidence")
    case_id, job_id, plan, refs, subject, period, finding = (
        _from_finding if body.finding_id else _from_run)(conn, who, body)
    commands = _parsed_commands(request, conn, who, job_id, tuple(refs))
    try:
        return alerts.create_manual(
            conn, request.app.state.settings, request.app.state.alert_publisher, actor=who.user_id,
            permissions=who.permissions, case_id=case_id, job_id=job_id, run_is_test=plan.test, evidence=tuple(refs),
            period=period, subject_ref=subject, reason=body.reason, mode=body.mode, finding=finding,
            basis=body.basis, commands=commands)
    except AlertError as e:
        raise _api(e) from None


# Queue and reading -------------------------------------------------------------------------------------------

def _group(views: list[AlertView]) -> tuple[AlertGroup, ...]:
    groups: dict[tuple, list[AlertView]] = defaultdict(list)
    for v in views:
        groups[(v.day, v.subject_ref or "", v.rule_ref or "manual")].append(v)
    ordered = sorted(groups.items(), key=lambda kv: (-kv[0][0].toordinal(), kv[0][1], kv[0][2]))
    return tuple(AlertGroup(subject_ref=items[0].subject_ref, day=day, rule=rule, count=len(items),
                            by_status=dict(Counter(a.status for a in items)), alerts=tuple(items))
                 for (day, _, rule), items in ordered)


@router.get("/alerts")
def queue(request: Request, conn: Conn, who: Reader, case_id: Annotated[str | None, Query(max_length=64)] = None,
          status: Annotated[tuple[Status, ...], Query()] = (),
          assignee: Annotated[str | None, Query(max_length=64, description="user id, me or unassigned")] = None,
          mode: Mode | None = None, subject_ref: Annotated[str | None, Query(max_length=200)] = None) -> AlertQueue:
    """Alerts of the user's cases grouped by subject, UTC day and rule (manual alerts form the "manual" rule
    group). Counts are measured over the filtered alerts; each group lists its alerts with their references."""
    views = alerts.list_for_user(conn, who.user_id, case_id=case_id, statuses=status,
                                 assignee=who.user_id if assignee == "me" else assignee, mode=mode,
                                 subject_ref=subject_ref)
    return AlertQueue(total=len(views), production_enabled=request.app.state.settings.alerts_production_enabled,
                      groups=_group(views))


@router.get("/alerts/publication")
def publication(request: Request, _: Reader) -> Publication:
    return Publication(production_enabled=request.app.state.settings.alerts_production_enabled)


@router.get("/alerts/{alert_id}")
def get_alert(alert_id: str, conn: Conn, who: Reader) -> AlertView:
    load_in_scope(conn, who, "alert", alert_id)
    return alerts.get(conn, alert_id)


@router.get("/alerts/{alert_id}/evidence")
def alert_evidence(alert_id: str, request: Request, conn: Conn, who: Reader,
                   offset: Annotated[int, Query(ge=0)] = 0,
                   limit: Annotated[int, Query(ge=1, le=MAX_EVIDENCE_PAGE)] = MAX_EVIDENCE_PAGE) -> AlertEvidence:
    """Each reference of the alert looked up again through its run's evidence lookup (same scope gate). Expired
    run data or scope, unreachable sources and refused lookups are reported per reference, with the reference
    kept. Only the alert's own references are read."""
    load_in_scope(conn, who, "alert", alert_id, action="alert.evidence")
    a = alerts.get(conn, alert_id)
    items = []
    for ref in a.evidence[offset:offset + limit]:
        try:
            v = runs.evidence_lookup(a.job_id, request, conn, who, source=ref.source_id, locator=ref.raw_locator,
                                     event_id=ref.source_event_id)
        except ApiError as e:
            if e.status_code not in (403, 424, 502):
                raise
            items.append(AlertRefEvidence(ref=ref, status="unauthorized" if e.status_code == 403 else "unavailable",
                                          reason=e.envelope.code))
            continue
        items.append(AlertRefEvidence(ref=ref, status=str(v.status), reason=v.reason, link=v.link, event=v.event))
    return AlertEvidence(alert_id=alert_id, job_id=a.job_id, total=len(a.evidence), offset=offset,
                         items=tuple(items))


# Review ------------------------------------------------------------------------------------------------------

def _change(conn: sqlite3.Connection, who: Principal, alert_id: str, action: str,
            fn: Callable[[], AlertView]) -> AlertView:
    load_in_scope(conn, who, "alert", alert_id, action=action)
    try:
        return fn()
    except AlertError as e:
        raise _api(e) from None


@router.post("/alerts/{alert_id}/assign")
def assign(alert_id: str, body: Assign, conn: Conn, who: Reviewer) -> AlertView:
    return _change(conn, who, alert_id, "alert.assign",
                   lambda: alerts.assign(conn, who.user_id, who.permissions, alert_id, body.assignee))


@router.post("/alerts/{alert_id}/status")
def change_status(alert_id: str, body: StatusChange, conn: Conn, who: Reviewer) -> AlertView:
    return _change(conn, who, alert_id, "alert.status",
                   lambda: alerts.set_status(conn, who.user_id, who.permissions, alert_id, body.status))


@router.post("/alerts/{alert_id}/notes", status_code=201)
def add_note(alert_id: str, body: NewNote, conn: Conn, who: Reader) -> AlertView:
    return _change(conn, who, alert_id, "alert.note",
                   lambda: alerts.add_note(conn, who.user_id, who.permissions, alert_id, body.text))


@router.post("/alerts/bulk")
def bulk(body: Bulk, conn: Conn, who: Reader) -> BulkResult:
    """Apply one action to each selected alert independently. Alerts outside the user's cases, refused
    transitions or assignees are reported per alert; the others are applied."""
    need = {"assign": {"alerts.review"}, "status": {"alerts.review"}, "note": {"alerts.review", "alerts.create"}}
    if not need[body.action] & who.permissions:
        raise ApiError(403, "forbidden", "permission required", {"permission": min(need[body.action])})
    results = []
    for alert_id in dict.fromkeys(body.alert_ids):
        try:
            load_in_scope(conn, who, "alert", alert_id, action=f"alert.{body.action}")
            if body.action == "assign":
                alerts.assign(conn, who.user_id, who.permissions, alert_id, body.assignee)
            elif body.action == "status":
                alerts.set_status(conn, who.user_id, who.permissions, alert_id, body.status)
            else:
                alerts.add_note(conn, who.user_id, who.permissions, alert_id, body.text)
            results.append(BulkItem(alert_id=alert_id, ok=True))
        except ApiError as e:
            results.append(BulkItem(alert_id=alert_id, ok=False, code=e.envelope.code))
        except AlertError as e:
            results.append(BulkItem(alert_id=alert_id, ok=False, code=e.code))
    ok = sum(r.ok for r in results)
    return BulkResult(action=body.action, succeeded=ok, failed=len(results) - ok, results=tuple(results))


# Cases -------------------------------------------------------------------------------------------------------

@router.get("/cases/{case_id}/alerts")
def case_alerts(case_id: str, conn: Conn, who: Reader) -> list[AlertView]:
    load_in_scope(conn, who, "case", case_id)
    return alerts.list_for_user(conn, who.user_id, case_id=case_id)


@router.get("/cases/{case_id}/alert-reviewers")
def case_reviewers(case_id: str, conn: Conn, who: Reader) -> list[ReviewerView]:
    load_in_scope(conn, who, "case", case_id)
    return [ReviewerView(user_id=r["id"], username=r["username"]) for r in alerts.reviewers(conn, case_id)]
