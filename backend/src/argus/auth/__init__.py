"""Local accounts, sessions, permissions and case scope checks.

Route usage:
    conn: Conn                                       # request-scoped transaction
    who: Principal = Depends(require("evidence.read"))
    row = load_in_scope(conn, who, "evidence", evidence_id)   # 404 + audit unless a case member
"""

import hashlib
import hmac
import logging
import os
import secrets
import sqlite3
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated

from fastapi import Depends, Request

from argus.api.errors import ApiError
from argus.cases import is_member
from argus.db import Database, audit, now_utc, ts
from argus.settings import Settings

ROLES = frozenset({"admin", "analyst", "alert_reviewer", "approver"})


class RoleConflict(ValueError):
    """Roles that must stay with different people (D-013)."""


def check_roles(roles: set[str] | frozenset[str]) -> None:
    """D-013: an approver holds no other role (no self-approval); admin and analyst are not combined."""
    if not roles or not set(roles) <= ROLES:
        raise ValueError("unknown role")
    if ("approver" in roles and len(roles) > 1) or {"admin", "analyst"} <= set(roles):
        raise RoleConflict("role combination not allowed")
SESSION_COOKIE = "argus_session"
# OWASP's scrypt option N=2^14, r=8, p=5: about 16 MiB per hash (n=2^17 would need 128 MiB each). Stored hashes
# carry their own parameters, so older p=1 hashes still verify.
_SCRYPT = {"n": 2**14, "r": 8, "p": 5}

# Case-bound object kinds: table holding the object and its case_id column.
SCOPED_TABLES = {"job": "jobs", "evidence": "retained_evidence", "export": "exports", "finding": "findings",
                 "case": "cases", "scope": "scopes", "selection": "selections", "alert": "alerts",
                 "preservation": "preservation_requests", "report": "report_versions"}


# Passwords -------------------------------------------------------------------------------------------------

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)
    return f"scrypt${_SCRYPT['n']}${_SCRYPT['r']}${_SCRYPT['p']}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    _, n, r, p, salt, digest = stored.split("$")
    candidate = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p))
    return hmac.compare_digest(candidate.hex(), digest)


_DUMMY_HASH = hash_password(secrets.token_hex(8))  # equalizes timing for unknown usernames


# Users and sessions ----------------------------------------------------------------------------------------

def create_user(conn: sqlite3.Connection, username: str, password: str, roles: set[str] | frozenset[str],
                now: datetime | None = None, must_change_password: bool = False) -> str:
    """must_change_password: the password was chosen by someone else (an admin creating the account) and is
    one-time; the account can only change it until it does (D-021)."""
    check_roles(roles)
    user_id = f"user-{uuid.uuid4().hex}"
    conn.execute("INSERT INTO users (id, username, password_hash, created_at, must_change_password) "
                 "VALUES (?, ?, ?, ?, ?)",
                 (user_id, username, hash_password(password), ts(now or now_utc()), int(must_change_password)))
    conn.executemany("INSERT INTO user_roles (user_id, role) VALUES (?, ?)", [(user_id, r) for r in sorted(roles)])
    return user_id


def authenticate(conn: sqlite3.Connection, username: str, password: str) -> str | None:
    """The user id when the password matches. Disabled accounts authenticate too; callers refuse them
    (`is_disabled`) so a refusal can be audited without revealing the account state to the client."""
    row = conn.execute("SELECT id, password_hash FROM users WHERE username = ?", (username,)).fetchone()
    ok = verify_password(password, row["password_hash"] if row else _DUMMY_HASH)
    return row["id"] if row and ok else None


def is_disabled(conn: sqlite3.Connection, user_id: str) -> bool:
    row = conn.execute("SELECT disabled_at FROM users WHERE id = ?", (user_id,)).fetchone()
    return row is None or row[0] is not None


def set_password(conn: sqlite3.Connection, user_id: str, password: str, must_change: bool) -> None:
    conn.execute("UPDATE users SET password_hash = ?, must_change_password = ? WHERE id = ?",
                 (hash_password(password), int(must_change), user_id))


def revoke_sessions(conn: sqlite3.Connection, user_id: str, keep_token: str | None = None) -> int:
    """End every session of the account (except `keep_token`); effective on the next request. Returns the count."""
    keep = _token_hash(keep_token) if keep_token else ""
    return conn.execute("DELETE FROM sessions WHERE user_id = ? AND token_hash != ?", (user_id, keep)).rowcount


