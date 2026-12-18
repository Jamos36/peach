"""Source contact status (04D): last successful contact and last failure per configured source.

Written by connection tests (settings API) and pipeline runs (window outcomes, aggregate and retention calls).
A failure never clears the last success: a disconnected source stays listed with the date it last answered.
Codes are payload-free machine codes (adapter error codes or exception class names); anything else is stored as
`source_error`. Timestamps only move forward, so a late writer cannot roll a newer outcome back.
"""

import re
import sqlite3
from datetime import datetime
from typing import Literal

from argus.contracts import Contract, UtcDatetime

Via = Literal["health_test", "pipeline"]
ContactState = Literal["connected", "disconnected", "not_contacted"]
_CODE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


class SourceContact(Contract):
    last_success_at: UtcDatetime | None = None
    last_success_via: Via | None = None
    last_failure_at: UtcDatetime | None = None
    last_failure_code: str | None = None
    last_failure_via: Via | None = None

    @property
    def state(self) -> ContactState:
        """connected: the latest outcome is a success; disconnected: the latest outcome is a failure."""
        if self.last_success_at is None and self.last_failure_at is None:
            return "not_contacted"
        if self.last_failure_at is None:
            return "connected"
        if self.last_success_at is None or self.last_failure_at >= self.last_success_at:
            return "disconnected"
        return "connected"


def safe_code(code: object) -> str:
    return code if isinstance(code, str) and _CODE.match(code) else "source_error"


def record_contact(conn: sqlite3.Connection, source_id: str, via: Via, at: datetime,
                   failure: str | None = None) -> bool:
    """Record one contact outcome (`failure` None: success). Only configured sources are tracked; returns False
    for an unknown source id."""
    from argus.db import ts

    if conn.execute("SELECT 1 FROM sources WHERE id = ?", (source_id,)).fetchone() is None:
        return False
    when = ts(at)
    if failure is None:
        conn.execute(
            "INSERT INTO source_status (source_id, last_success_at, last_success_via, updated_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT (source_id) DO UPDATE SET "
            "last_success_at = excluded.last_success_at, last_success_via = excluded.last_success_via, "
            "updated_at = excluded.updated_at "
            "WHERE source_status.last_success_at IS NULL OR source_status.last_success_at <= excluded.last_success_at",
            (source_id, when, via, when))
    else:
        conn.execute(
            "INSERT INTO source_status (source_id, last_failure_at, last_failure_code, last_failure_via, updated_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT (source_id) DO UPDATE SET "
            "last_failure_at = excluded.last_failure_at, last_failure_code = excluded.last_failure_code, "
            "last_failure_via = excluded.last_failure_via, updated_at = excluded.updated_at "
            "WHERE source_status.last_failure_at IS NULL OR source_status.last_failure_at <= excluded.last_failure_at",
            (source_id, when, safe_code(failure), via, when))
    return True


def load_contacts(conn: sqlite3.Connection) -> dict[str, SourceContact]:
    rows = conn.execute("SELECT source_id, last_success_at, last_success_via, last_failure_at, last_failure_code, "
                        "last_failure_via FROM source_status").fetchall()
    return {r[0]: SourceContact(last_success_at=r[1], last_success_via=r[2], last_failure_at=r[3],
                                last_failure_code=r[4], last_failure_via=r[5]) for r in rows}
