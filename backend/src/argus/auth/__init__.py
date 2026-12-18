"""Local accounts, sessions, permissions and case scope checks.

Route usage:
    conn: Conn                                       # request-scoped transaction
    who: Principal = Depends(require("evidence.read"))
    row = load_in_scope(conn, who, "evidence", evidence_id)   # 404 + audit unless a case member
"""

import hashlib
import hmac
import secrets
import sqlite3
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import Depends, Request

from argus.api.errors import ApiError
from argus.cases import is_member
from argus.db import Database, audit, now_utc, ts

ROLES = frozenset({"admin", "analyst", "alert_reviewer", "approver"})
SESSION_COOKIE = "argus_session"
_SCRYPT = {"n": 2**14, "r": 8, "p": 1}

# Case-bound object kinds: table holding the object and its case_id column.
SCOPED_TABLES = {"job": "jobs", "evidence": "retained_evidence", "export": "exports", "finding": "findings",
                 "case": "cases", "scope": "scopes"}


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
                now: datetime | None = None) -> str:
    if not roles or not set(roles) <= ROLES:
        raise ValueError("unknown role")
    user_id = f"user-{uuid.uuid4().hex}"
    conn.execute("INSERT INTO users (id, username, password_hash, created_at) VALUES (?, ?, ?, ?)",
                 (user_id, username, hash_password(password), ts(now or now_utc())))
    conn.executemany("INSERT INTO user_roles (user_id, role) VALUES (?, ?)", [(user_id, r) for r in sorted(roles)])
    return user_id


def authenticate(conn: sqlite3.Connection, username: str, password: str) -> str | None:
    row = conn.execute("SELECT id, password_hash FROM users WHERE username = ?", (username,)).fetchone()
    ok = verify_password(password, row["password_hash"] if row else _DUMMY_HASH)
    return row["id"] if row and ok else None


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


def principal_for_token(conn: sqlite3.Connection, token: str, now: datetime | None = None) -> Principal | None:
    row = conn.execute("SELECT u.id, u.username FROM sessions s JOIN users u ON u.id = s.user_id "
                       "WHERE s.token_hash = ? AND s.expires_at > ?",
                       (_token_hash(token), ts(now or now_utc()))).fetchone()
    if not row:
        return None
    grants = conn.execute("SELECT ur.role, rp.permission FROM user_roles ur "
                          "LEFT JOIN role_permissions rp ON rp.role = ur.role WHERE ur.user_id = ?",
                          (row["id"],)).fetchall()
    return Principal(row["id"], row["username"], frozenset(g[0] for g in grants),
                     frozenset(g[1] for g in grants if g[1]))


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


def current_principal(request: Request, conn: Conn) -> Principal:
    token = request_token(request)
    principal = principal_for_token(conn, token) if token else None
    if principal is None:
        raise ApiError(401, "unauthenticated", "authentication required")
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
