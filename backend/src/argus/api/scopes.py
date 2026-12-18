"""Approved scopes per case (05A): request (case member), approve (a different principal holding scopes.approve)
and list. Approvers act on scopes they did not request and need not be case members; they see the request
metadata only (opaque ids, interval, purpose), never records."""

from typing import Annotated

from fastapi import APIRouter, Depends

from argus.auth import Conn, Principal, load_in_scope, require
from argus.cases.scopes import (
    Scope,
    ScopeDenied,
    ScopeRequest,
    approve_scope,
    get_scope,
    list_scopes,
    request_scope,
)
from argus.contracts import ErrorEnvelope
from argus.db import audit

from .errors import ApiError

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})

Requester = Annotated[Principal, Depends(require("investigations.write"))]
Approver = Annotated[Principal, Depends(require("scopes.approve"))]


@router.post("/cases/{case_id}/scopes", status_code=201)
def new_scope(case_id: str, body: ScopeRequest, conn: Conn, who: Requester) -> Scope:
    load_in_scope(conn, who, "case", case_id, action="scope.request")
    scope = request_scope(conn, case_id, body, who.user_id)
    audit(conn, who.user_id, "scope.request", "scope", scope.scope_id, "created")
    return scope


@router.get("/cases/{case_id}/scopes")
def case_scopes(case_id: str, conn: Conn, who: Annotated[Principal, Depends(require("cases.read"))]) -> list[Scope]:
    load_in_scope(conn, who, "case", case_id)
    return list_scopes(conn, case_id)


@router.get("/scopes/pending")
def pending_scopes(conn: Conn, who: Approver) -> list[Scope]:
    """Scopes awaiting approval that this approver did not request."""
    rows = conn.execute("SELECT id FROM scopes WHERE approved_by IS NULL AND requested_by <> ? "
                        "ORDER BY requested_at, id", (who.user_id,)).fetchall()
    return [s for s in (get_scope(conn, r[0]) for r in rows) if s.status == "pending"]


@router.post("/cases/{case_id}/scopes/{scope_id}/approve")
def approve(case_id: str, scope_id: str, conn: Conn, who: Approver) -> Scope:
    scope = get_scope(conn, scope_id)
    if scope is None or scope.case_id != case_id:
        audit(conn, who.user_id, "scope.approve", "scope", scope_id, "missing")
        conn.commit()
        raise ApiError(404, "not_found", "not found")
    try:
        scope = approve_scope(conn, scope_id, who.user_id)
    except ScopeDenied as e:
        audit(conn, who.user_id, "scope.approve", "scope", scope_id, e.code)
        conn.commit()
        status = 403 if e.code == "self_approval" else 409
        raise ApiError(status, e.code, "scope cannot be approved by this principal or in its current state") from None
    audit(conn, who.user_id, "scope.approve", "scope", scope_id, "approved")
    return scope
