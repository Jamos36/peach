"""Subject selections (05B): build a selection for a case, request a scope for it, launch one multi-subject run,
save templates, and accept authenticated external alerts as draft selections.

Gate order for a launch matches 05A: permission -> case membership (404) -> approved scope covering every
selected subject, every source and the interval (403) -> sources configured and available (424). One selection
launches at most one run; repeating its Idempotency-Key returns that run.
"""

import sqlite3
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from argus.auth import Conn, Principal, load_in_scope, require
from argus.cases.external import authenticate
from argus.cases.roster import (
    SUBJECT_ID,
    RosterInfo,
    RosterUnavailable,
    list_rosters,
    load_definition,
    load_roster,
)
from argus.cases.scopes import Scope, ScopeDenied, ScopeRequest, check_scope, request_scope
from argus.cases.selection import (
    MAX_CSV_BYTES,
    MAX_SUBJECTS,
    ExternalRef,
    ListTemplateParams,
    Method,
    RandomTemplateParams,
    Selection,
    SelectionError,
    SelectionRecord,
    Template,
    _Builder,
    approved_scope_subjects,
    find_external,
    from_list,
    get_template,
    list_for_user,
    list_templates,
    parse_csv,
    random_sample,
    restricting_scope,
    save,
    save_template,
    split_pasted,
    to_selection,
)
from argus.contracts import (
    AnalysisMode,
    Budgets,
    Contract,
    ErrorEnvelope,
    Interval,
    JobState,
    RunPlan,
    UtcDatetime,
)
from argus.db import audit
from argus.db.idempotency import serialize
from argus.jobs import (
    IdempotencyConflict,
    Investigation,
    create_job,
    get_job,
    planning,
    server_run_id,
    set_state,
    to_investigation,
)
from argus.pipeline.planner import KIND as PLANNED

from .errors import ApiError
from .runs import _deny, _source, launch_modules

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})

Reader = Annotated[Principal, Depends(require("investigations.read"))]
Writer = Annotated[Principal, Depends(require("investigations.write"))]

MAX_EXTERNAL_BODY = 64 * 1024


class SelectionRequest(Contract):
    method: Literal["pasted", "csv", "random_sample", "template", "existing_case"]
    text: str | None = Field(default=None, max_length=MAX_CSV_BYTES)  # pasted ids or CSV content
    csv_column: str | None = Field(default=None, min_length=1, max_length=200)  # None: single column, no header
    scope_id: str | None = None  # restrict to this approved scope of the case
    roster_id: str | None = None  # tenure and eligibility source (required for random samples)
    as_of: date | None = None
    filters: dict[str, tuple[str, ...]] = Field(default_factory=dict, max_length=20)
    sample_size: int | None = Field(default=None, ge=1, le=MAX_SUBJECTS)
    seed: int | None = Field(default=None, ge=0, lt=2**63)
    template_id: str | None = None
    source_case_id: str | None = None
    source_scope_id: str | None = None


class ScopeForSelection(Contract):
    source_ids: tuple[str, ...] = Field(min_length=1, max_length=100)
    interval: Interval
    purpose: str = Field(min_length=1, max_length=500)
    valid_until: UtcDatetime


class SelectionLaunch(Contract):
    scope_id: str | None = None  # default: the scope requested for the selection
    source_ids: tuple[str, ...] = Field(min_length=1, max_length=100)
    interval: Interval
    reason: str = Field(min_length=1, max_length=500)
    budgets: Budgets = Budgets()
    analysis_mode: AnalysisMode = AnalysisMode.survey
    test: bool = True


class TemplateRequest(Contract):
    name: str = Field(min_length=1, max_length=200)
    method: Literal["random_sample", "pasted"]
    case_id: str | None = None  # required for list (pasted) templates
    random: RandomTemplateParams | None = None
    subject_ids: tuple[str, ...] | None = Field(default=None, max_length=MAX_SUBJECTS)