# Login throttling -----------------------------------------------------------------------------------------

def _throttle_keys(username: str, client: str | None) -> tuple[tuple[str, str], ...]:
    """(kind, stored key) pairs. Keys are hashed: a typed username can be a mistyped password."""
    return tuple((kind, hashlib.sha256(f"{kind}:{value}".encode()).hexdigest())
                 for kind, value in (("user", username), ("client", client or "unknown")))


def login_wait(conn: sqlite3.Connection, username: str, client: str | None, now: datetime | None = None) -> float:
    """Seconds until a login for this username from this client may be attempted; 0 when not locked."""
    now = now or now_utc()
    keys = [k for _, k in _throttle_keys(username, client)]
    row = conn.execute("SELECT max(locked_until) FROM login_throttle WHERE key IN (?, ?) AND locked_until > ? "
                       "AND expires_at > ?", (*keys, ts(now), ts(now))).fetchone()
    return (datetime.fromisoformat(row[0]) - now).total_seconds() if row[0] else 0.0


def record_login_failure(conn: sqlite3.Connection, username: str, client: str | None, settings: Settings,
                         now: datetime | None = None) -> None:
    """Count one failure on both keys; at the limit lock for login_lockout_seconds, doubling per further failure."""
    now = now or now_utc()
    limits = {"user": settings.login_max_failures_user, "client": settings.login_max_failures_client}
    for kind, key in _throttle_keys(username, client):
        row = conn.execute("SELECT failures FROM login_throttle WHERE key = ? AND expires_at > ?",
                           (key, ts(now))).fetchone()
        failures = (row[0] if row else 0) + 1
        over = failures - limits[kind]
        lock = None if over < 0 else min(settings.login_lockout_seconds * 2 ** min(over, 64),
                                         settings.login_lockout_max_seconds)
        locked_until = now + timedelta(seconds=lock) if lock is not None else None
        expires = (locked_until or now) + timedelta(seconds=settings.login_lockout_max_seconds)
        conn.execute("INSERT INTO login_throttle (key, failures, locked_until, expires_at) VALUES (?, ?, ?, ?) "
                     "ON CONFLICT (key) DO UPDATE SET failures = excluded.failures, "
                     "locked_until = excluded.locked_until, expires_at = excluded.expires_at",
                     (key, failures, ts(locked_until) if locked_until else None, ts(expires)))


def clear_login_failures(conn: sqlite3.Connection, username: str) -> None:
    """After a successful login. The client counter stays: one valid account must not reset a password spray."""
    conn.execute("DELETE FROM login_throttle WHERE key = ?", (_throttle_keys(username, None)[0][1],))


# First-run setup token ------------------------------------------------------------------------------------

def setup_token_path(settings: Settings) -> Path:
    return settings.state_dir / "setup-token"


def issue_setup_token(settings: Settings) -> None:
    """Write a fresh one-time setup token (0600) for the operator to read on the server; log only its path."""
    path = setup_token_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as f:
        os.fchmod(f.fileno(), 0o600)  # an existing file keeps its mode under O_CREAT
        f.write(secrets.token_urlsafe(32) + "\n")
    logging.getLogger("argus.setup").warning("first-run setup token written to %s", path)


def setup_token_matches(settings: Settings, given: str) -> bool:
    try:
        expected = setup_token_path(settings).read_text(encoding="ascii").strip()
    except OSError:
        return False
    return bool(expected) and hmac.compare_digest(expected.encode(), given.encode())


def is_configured(conn: sqlite3.Connection) -> bool:
    """A deployment is configured once a local admin account exists."""
    return conn.execute("SELECT 1 FROM user_roles WHERE role = 'admin' LIMIT 1").fetchone() is not None


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(conn: sqlite3.Connection, user_id: str, ttl: timedelta, now: datetime | None = None) -> str:
    """Issue an opaque session token. Only its hash is stored."""
    now = now or now_utc()
    token = secrets.token_urlsafe(32)
    conn.execute("INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                 (_token_hash(token), user_id, ts(now), ts(now + ttl)))
    return token


def end_session(conn: sqlite3.Connection, token: str) -> None:
    conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))


