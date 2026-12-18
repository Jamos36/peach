"""Investigations (jobs) and case-scoped evidence and export lookups. Every direct-ID lookup goes through
`load_in_scope`, so non-members get the same 404 as a missing object and the refusal is audited."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Response
from pydantic import Field

from argus.auth import Conn, Principal, load_in_scope, require
from argus.contracts import Contract, ErrorEnvelope, IllegalTransition, JobState, RunPlan
from argus.db import audit
from argus.jobs import (
    IdempotencyConflict,
    Investigation,
    create_job,
    list_jobs_for_user,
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
    """Create a draft job. Repeating the Idempotency-Key with the same body returns the same job."""
    if not idempotency_key:
        raise ApiError(400, "idempotency_key_required", "Idempotency-Key header is required")
    if body.plan.actor != who.username:
        raise ApiError(422, "actor_mismatch", "plan actor must be the authenticated user")
    load_in_scope(conn, who, "case", body.case_id, action="job.create")
    try:
        row, created = create_job(conn, body.case_id, body.plan, who.user_id, idempotency_key)
    except IdempotencyConflict:
        raise ApiError(409, "idempotency_conflict", "Idempotency-Key was used for a different request") from None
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
def move(job_id: str, body: TransitionRequest, conn: Conn, who: Writer) -> Investigation:
    load_in_scope(conn, who, "job", job_id, action="transition")
    try:
        row = set_state(conn, job_id, body.target, body.reason)
    except IllegalTransition:
        raise ApiError(409, "illegal_transition", "transition not allowed from the current state") from None
    audit(conn, who.user_id, f"job.{body.target}", "job", job_id, "granted")
    return to_investigation(row)


@router.get("/evidence/{evidence_id}")
def evidence(evidence_id: str, conn: Conn, who: Annotated[Principal, Depends(require("evidence.read"))]) -> None:
    load_in_scope(conn, who, "evidence", evidence_id)
    raise ApiError(501, "not_implemented", "evidence retrieval is not implemented yet")


@router.get("/exports/{export_id}")
def export(export_id: str, conn: Conn, who: Annotated[Principal, Depends(require("exports.read"))]) -> None:
    load_in_scope(conn, who, "export", export_id)
    raise ApiError(501, "not_implemented", "export retrieval is not implemented yet")
