"""Investigations (jobs) and case-scoped evidence and export lookups. Every direct-ID lookup goes through
`load_in_scope`, so non-members get the same 404 as a missing object and the refusal is audited."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Response
from pydantic import Field

from argus.auth import Conn, Principal, load_in_scope, require
from argus.contracts import Contract, ErrorEnvelope, IllegalTransition, JobState, RunPlan, transition
from argus.db import audit
from argus.jobs import (
    WORKER_OWNED,
    IdempotencyConflict,
    Investigation,
    RunIdConflict,
    cancel_job,
    create_job,
    get_job,
    list_jobs_for_user,
    server_run_id,
    set_state,
    to_investigation,
)

from .errors import ApiError

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})

Reader = Annotated[Principal, Depends(require("investigations.read"))]
Writer = Annotated[Principal, Depends(require("investigations.write"))]


class Launch(Contract):
    case_id: str
    plan: RunPlan


class TransitionRequest(Contract):
    target: JobState
    reason: str | None = Field(default=None, max_length=500)


@router.post("/investigations", status_code=201)
def launch(body: Launch, response: Response, conn: Conn, who: Writer,
           idempotency_key: Annotated[str | None, Header(max_length=200)] = None) -> Investigation:
    """Create a draft job. Repeating the Idempotency-Key with the same body returns the same job. The plan's
    run_id is replaced by a server-chosen one (the contract field stays; any client value is ignored)."""
    if not idempotency_key:
        raise ApiError(400, "idempotency_key_required", "Idempotency-Key header is required")
    if body.plan.actor != who.username:
        raise ApiError(422, "actor_mismatch", "plan actor must be the authenticated user")
    load_in_scope(conn, who, "case", body.case_id, action="job.create")
    plan = RunPlan.model_validate({**body.plan.model_dump(), "run_id": server_run_id(who.user_id, idempotency_key)})
    try:
        row, created = create_job(conn, body.case_id, plan, who.user_id, idempotency_key)
    except IdempotencyConflict:
        raise ApiError(409, "idempotency_conflict", "Idempotency-Key was used for a different request") from None
    except RunIdConflict:
        raise ApiError(409, "run_id_conflict", "run_id is already used by another job") from None
    if created:
        audit(conn, who.user_id, "job.create", "job", row["id"], "created")
    else:
        response.status_code = 200
    return to_investigation(row)


@router.get("/investigations")
def investigations(conn: Conn, who: Reader) -> list[Investigation]:
    return [to_investigation(r) for r in list_jobs_for_user(conn, who.user_id)]


@router.get("/investigations/{job_id}")
def investigation(job_id: str, conn: Conn, who: Reader) -> Investigation:
    return to_investigation(load_in_scope(conn, who, "job", job_id))


@router.post("/investigations/{job_id}/transitions")
def move(job_id: str, body: TransitionRequest, response: Response, conn: Conn, who: Writer) -> Investigation:
    """Analyst-driven changes (estimate, queue, resume, pause a queued job). Running and its outcomes belong
    to the worker; target `cancelled` behaves like POST .../cancel."""
    if body.target == JobState.cancelled:
        return cancel(job_id, response, conn, who)
    load_in_scope(conn, who, "job", job_id, action="transition")
    try:
        if body.target in WORKER_OWNED:
            transition(JobState(get_job(conn, job_id)["state"]), body.target)  # illegal_transition first
            raise ApiError(409, "worker_owned_state", "only the worker sets this state")
        if body.target == JobState.paused and get_job(conn, job_id)["state"] == JobState.running:
            raise ApiError(409, "worker_owned_state", "a running job pauses only through the worker")
        row = set_state(conn, job_id, body.target, body.reason)
    except IllegalTransition:
        raise ApiError(409, "illegal_transition", "transition not allowed from the current state") from None
    audit(conn, who.user_id, f"job.{body.target}", "job", job_id, "granted")
    return to_investigation(row)


@router.post("/investigations/{job_id}/cancel", responses={202: {"model": Investigation}})
def cancel(job_id: str, response: Response, conn: Conn, who: Writer) -> Investigation:
    """Cancel a job. Idempotent. A running job answers 202 with cancel_requested until the worker stops it,
    cleans its scratch and releases its lease."""
    load_in_scope(conn, who, "job", job_id, action="job.cancel")
    try:
        row, pending = cancel_job(conn, job_id)
    except IllegalTransition:
        raise ApiError(409, "illegal_transition", "transition not allowed from the current state") from None
    audit(conn, who.user_id, "job.cancel", "job", job_id, "requested" if pending else "granted")
    if pending:
        response.status_code = 202
    return to_investigation(row)


@router.get("/evidence/{evidence_id}")
def evidence(evidence_id: str, conn: Conn, who: Annotated[Principal, Depends(require("evidence.read"))]) -> None:
    load_in_scope(conn, who, "evidence", evidence_id)
    raise ApiError(501, "not_implemented", "evidence retrieval is not implemented yet")


@router.get("/exports/{export_id}")
def export(export_id: str, conn: Conn, who: Annotated[Principal, Depends(require("exports.read"))]) -> None:
    load_in_scope(conn, who, "export", export_id)
    raise ApiError(501, "not_implemented", "export retrieval is not implemented yet")