@dataclass(frozen=True)
class Principal:
    user_id: str
    username: str
    roles: frozenset[str]
    permissions: frozenset[str]
    must_change_password: bool = False  # after an admin reset: only /auth/me, /auth/password, /auth/logout


def principal_for_token(conn: sqlite3.Connection, token: str, now: datetime | None = None) -> Principal | None:
    row = conn.execute("SELECT u.id, u.username, u.must_change_password FROM sessions s "
                       "JOIN users u ON u.id = s.user_id "
                       "WHERE s.token_hash = ? AND s.expires_at > ? AND u.disabled_at IS NULL",
                       (_token_hash(token), ts(now or now_utc()))).fetchone()
    if row is None:
        return None
    p = _principal(conn, row["id"], row["username"])
    return Principal(p.user_id, p.username, p.roles, p.permissions, bool(row["must_change_password"]))


def principal_for_user(conn: sqlite3.Connection, user_id: str) -> Principal | None:
    """The account's current grants, for acting under another user's authority (a preservation request is read
    under its requester's case access). Never a substitute for request authentication. None for an unknown or
    disabled account: a disabled account holds no authority (D-021)."""
    row = conn.execute("SELECT id, username FROM users WHERE id = ? AND disabled_at IS NULL", (user_id,)).fetchone()
    return _principal(conn, row["id"], row["username"]) if row else None


def _principal(conn: sqlite3.Connection, user_id: str, username: str) -> Principal:
    grants = conn.execute("SELECT ur.role, rp.permission FROM user_roles ur "
                          "LEFT JOIN role_permissions rp ON rp.role = ur.role WHERE ur.user_id = ?",
                          (user_id,)).fetchall()
    return Principal(user_id, username, frozenset(g[0] for g in grants), frozenset(g[1] for g in grants if g[1]))


# FastAPI dependencies --------------------------------------------------------------------------------------

def get_db(request: Request) -> Database:
    return request.app.state.db


def get_conn(request: Request) -> Iterator[sqlite3.Connection]:
    with get_db(request).transaction() as conn:
        yield conn


# scope="function": commit/close before the response is sent, so a follow-up request sees the writes.
Conn = Annotated[sqlite3.Connection, Depends(get_conn, scope="function")]


def request_token(request: Request) -> str | None:
    scheme, _, credentials = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and credentials:
        return credentials.strip()
    return request.cookies.get(SESSION_COOKIE)


# Reachable while the account must change its password (admin reset, 21B).
PASSWORD_CHANGE_PATHS = frozenset({"/api/v1/auth/me", "/api/v1/auth/password", "/api/v1/auth/logout"})


def current_principal(request: Request, conn: Conn) -> Principal:
    token = request_token(request)
    principal = principal_for_token(conn, token) if token else None
    if principal is None:
        raise ApiError(401, "unauthenticated", "authentication required")
    if principal.must_change_password and request.url.path not in PASSWORD_CHANGE_PATHS:
        raise ApiError(403, "password_change_required", "change the one-time password before continuing")
    return principal


CurrentPrincipal = Annotated[Principal, Depends(current_principal)]


def require(permission: str):
    """Dependency returning the principal when it holds `permission`, else 403."""

    def check(principal: CurrentPrincipal) -> Principal:
        if permission not in principal.permissions:
            raise ApiError(403, "forbidden", "permission required", {"permission": permission})
        return principal

    return check


def load_in_scope(conn: sqlite3.Connection, principal: Principal, kind: str, object_id: str,
                  action: str = "read") -> sqlite3.Row:
    """Fetch a case-bound object only if the principal is a member of its case.

    Missing and out-of-scope objects give the same 404 so IDs cannot be probed; every refusal is audited.
    """
    table = SCOPED_TABLES[kind]
    case_col = "id" if kind == "case" else "case_id"
    row = conn.execute(f"SELECT *, {case_col} AS scope_case_id FROM {table} WHERE id = ?", (object_id,)).fetchone()
    if row is None or not is_member(conn, row["scope_case_id"], principal.user_id):
        audit(conn, principal.user_id, action, kind, object_id, "denied" if row else "missing")
        conn.commit()
        raise ApiError(404, "not_found", "not found")
    return row