class ExternalAlert(BaseModel):
    """Untrusted payload: only these fields are read; anything else is ignored and never stored."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    alert_id: str = Field(pattern=r"^[A-Za-z0-9_.:@-]{1,128}$")
    subject_ids: tuple[Annotated[str, Field(max_length=256)], ...] = Field(min_length=1, max_length=MAX_SUBJECTS)
    time_hint: Interval | None = None


class ExternalReceipt(Contract):
    selection_id: str
    status: str
    duplicate: bool


def _fail(e: SelectionError | RosterUnavailable) -> ApiError:
    if isinstance(e, RosterUnavailable):
        return ApiError(424 if e.code != "roster_not_found" else 404, e.code, "the roster cannot be used")
    return ApiError(e.status, e.code, "the selection input was refused")


# Rosters and templates -------------------------------------------------------------------------------------

@router.get("/selection-rosters")
def rosters(request: Request, _: Reader) -> list[RosterInfo]:
    """Approved roster definitions (id, version, authority, filter names). Rows are never returned."""
    return list_rosters(request.app.state.settings)


@router.get("/selection-templates")
def templates(conn: Conn, who: Reader) -> list[Template]:
    return list_templates(conn, who.user_id)


@router.post("/selection-templates", status_code=201)
def new_template(body: TemplateRequest, request: Request, conn: Conn, who: Writer) -> Template:
    if body.method == "random_sample":
        if body.random is None or body.case_id is not None or body.subject_ids is not None:
            raise ApiError(422, "template_invalid", "a random-sample template takes sampling parameters only")
        try:
            definition = load_definition(request.app.state.settings, body.random.roster_id)
        except RosterUnavailable as e:
            raise _fail(e) from None
        if not set(body.random.filters) <= set(definition.attributes):
            raise ApiError(422, "unknown_filter", "filter is not an attribute of the roster")
        params, case_id = body.random, None
    else:
        if body.case_id is None or not body.subject_ids or body.random is not None:
            raise ApiError(422, "template_invalid", "a list template takes a case and subject ids")
        load_in_scope(conn, who, "case", body.case_id, action="selection_template.create")
        if not all(SUBJECT_ID.match(s) for s in body.subject_ids):
            raise ApiError(422, "invalid_id", "subject ids must be opaque tokens")
        params, case_id = ListTemplateParams(subject_ids=tuple(sorted(set(body.subject_ids)))), body.case_id
    t = save_template(conn, body.name, body.method, params, case_id, who.user_id)
    audit(conn, who.user_id, "selection_template.create", "selection_template", t.template_id, "created")
    return t


# Selections ------------------------------------------------------------------------------------------------

def _build(conn: sqlite3.Connection, request: Request, who: Principal, case_id: str, body: SelectionRequest
           ) -> SelectionRecord:
    settings = request.app.state.settings
    scope_ids = restricting_scope(conn, case_id, body.scope_id)
    extra = {"restrict_scope_id": body.scope_id}
    roster = load_roster(settings, body.roster_id) if body.roster_id else None
    checks = {"roster": roster, "as_of": body.as_of, "filters": body.filters, "scope_ids": scope_ids}
    m = body.method
    if m == "pasted":
        if body.text is None:
            raise SelectionError("text_required")
        return from_list([(t, None) for t in split_pasted(body.text)], method=Method.pasted, **checks, **extra)
    if m == "csv":
        if body.text is None:
            raise SelectionError("text_required")
        b = _Builder()
        parse_csv(body.text, body.csv_column, b)
        return from_list(None, method=Method.csv, builder=b, csv_column=body.csv_column, **checks, **extra)
    if m == "random_sample":
        if roster is None or body.as_of is None or body.sample_size is None:
            raise SelectionError("random_sample_incomplete")
        return random_sample(roster, as_of=body.as_of, sample_size=body.sample_size, filters=body.filters,
                             seed=body.seed, scope_ids=scope_ids, **extra)
    if m == "existing_case":
        if body.source_case_id is None:
            raise SelectionError("source_case_required")
        load_in_scope(conn, who, "case", body.source_case_id, action="selection.reuse_case")
        entries, scopes = approved_scope_subjects(conn, body.source_case_id, body.source_scope_id)
        return from_list(entries, method=Method.existing_case, source_case_id=body.source_case_id,
                         source_scope_ids=scopes, **checks, **extra)
    # template
    t = get_template(conn, body.template_id) if body.template_id else None
    if t is None or (t.case_id is not None and t.case_id != case_id):
        audit(conn, who.user_id, "selection.template", "selection_template", body.template_id, "missing")
        conn.commit()
        raise SelectionError("template_not_found", 404)
    if body.filters or body.sample_size is not None:
        raise SelectionError("template_parameters_fixed")
    provenance = {"template_id": t.template_id, "template_method": t.method, **extra}
    if isinstance(t.params, RandomTemplateParams):
        if body.as_of is None:
            raise SelectionError("as_of_required")
        return random_sample(load_roster(settings, t.params.roster_id), as_of=body.as_of,
                             sample_size=t.params.sample_size, filters=t.params.filters, seed=body.seed,
                             scope_ids=scope_ids, method=Method.template, **provenance)
    return from_list([(s, None) for s in t.params.subject_ids], method=Method.template, **checks, **provenance)


@router.post("/cases/{case_id}/selections", status_code=201)
def new_selection(case_id: str, body: SelectionRequest, request: Request, conn: Conn, who: Writer) -> Selection:
    """Record how subjects were chosen. Nothing is queried and no run is created."""
    load_in_scope(conn, who, "case", case_id, action="selection.create")
    try:
        record = _build(conn, request, who, case_id, body)
    except (SelectionError, RosterUnavailable) as e:
        raise _fail(e) from None
    sel = save(conn, case_id, record, who.user_id)
    audit(conn, who.user_id, "selection.create", "selection", sel.selection_id, record.method.value)
    return sel


@router.get("/selections")
def selections(conn: Conn, who: Reader) -> list[Selection]:
    """Selections of every case the caller is a member of, newest first (including external drafts)."""
    return list_for_user(conn, who.user_id)


@router.get("/cases/{case_id}/selections")
def case_selections(case_id: str, conn: Conn, who: Reader) -> list[Selection]:
    load_in_scope(conn, who, "case", case_id)
    return list_for_user(conn, who.user_id, case_id)


@router.get("/selections/{selection_id}")
def selection(selection_id: str, conn: Conn, who: Reader) -> Selection:
    return to_selection(load_in_scope(conn, who, "selection", selection_id))


@router.post("/selections/{selection_id}/scope", status_code=201)
def scope_for_selection(selection_id: str, body: ScopeForSelection, conn: Conn, who: Writer) -> Scope:
    """Request a scope naming exactly the selected subjects. A different principal approves it (05A)."""
    sel = to_selection(load_in_scope(conn, who, "selection", selection_id, action="scope.request"))
    if sel.status == "launched":
        raise ApiError(409, "selection_launched", "the selection already launched a run")
    if not sel.subject_ids:
        raise ApiError(422, "selection_empty", "the selection has no subjects")
    scope = request_scope(conn, sel.case_id, ScopeRequest(subject_ids=sel.subject_ids, **body.model_dump()),
                          who.user_id)
    conn.execute("UPDATE selections SET scope_id = ? WHERE id = ?", (scope.scope_id, selection_id))
    audit(conn, who.user_id, "scope.request", "scope", scope.scope_id, "created")
    return scope


class SelectionEstimateRequest(Contract):
    scope_id: str | None = None  # default: the scope requested for the selection
    source_ids: tuple[str, ...] = Field(min_length=1, max_length=100)
    interval: Interval
    budgets: Budgets = Budgets()


class SelectionEstimate(Contract):
    """Per-source read-only estimates (21B); None is unknown, never zero, and is never summed across sources."""

    selection_id: str
    interval: Interval
    windows: int  # UTC day windows per source (computed from the interval)
    sources: tuple[planning.SourceEstimate, ...]


@router.post("/selections/{selection_id}/estimate")
def estimate_selection(selection_id: str, body: SelectionEstimateRequest, request: Request, conn: Conn,
                       who: Writer) -> SelectionEstimate:
    """Read-only estimate of a selection's launch, gated like the launch (membership 404, approved scope covering
    every subject, source and the interval 403, usable sources 424). No job is created."""
    row = load_in_scope(conn, who, "selection", selection_id, action="investigation.estimate")
    sel = to_selection(row)
    if not sel.subject_ids:
        raise ApiError(422, "selection_empty", "the selection has no subjects")
    scope_id = body.scope_id or sel.scope_id
    if scope_id is None:
        raise ApiError(422, "scope_required", "request and approve a scope for the selection first")
    planning.gate(conn, who, case_id=sel.case_id, scope_id=scope_id, subject_ids=sel.subject_ids,
                  source_ids=body.source_ids, interval=body.interval, action="investigation.estimate")
    configs = [_source(conn, request, sid) for sid in dict.fromkeys(body.source_ids)]
    estimates = tuple(planning.estimate_source(conn, request.app.state, who, cfg, sel.subject_ids, body.interval,
                                               body.budgets) for cfg in configs)
    windows = estimates[0].windows if estimates else 0
    return SelectionEstimate(selection_id=selection_id, interval=body.interval, windows=windows, sources=estimates)


@router.post("/selections/{selection_id}/launch", status_code=201)
def launch_selection(selection_id: str, body: SelectionLaunch, request: Request, response: Response, conn: Conn,
                     who: Writer, idempotency_key: Annotated[str | None, Header(max_length=200)] = None
                     ) -> Investigation:
    """Queue one planned run (investigation.planned) over the selected subjects. No source is contacted here."""
    if not idempotency_key:
        raise ApiError(400, "idempotency_key_required", "Idempotency-Key header is required")
    serialize(conn)  # replay check and insert as one unit (concurrent identical requests replay)
    row = load_in_scope(conn, who, "selection", selection_id, action="job.create")
    sel = to_selection(row)
    if row["job_id"]:
        if row["launch_key"] == idempotency_key and get_job(conn, row["job_id"])["created_by"] == who.user_id:
            response.status_code = 200
            return to_investigation(get_job(conn, row["job_id"]))
        raise ApiError(409, "selection_launched", "the selection already launched a run")
    if not sel.subject_ids:
        raise ApiError(422, "selection_empty", "the selection has no subjects")
    scope_id = body.scope_id or sel.scope_id
    if scope_id is None:
        raise ApiError(422, "scope_required", "request and approve a scope for the selection first")
    try:
        check_scope(conn, scope_id, case_id=sel.case_id, subject_ids=sel.subject_ids, source_ids=body.source_ids,
                    interval=body.interval)
    except ScopeDenied as e:
        raise _deny(conn, who, "job.create", scope_id, e.code) from None
    for source_id in body.source_ids:
        _source(conn, request, source_id)
    plan = RunPlan(run_id=server_run_id(who.user_id, idempotency_key), purpose=body.reason, actor=who.username,
                   scope_ref=scope_id, subject_ids=sel.subject_ids, interval=body.interval,
                   source_ids=tuple(dict.fromkeys(body.source_ids)),
                   modules=launch_modules(conn, request, who.user_id, idempotency_key),
                   analysis_mode=body.analysis_mode, budgets=body.budgets, test=body.test)
    try:
        job, created = create_job(conn, sel.case_id, plan, who.user_id, idempotency_key, kind=PLANNED)
    except IdempotencyConflict:
        raise ApiError(409, "idempotency_conflict", "Idempotency-Key was used for a different request") from None
    if not created:
        raise ApiError(409, "idempotency_conflict", "Idempotency-Key was used for a different request")
    if conn.execute("UPDATE selections SET job_id = ?, launch_key = ? WHERE id = ? AND job_id IS NULL",
                    (job["id"], idempotency_key, selection_id)).rowcount != 1:
        raise ApiError(409, "selection_launched", "the selection already launched a run")
    set_state(conn, job["id"], JobState.estimated)
    job = set_state(conn, job["id"], JobState.queued, "test run" if body.test else None)
    audit(conn, who.user_id, "job.create", "job", job["id"], "queued")
    return to_investigation(job)


# External alerts -------------------------------------------------------------------------------------------

async def _bounded_body(request: Request) -> bytes:
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > MAX_EXTERNAL_BODY):
        raise ApiError(413, "payload_too_large", "the alert payload is too large")
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_EXTERNAL_BODY:
            raise ApiError(413, "payload_too_large", "the alert payload is too large")
    return bytes(body)


def _record_external(request: Request, integration_id: str, integration, alert: ExternalAlert
                     ) -> tuple[Selection, bool]:
    actor = f"integration:{integration_id}"
    with request.app.state.db.transaction() as conn:
        existing = find_external(conn, integration_id, alert.alert_id)
        if existing is not None:
            audit(conn, actor, "selection.external", "selection", existing.selection_id, "duplicate")
            return existing, False
        if conn.execute("SELECT 1 FROM cases WHERE id = ?", (integration.case_id,)).fetchone() is None:
            raise ApiError(503, "integration_unavailable", "the integration is not usable")
        if len(set(alert.subject_ids)) > integration.max_subjects:
            raise ApiError(422, "too_many_subjects", "the alert names more subjects than the integration allows")
        record = from_list([(s, None) for s in alert.subject_ids], method=Method.external_alert, origin="external",
                           external=ExternalRef(integration_id=integration_id, alert_id=alert.alert_id,
                                                time_hint=alert.time_hint))
        try:
            sel = save(conn, integration.case_id, record, None)
        except sqlite3.IntegrityError:  # the same alert recorded concurrently
            conn.rollback()
            return find_external(conn, integration_id, alert.alert_id), False
        audit(conn, actor, "selection.external", "selection", sel.selection_id, "draft")
        return sel, True


@router.post("/selections/external", status_code=201, responses={401: {"model": ErrorEnvelope}})
async def external_alert(request: Request, response: Response,
                         x_argus_integration: Annotated[str | None, Header(max_length=64)] = None,
                         x_argus_token: Annotated[str | None, Header(max_length=512)] = None) -> ExternalReceipt:
    """Record an authenticated external alert as a draft selection (review required; never launched here).
    A repeated alert id from the same integration returns the same selection and creates nothing."""
    settings = request.app.state.settings
    integration = await run_in_threadpool(authenticate, settings, x_argus_integration, x_argus_token)
    if integration is None:
        raise ApiError(401, "external_auth_failed", "integration authentication failed")
    raw = await _bounded_body(request)
    try:
        alert = ExternalAlert.model_validate_json(raw)
    except ValueError:
        raise ApiError(422, "validation_error", "the alert payload failed validation") from None
    sel, created = await run_in_threadpool(_record_external, request, x_argus_integration, integration, alert)
    if not created:
        response.status_code = 200
    return ExternalReceipt(selection_id=sel.selection_id, status=sel.status, duplicate=not created)

