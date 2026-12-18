"""Cases and membership: the scope unit. Every case-bound object (job, evidence, export, finding) is visible only
to members of its case; see `argus.auth.load_in_scope`."""

import sqlite3
import uuid
from datetime import datetime

from argus.db import now_utc, ts


def create_case(conn: sqlite3.Connection, title: str, owner_id: str, now: datetime | None = None) -> str:
    case_id = f"case-{uuid.uuid4().hex}"
    at = ts(now or now_utc())
    conn.execute("INSERT INTO cases (id, title, owner_id, created_at) VALUES (?, ?, ?, ?)",
                 (case_id, title, owner_id, at))
    add_member(conn, case_id, owner_id)
    conn.execute("INSERT INTO case_history (case_id, at, actor, kind) VALUES (?, ?, ?, 'created')",
                 (case_id, at, owner_id))
    return case_id


def add_member(conn: sqlite3.Connection, case_id: str, user_id: str) -> None:
    conn.execute("INSERT OR IGNORE INTO case_members (case_id, user_id) VALUES (?, ?)", (case_id, user_id))


def remove_member(conn: sqlite3.Connection, case_id: str, user_id: str) -> None:
    conn.execute("DELETE FROM case_members WHERE case_id = ? AND user_id = ?", (case_id, user_id))


def is_member(conn: sqlite3.Connection, case_id: str, user_id: str) -> bool:
    return conn.execute("SELECT 1 FROM case_members WHERE case_id = ? AND user_id = ?",
                        (case_id, user_id)).fetchone() is not None


def list_cases(conn: sqlite3.Connection, user_id: str) -> list[sqlite3.Row]:
    return conn.execute("SELECT c.* FROM cases c "
                        "JOIN case_members m ON m.case_id = c.id WHERE m.user_id = ? ORDER BY c.created_at",
                        (user_id,)).fetchall()
