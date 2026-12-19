"""Setup, login, user administration, cases and source configuration."""

import math
import sqlite3
from datetime import timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import Field

from argus.auth import (
    SESSION_COOKIE,
    Conn,
    CurrentPrincipal,
    Principal,
    RoleConflict,
    authenticate,
    check_roles,
    clear_login_failures,
    create_session,
    create_user,
    end_session,
    is_configured,
    is_disabled,
    login_wait,
    record_login_failure,
    request_token,
    require,
    revoke_sessions,
    set_password,
    setup_token_matches,
    setup_token_path,
)
from argus.cases import create_case, list_cases
from argus.contracts import Contract, ErrorEnvelope, UtcDatetime
from argus.db import SourceConfig, audit, list_sources, now_utc, save_source, ts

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
    permissions: tuple[str, ...] = ()  # of the roles, sorted; the interface hides what a role cannot use (21B)
    must_change_password: bool = False  # after an admin reset: only /auth/password is usable until changed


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
    row = conn.execute("SELECT username, must_change_password FROM users WHERE id = ?", (user_id,)).fetchone()
    roles = [r[0] for r in conn.execute("SELECT role FROM user_roles WHERE user_id = ? ORDER BY role", (user_id,))]
    perms = [r[0] for r in conn.execute(
        "SELECT DISTINCT rp.permission FROM user_roles ur JOIN role_permissions rp ON rp.role = ur.role "
        "WHERE ur.user_id = ? ORDER BY rp.permission", (user_id,))]
    return UserView(user_id=user_id, username=row[0], roles=tuple(roles), permissions=tuple(perms),
                    must_change_password=bool(row[1]))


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
    if user_id is None or is_disabled(conn, user_id):
        # A disabled account gets the same answer as a wrong password: the account state is not revealed.
        record_login_failure(conn, body.username, client, settings)
        audit(conn, "anonymous", "login", None, None, "denied" if user_id is None else "disabled")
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


class PasswordChange(Contract):
    current_password: str = Field(max_length=256)
    new_password: NewPassword


@router.post("/auth/password")
def change_password(body: PasswordChange, request: Request, who: CurrentPrincipal, conn: Conn) -> UserView:
    """The signed-in user's own password (required after an admin reset). Other sessions of the account end."""
    row = conn.execute("SELECT username FROM users WHERE id = ?", (who.user_id,)).fetchone()
    slots = request.app.state.login_slots
    if not slots.acquire(timeout=_SLOT_WAIT_SECONDS):
        raise _throttled(1)
    try:
        ok = authenticate(conn, row[0], body.current_password) == who.user_id
    finally:
        slots.release()
    if not ok or body.new_password == body.current_password:
        audit(conn, who.user_id, "user.password_change", "user", who.user_id, "denied")
        conn.commit()
        if not ok:
            raise ApiError(403, "invalid_credentials", "the current password does not match")
        raise ApiError(422, "password_unchanged", "the new password must differ from the current one")
    set_password(conn, who.user_id, body.new_password, must_change=False)
    revoke_sessions(conn, who.user_id, keep_token=request_token(request))
    audit(conn, who.user_id, "user.password_change", "user", who.user_id, "changed")
    return _user(conn, who.user_id)


# User administration (21B; D-013 role rules) -----------------------------------------------------------------

UsersAdmin = Annotated[Principal, Depends(require("admin.users"))]
_ROLE_CONFLICT = "an approver holds no other role, and admin and analyst are separate accounts"


class AccountView(Contract):
    """An account for administration. Never a password hash or session token."""

    user_id: str
    username: str
    roles: tuple[str, ...]
    created_at: UtcDatetime
    disabled: bool
    disabled_at: UtcDatetime | None = None
    must_change_password: bool
    active_sessions: int


class RolesUpdate(Contract):
    roles: tuple[Role, ...] = Field(min_length=1)


class PasswordReset(Contract):
    password: NewPassword  # one-time: the user must change it at the next sign-in


class Revoked(Contract):
    revoked: int


def _accounts(conn: sqlite3.Connection, user_id: str | None = None) -> list[AccountView]:
    rows = conn.execute(
        "SELECT u.id, u.username, u.created_at, u.disabled_at, u.must_change_password, "
        "(SELECT group_concat(role, ',') FROM user_roles WHERE user_id = u.id), "
        "(SELECT count(*) FROM sessions s WHERE s.user_id = u.id AND s.expires_at > ?) "
        "FROM users u WHERE ? IS NULL OR u.id = ? ORDER BY u.username", (ts(now_utc()), user_id, user_id)).fetchall()
    return [AccountView(user_id=r[0], username=r[1], created_at=r[2], disabled=r[3] is not None, disabled_at=r[3],
                        must_change_password=bool(r[4]), roles=tuple(sorted(r[5].split(","))) if r[5] else (),
                        active_sessions=r[6]) for r in rows]


def _account(conn: sqlite3.Connection, user_id: str) -> AccountView:
    found = _accounts(conn, user_id)
    if not found:
        raise ApiError(404, "not_found", "not found")
    return found[0]


def _other_active_admins(conn: sqlite3.Connection, user_id: str) -> int:
    return conn.execute("SELECT count(*) FROM users u JOIN user_roles r ON r.user_id = u.id AND r.role = 'admin' "
                        "WHERE u.id != ? AND u.disabled_at IS NULL", (user_id,)).fetchone()[0]


