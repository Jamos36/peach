"""Approved investigation scopes (05A): which opaque subjects, sources and UTC interval a case may query, and why.

An analyst (case member) requests a scope; a different principal holding `scopes.approve` approves it unchanged.
`check_scope` is the single gate every launch, estimate, run and event lookup passes before any adapter is built:
the scope must exist in the job's case, be approved and unexpired, and cover every requested subject, source and
the whole interval. It never widens anything: a request outside the scope is refused, not clipped.
"""

import json
import sqlite3
import uuid
from datetime import datetime
from typing import Literal

from pydantic import Field, model_validator

from argus.contracts import Contract, Interval, UtcDatetime
from argus.db import now_utc, ts


class ScopeRequest(Contract):
    subject_ids: tuple[str, ...] = Field(min_length=1, max_length=1000)
    source_ids: tuple[str, ...] = Field(min_length=1, max_length=100)
    interval: Interval
    purpose: str = Field(min_length=1, max_length=500)
    valid_until: UtcDatetime

    @model_validator(mode="after")
    def _ids(self) -> "ScopeRequest":
        for v in (*self.subject_ids, *self.source_ids):
            if not (0 < len(v) <= 128) or not all(c.isalnum() or c in "_.:@-" for c in v):
                raise ValueError("ids must be opaque tokens of [A-Za-z0-9_.:@-]")
        return self


class Scope(Contract):
    scope_id: str
    case_id: str
    subject_ids: tuple[str, ...]
    source_ids: tuple[str, ...]
    interval: Interval
    purpose: str
    requested_by: str
    requested_at: UtcDatetime
    valid_until: UtcDatetime
    approved_by: str | None
    approved_at: UtcDatetime | None
    status: Literal["pending", "approved", "expired"]


class ScopeDenied(Exception):
    """The request is outside the approved scope. `code` is a stable machine code; nothing else is reported."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def to_scope(row: sqlite3.Row, now: datetime | None = None) -> Scope:
    now = now or now_utc()
    status = "expired" if row["valid_until"] <= ts(now) else "approved" if row["approved_by"] else "pending"
    return Scope(scope_id=row["id"], case_id=row["case_id"], subject_ids=tuple(json.loads(row["subject_ids_json"])),
                 source_ids=tuple(json.loads(row["source_ids_json"])),
                 interval=Interval(start=row["interval_start"], end=row["interval_end"]), purpose=row["purpose"],
                 requested_by=row["requested_by"], requested_at=row["requested_at"], valid_until=row["valid_until"],
                 approved_by=row["approved_by"], approved_at=row["approved_at"], status=status)


def request_scope(conn: sqlite3.Connection, case_id: str, body: ScopeRequest, requested_by: str,
                  now: datetime | None = None) -> Scope:
    now = now or now_utc()
    scope_id = f"scope-{uuid.uuid4().hex}"
    conn.execute("INSERT INTO scopes (id, case_id, subject_ids_json, source_ids_json, interval_start, interval_end, "
                 "purpose, requested_by, requested_at, valid_until) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (scope_id, case_id, json.dumps(sorted(set(body.subject_ids))),
                  json.dumps(sorted(set(body.source_ids))), ts(body.interval.start), ts(body.interval.end),
                  body.purpose, requested_by, ts(now), ts(body.valid_until)))
    return get_scope(conn, scope_id, now)


def get_scope(conn: sqlite3.Connection, scope_id: str, now: datetime | None = None) -> Scope | None:
    row = conn.execute("SELECT * FROM scopes WHERE id = ?", (scope_id,)).fetchone()
    return to_scope(row, now) if row else None


def list_scopes(conn: sqlite3.Connection, case_id: str, now: datetime | None = None) -> list[Scope]:
    return [to_scope(r, now) for r in conn.execute("SELECT * FROM scopes WHERE case_id = ? ORDER BY requested_at, id",
                                                    (case_id,))]


def approve_scope(conn: sqlite3.Connection, scope_id: str, approver: str, now: datetime | None = None) -> Scope:
    """Approve a pending, unexpired scope. Raises ScopeDenied: self_approval, scope_expired, already_approved."""
    now = now or now_utc()
    scope = get_scope(conn, scope_id, now)
    if scope.requested_by == approver:
        raise ScopeDenied("self_approval")
    if scope.status == "expired":
        raise ScopeDenied("scope_expired")
    cur = conn.execute("UPDATE scopes SET approved_by = ?, approved_at = ? WHERE id = ? AND approved_by IS NULL",
                       (approver, ts(now), scope_id))
    if cur.rowcount != 1:
        raise ScopeDenied("already_approved")
    return get_scope(conn, scope_id, now)


def check_scope(conn: sqlite3.Connection, scope_id: str, *, case_id: str, subject_ids: tuple[str, ...],
                source_ids: tuple[str, ...], interval: Interval, now: datetime | None = None) -> Scope:
    """Return the scope when it authorizes the whole request; raise ScopeDenied otherwise.

    Codes: scope_not_found (missing or in another case), scope_not_approved, scope_expired,
    subject_out_of_scope, source_out_of_scope, interval_out_of_scope.
    """
    scope = get_scope(conn, scope_id, now)
    if scope is None or scope.case_id != case_id:
        raise ScopeDenied("scope_not_found")
    if scope.status == "expired":
        raise ScopeDenied("scope_expired")
    if scope.status != "approved":
        raise ScopeDenied("scope_not_approved")
    if not subject_ids or not set(subject_ids) <= set(scope.subject_ids):
        raise ScopeDenied("subject_out_of_scope")
    if not source_ids or not set(source_ids) <= set(scope.source_ids):
        raise ScopeDenied("source_out_of_scope")
    if interval.start < scope.interval.start or interval.end > scope.interval.end:
        raise ScopeDenied("interval_out_of_scope")
    return scope
