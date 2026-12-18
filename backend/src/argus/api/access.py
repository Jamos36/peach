"""Setup, login, user administration, cases and source configuration."""

import sqlite3
from datetime import timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import Field

from argus.auth import (
    SESSION_COOKIE,
    Conn,
    CurrentPrincipal,
    Principal,
    authenticate,
    create_session,
    create_user,
    end_session,
    is_configured,
    request_token,
    require,
)
from argus.cases import create_case, list_cases
from argus.contracts import Contract, ErrorEnvelope, UtcDatetime
from argus.db import SourceConfig, audit, list_sources, save_source

from .errors import ApiError

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})

Username = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")]
NewPassword = Annotated[str, Field(min_length=12, max_length=256)]
Role = Literal["admin", "analyst", "alert_reviewer", "approver"]


class SetupStatus(Contract):
    configured: bool


class NewAdmin(Contract):
    username: Username
    password: NewPassword


class NewUser(NewAdmin):
    roles: tuple[Role, ...] = Field(min_length=1)


class Login(Contract):
    username: str = Field(max_length=64)
    password: str = Field(max_length=256)


class UserView(Contract):
    user_id: str
    username: str
    roles: tuple[str, ...]


class LoginResult(Contract):
    token: str
    user: UserView


class NewCase(Contract):
    title: str = Field(min_length=1, max_length=200)


class CaseView(Contract):
    case_id: str
    title: str
    owner_id: str
    created_at: UtcDatetime


def _user(conn: sqlite3.Connection, user_id: str) -> UserView:
    row = conn.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
    roles = [r[0] for r in conn.execute("SELECT role FROM user_roles WHERE user_id = ? ORDER BY role", (user_id,))]
    return UserView(user_id=user_id, username=row[0], roles=tuple(roles))


# Setup (reachable while unconfigured) ----------------------------------------------------------------------

@router.get("/setup/status")
def setup_status(conn: Conn) -> SetupStatus:
    return SetupStatus(configured=is_configured(conn))


@router.post("/setup/admin", status_code=201)
def setup_admin(body: NewAdmin, request: Request, conn: Conn) -> UserView:
    """Create the first local admin. Local operator only; refused once any admin exists."""
    if request.client is None or request.client.host not in request.app.state.settings.setup_clients:
        raise ApiError(403, "setup_local_only", "setup is accepted only from the local operator")
    conn.execute("BEGIN IMMEDIATE")  # serialize concurrent first-admin attempts
    if is_configured(conn):
        audit(conn, "anonymous", "setup.admin", None, None, "refused")
        conn.commit()
        raise ApiError(409, "already_configured", "deployment is already configured")
    user_id = create_user(conn, body.username, body.password, {"admin"})
    audit(conn, user_id, "setup.admin", "user", user_id, "created")
    request.app.state.configured = True
    return _user(conn, user_id)


# Sessions --------------------------------------------------------------------------------------------------

@router.post("/auth/login")
def login(body: Login, request: Request, response: Response, conn: Conn) -> LoginResult:
    user_id = authenticate(conn, body.username, body.password)
    if user_id is None:
        audit(conn, "anonymous", "login", None, None, "denied")
        conn.commit()
        raise ApiError(401, "invalid_credentials", "invalid username or password")
    settings = request.app.state.settings
    token = create_session(conn, user_id, timedelta(seconds=settings.session_ttl_seconds))
    audit(conn, user_id, "login", "user", user_id, "granted")
    response.set_cookie(SESSION_COOKIE, token, max_age=settings.session_ttl_seconds, httponly=True,
                        samesite="strict", secure=settings.session_cookie_secure)
    return LoginResult(token=token, user=_user(conn, user_id))


@router.post("/auth/logout", status_code=204)
def logout(request: Request, response: Response, conn: Conn) -> None:
    if token := request_token(request):
        end_session(conn, token)
    response.delete_cookie(SESSION_COOKIE)


@router.get("/auth/me")
def me(who: CurrentPrincipal, conn: Conn) -> UserView:
    return _user(conn, who.user_id)


@router.post("/admin/users", status_code=201)
def add_user(body: NewUser, conn: Conn, who: Annotated[Principal, Depends(require("admin.users"))]) -> UserView:
    try:
        user_id = create_user(conn, body.username, body.password, set(body.roles))
    except sqlite3.IntegrityError:
        raise ApiError(409, "username_taken", "username already exists") from None
    audit(conn, who.user_id, "user.create", "user", user_id, "created")
    return _user(conn, user_id)


# Cases (membership management arrives with 17A) ------------------------------------------------------------

@router.post("/cases", status_code=201)
def new_case(body: NewCase, conn: Conn, who: Annotated[Principal, Depends(require("cases.write"))]) -> CaseView:
    case_id = create_case(conn, body.title, who.user_id)
    audit(conn, who.user_id, "case.create", "case", case_id, "created")
    return next(c for c in my_cases(conn, who) if c.case_id == case_id)


@router.get("/cases")
def my_cases(conn: Conn, who: Annotated[Principal, Depends(require("cases.read"))]) -> list[CaseView]:
    return [CaseView(case_id=r["id"], title=r["title"], owner_id=r["owner_id"], created_at=r["created_at"])
            for r in list_cases(conn, who.user_id)]


# Sources: read-only attestation and secret references only -----------------------------------------------

@router.get("/sources")
def sources(conn: Conn, _: Annotated[Principal, Depends(require("admin.sources"))]) -> list[SourceConfig]:
    return list_sources(conn)


@router.put("/sources/{source_id}")
def put_source(source_id: str, body: SourceConfig, conn: Conn,
               who: Annotated[Principal, Depends(require("admin.sources"))]) -> SourceConfig:
    if body.id != source_id:
        raise ApiError(422, "id_mismatch", "body id must match path")
    save_source(conn, body)
    audit(conn, who.user_id, "source.save", "source", source_id, "saved")
    return body