def _refuse(conn: sqlite3.Connection, who: Principal, action: str, user_id: str, status: int, code: str,
            message: str) -> ApiError:
    audit(conn, who.user_id, action, "user", user_id, "denied")
    conn.commit()
    return ApiError(status, code, message)


@router.post("/admin/users", status_code=201)
def add_user(body: NewUser, conn: Conn, who: UsersAdmin) -> UserView:
    try:
        user_id = create_user(conn, body.username, body.password, set(body.roles), must_change_password=True)
    except sqlite3.IntegrityError:
        raise ApiError(409, "username_taken", "username already exists") from None
    except RoleConflict:
        raise ApiError(422, "role_conflict", _ROLE_CONFLICT) from None
    audit(conn, who.user_id, "user.create", "user", user_id, "created")
    return _user(conn, user_id)


@router.get("/admin/users")
def list_users(conn: Conn, _: UsersAdmin) -> list[AccountView]:
    return _accounts(conn)


@router.put("/admin/users/{user_id}/roles")
def put_roles(user_id: str, body: RolesUpdate, conn: Conn, who: UsersAdmin) -> AccountView:
    """Replace the account's roles (D-013 combinations). Effective on the account's next request."""
    current = _account(conn, user_id)
    roles = set(body.roles)
    try:
        check_roles(roles)
    except RoleConflict:
        raise _refuse(conn, who, "user.roles", user_id, 422, "role_conflict", _ROLE_CONFLICT) from None
    if "admin" in current.roles and "admin" not in roles and not _other_active_admins(conn, user_id):
        raise _refuse(conn, who, "user.roles", user_id, 409, "last_admin", "the last active admin keeps the role")
    conn.execute("DELETE FROM user_roles WHERE user_id = ?", (user_id,))
    conn.executemany("INSERT INTO user_roles (user_id, role) VALUES (?, ?)", [(user_id, r) for r in sorted(roles)])
    audit(conn, who.user_id, "user.roles", "user", user_id, "changed")
    return _account(conn, user_id)


@router.post("/admin/users/{user_id}/password")
def reset_password(user_id: str, body: PasswordReset, conn: Conn, who: UsersAdmin) -> AccountView:
    """Set a one-time password: the account's sessions end and it must choose its own at the next sign-in. The
    admin hands the one-time password over out of band; it is never stored or logged in clear."""
    _account(conn, user_id)
    set_password(conn, user_id, body.password, must_change=True)
    revoke_sessions(conn, user_id)
    audit(conn, who.user_id, "user.password_reset", "user", user_id, "reset")
    return _account(conn, user_id)


@router.post("/admin/users/{user_id}/disable")
def disable_user(user_id: str, conn: Conn, who: UsersAdmin) -> AccountView:
    """Sign-in refused and every session ended at once. Data and case ownership are kept."""
    current = _account(conn, user_id)
    if user_id == who.user_id:
        raise _refuse(conn, who, "user.disable", user_id, 409, "cannot_disable_self",
                      "an admin cannot disable its own account")
    if "admin" in current.roles and not _other_active_admins(conn, user_id):
        raise _refuse(conn, who, "user.disable", user_id, 409, "last_admin", "the last active admin stays enabled")
    if not current.disabled:
        conn.execute("UPDATE users SET disabled_at = ? WHERE id = ?", (ts(now_utc()), user_id))
    revoke_sessions(conn, user_id)
    audit(conn, who.user_id, "user.disable", "user", user_id, "disabled")
    return _account(conn, user_id)


@router.post("/admin/users/{user_id}/enable")
def enable_user(user_id: str, conn: Conn, who: UsersAdmin) -> AccountView:
    _account(conn, user_id)
    conn.execute("UPDATE users SET disabled_at = NULL WHERE id = ?", (user_id,))
    audit(conn, who.user_id, "user.enable", "user", user_id, "enabled")
    return _account(conn, user_id)


@router.post("/admin/users/{user_id}/sessions/revoke")
def revoke_user_sessions(user_id: str, conn: Conn, who: UsersAdmin) -> Revoked:
    """End every session of the account now (including the caller's own, when it is the caller)."""
    _account(conn, user_id)
    n = revoke_sessions(conn, user_id)
    audit(conn, who.user_id, "user.sessions_revoke", "user", user_id, "revoked")
    return Revoked(revoked=n)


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


# User names (browser e2e finding) ---------------------------------------------------------------------------

# Roles whose pages show who authored, approved or requested something (rule revisions and approvals, pending
# scopes, rollout) by account id. Names only; nothing else about an account.
NAME_READERS = frozenset({"rules.read", "rules.pause", "scopes.approve", "admin.users"})


class UserNames(Contract):
    names: dict[str, str]  # user id -> username, for the requested ids that exist


@router.get("/users/names")
def user_names(conn: Conn, who: CurrentPrincipal,
               ids: Annotated[tuple[str, ...], Query(alias="id", max_length=100)] = ()) -> UserNames:
    if not NAME_READERS & set(who.permissions):
        raise ApiError(403, "forbidden", "permission required", {"permission": sorted(NAME_READERS)})
    wanted = tuple(set(ids))
    if not wanted:
        return UserNames(names={})
    rows = conn.execute(f"SELECT id, username FROM users WHERE id IN ({','.join('?' * len(wanted))})", wanted).fetchall()
    return UserNames(names={r[0]: r[1] for r in rows})
