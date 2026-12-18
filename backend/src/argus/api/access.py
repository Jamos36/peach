"""Setup, login, user administration, cases and source configuration."""

import math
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
    RoleConflict,
    authenticate,
    clear_login_failures,
    create_session,
    create_user,
    end_session,
    is_configured,
    login_wait,
    record_login_failure,
    request_token,
    require,
    setup_token_matches,
    setup_token_path,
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


class SetupAdmin(NewAdmin):
    # One-time token the server wrote to <state_dir>/setup-token on unconfigured startup.
    setup_token: str = Field(min_length=1, max_length=200)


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
    outcome: str = "open"  # 17A: open or a closed_* outcome
    outcome_at: UtcDatetime | None = None


def _user(conn: sqlite3.Connection, user_id: str) -> UserView:
    row = conn.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
    roles = [r[0] for r in conn.execute("SELECT role FROM user_roles WHERE user_id = ? ORDER BY role", (user_id,))]
    return UserView(user_id=user_id, username=row[0], roles=tuple(roles))


# Setup (reachable while unconfigured) ----------------------------------------------------------------------

@router.get("/setup/status")
def setup_status(conn: Conn) -> SetupStatus:
    return SetupStatus(configured=is_configured(conn))


@router.post("/setup/admin", status_code=201)
def setup_admin(body: SetupAdmin, request: Request, conn: Conn) -> UserView:
    """Create the first local admin. Local operator only, with the one-time setup token from the server's state
    directory; refused once any admin exists."""
    settings = request.app.state.settings
    if request.client is None or request.client.host not in settings.setup_clients:
        raise ApiError(403, "setup_local_only", "setup is accepted only from the local operator")
    conn.execute("BEGIN IMMEDIATE")  # serialize concurrent first-admin attempts
    if is_configured(conn):
        audit(conn, "anonymous", "setup.admin", None, None, "refused")
        conn.commit()
        raise ApiError(409, "already_configured", "deployment is already configured")
    if not setup_token_matches(settings, body.setup_token):
        audit(conn, "anonymous", "setup.admin", None, None, "token_invalid")
        conn.commit()
        raise ApiError(403, "setup_token_invalid", "the setup token does not match the server's setup-token file")
    user_id = create_user(conn, body.username, body.password, {"admin"})
    audit(conn, user_id, "setup.admin", "user", user_id, "created")
    setup_token_path(settings).unlink(missing_ok=True)
    request.app.state.configured = True
    return _user(conn, user_id)


# Sessions --------------------------------------------------------------------------------------------------

# Seconds a login waits for a password-verification slot before it is refused as throttled.
_SLOT_WAIT_SECONDS = 5


def _throttled(seconds: float) -> ApiError:
    # One answer for every refusal before verification: it says nothing about the account.
    return ApiError(429, "login_throttled", "too many sign-in attempts; try again later",
                    headers={"Retry-After": str(max(1, math.ceil(seconds)))})


@router.post("/auth/login", responses={429: {"model": ErrorEnvelope}})
def login(body: Login, request: Request, response: Response, conn: Conn) -> LoginResult:
    """Failed logins count per username and per client address; past the limits both get 429 login_throttled
    with Retry-After, without verifying the password (see Settings.login_*)."""
    settings = request.app.state.settings
    client = request.client.host if request.client else None
    if wait := login_wait(conn, body.username, client):
        audit(conn, "anonymous", "login", None, None, "throttled")
        conn.commit()
        raise _throttled(wait)
    slots = request.app.state.login_slots
    if not slots.acquire(timeout=_SLOT_WAIT_SECONDS):
        raise _throttled(1)
    try:
        user_id = authenticate(conn, body.username, body.password)
    finally:
        slots.release()
    if user_id is None:
        record_login_failure(conn, body.username, client, settings)
        audit(conn, "anonymous", "login", None, None, "denied")
        conn.commit()
        raise ApiError(401, "invalid_credentials", "invalid username or password")
    clear_login_failures(conn, body.username)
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
    except RoleConflict:
        raise ApiError(422, "role_conflict", "an approver holds no other role, and admin and analyst are separate "
                                             "accounts") from None
    audit(conn, who.user_id, "user.create", "user", user_id, "created")
    return _user(conn, user_id)


# Cases (membership, outcome, notes and preservation: cases_routes) -------------------------------------

@router.post("/cases", status_code=201)
def new_case(body: NewCase, conn: Conn, who: Annotated[Principal, Depends(require("cases.write"))]) -> CaseView:
    case_id = create_case(conn, body.title, who.user_id)
    audit(conn, who.user_id, "case.create", "case", case_id, "created")
    return next(c for c in my_cases(conn, who) if c.case_id == case_id)


@router.get("/cases")
def my_cases(conn: Conn, who: Annotated[Principal, Depends(require("cases.read"))]) -> list[CaseView]:
    return [CaseView(case_id=r["id"], title=r["title"], owner_id=r["owner_id"], created_at=r["created_at"],
                     outcome=r["outcome"], outcome_at=r["outcome_at"])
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
