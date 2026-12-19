"""Case management (17A): one owner, members, outcome, audited reopening and dated append-only notes.

Rules:
- The owner is always a member and holds `cases.write`. Only the owner adds or removes members, transfers ownership
  and sets or reopens the outcome. The owner cannot remove themselves; ownership is transferred first.
- Members are accounts that work cases: `cases.read` (analysts) or `alerts.read` (alert reviewers). Admin-only and
  approver accounts never become members (D-013 role separation).
- An admin (`cases.assign_owner`) may assign a new owner to a case, for example when the owner left, without
  becoming a member or reading case content.
- Removing a member takes effect on that member's next request: every case-bound read goes through
  `argus.auth.load_in_scope`, which checks membership per request, so existing sessions lose access at once.
- Notes are immutable (database triggers); a correction is a new note naming the note it corrects.
"""

import sqlite3
from datetime import datetime
from typing import Literal

from argus.contracts import Contract, UtcDatetime
from argus.db import now_utc, ts

from . import add_member, is_member, remove_member

Outcome = Literal["open", "closed_substantiated", "closed_unsubstantiated", "closed_insufficient_evidence",
                  "closed_other"]
CLOSED_OUTCOMES = ("closed_substantiated", "closed_unsubstantiated", "closed_insufficient_evidence", "closed_other")
MEMBER_PERMISSIONS = ("cases.read", "alerts.read")


class CaseRefused(Exception):
    """A case change the actor may not make or the case state forbids. `status` and `code` map to the API."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class MemberView(Contract):
    user_id: str
    username: str
    roles: tuple[str, ...]
    owner: bool


class HistoryEntry(Contract):
    at: UtcDatetime
    actor: str
    actor_name: str
    kind: str
    subject_user: str | None = None
    subject_name: str | None = None
    detail: str | None = None


class NoteView(Contract):
    note_id: int
    author: str
    author_name: str
    text: str
    corrects: int | None = None
    created_at: UtcDatetime


class CaseSummary(Contract):
    case_id: str
    title: str
    owner_id: str
    owner_name: str
    created_at: UtcDatetime
    outcome: Outcome
    outcome_note: str | None = None
    outcome_at: UtcDatetime | None = None


class CaseDetail(CaseSummary):
    members: tuple[MemberView, ...]
    history: tuple[HistoryEntry, ...]
    notes: tuple[NoteView, ...]


def _names(conn: sqlite3.Connection) -> dict[str, str]:
    return dict(conn.execute("SELECT id, username FROM users").fetchall())


def permissions(conn: sqlite3.Connection, user_id: str) -> frozenset[str]:
    return frozenset(r[0] for r in conn.execute(
        "SELECT rp.permission FROM user_roles ur JOIN role_permissions rp ON rp.role = ur.role WHERE ur.user_id = ?",
        (user_id,)))


def history(conn: sqlite3.Connection, case_id: str, actor: str, kind: str, subject_user: str | None = None,
            detail: str | None = None, now: datetime | None = None) -> None:
    conn.execute("INSERT INTO case_history (case_id, at, actor, kind, subject_user, detail) VALUES (?, ?, ?, ?, ?, ?)",
                 (case_id, ts(now or now_utc()), actor, kind, subject_user, detail))


def _row(conn: sqlite3.Connection, case_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
    if row is None:
        raise CaseRefused(404, "not_found", "not found")
    return row


def summary(conn: sqlite3.Connection, row: sqlite3.Row, names: dict[str, str] | None = None) -> CaseSummary:
    names = names if names is not None else _names(conn)
    return CaseSummary(case_id=row["id"], title=row["title"], owner_id=row["owner_id"],
                       owner_name=names.get(row["owner_id"], row["owner_id"]), created_at=row["created_at"],
                       outcome=row["outcome"], outcome_note=row["outcome_note"], outcome_at=row["outcome_at"])


def detail(conn: sqlite3.Connection, case_id: str) -> CaseDetail:
    row = _row(conn, case_id)
    names = _names(conn)
    roles: dict[str, list[str]] = {}
    for uid, role in conn.execute("SELECT m.user_id, r.role FROM case_members m LEFT JOIN user_roles r "
                                  "ON r.user_id = m.user_id WHERE m.case_id = ? ORDER BY r.role", (case_id,)):
        roles.setdefault(uid, [])
        if role:
            roles[uid].append(role)
    members = tuple(sorted((MemberView(user_id=u, username=names.get(u, u), roles=tuple(r),
                                       owner=u == row["owner_id"]) for u, r in roles.items()),
                           key=lambda m: (not m.owner, m.username)))
    hist = tuple(HistoryEntry(at=h["at"], actor=h["actor"], actor_name=names.get(h["actor"], h["actor"]),
                              kind=h["kind"], subject_user=h["subject_user"],
                              subject_name=names.get(h["subject_user"]) if h["subject_user"] else None,
                              detail=h["detail"])
                 for h in conn.execute("SELECT * FROM case_history WHERE case_id = ? ORDER BY id", (case_id,)))
    return CaseDetail(**dict(summary(conn, row, names)), members=members, history=hist, notes=notes(conn, case_id))


def is_open(conn: sqlite3.Connection, case_id: str) -> bool:
    return _row(conn, case_id)["outcome"] == "open"


def _require_owner(row: sqlite3.Row, actor: str) -> None:
    if row["owner_id"] != actor:
        raise CaseRefused(403, "owner_required", "only the case owner can make this change")


def _eligible_member(conn: sqlite3.Connection, user_id: str) -> None:
    if conn.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone() is None:
        raise CaseRefused(404, "user_not_found", "no such user")
    if not set(MEMBER_PERMISSIONS) & permissions(conn, user_id):
        raise CaseRefused(422, "not_eligible", "only analysts and alert reviewers can be case members")


def add(conn: sqlite3.Connection, case_id: str, actor: str, user_id: str) -> bool:
    """Owner adds a member. Returns False when the user already was a member."""
    _require_owner(_row(conn, case_id), actor)
    _eligible_member(conn, user_id)
    if is_member(conn, case_id, user_id):
        return False
    add_member(conn, case_id, user_id)
    history(conn, case_id, actor, "member_added", user_id)
    return True


def remove(conn: sqlite3.Connection, case_id: str, actor: str, user_id: str) -> None:
    """Owner removes a member. Access ends with the member's next request."""
    row = _row(conn, case_id)
    _require_owner(row, actor)
    if user_id == row["owner_id"]:
        raise CaseRefused(409, "owner_is_member", "transfer ownership before removing the owner")
    if not is_member(conn, case_id, user_id):
        raise CaseRefused(404, "not_a_member", "the user is not a member of this case")
    remove_member(conn, case_id, user_id)
    history(conn, case_id, actor, "member_removed", user_id)


def set_owner(conn: sqlite3.Connection, case_id: str, actor: str, user_id: str, *, by_admin: bool = False) -> None:
    """Owner transfers ownership to a member with cases.write; an admin reassigns a case to an analyst who is
    already a member (Sentinel L1: an admin cannot give case content to an account of their choosing). The
    previous owner stays a member until the new owner removes them."""
    row = _row(conn, case_id)
    if not by_admin:
        _require_owner(row, actor)
    if conn.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone() is None:
        raise CaseRefused(404, "user_not_found", "no such user")
    if "cases.write" not in permissions(conn, user_id):
        raise CaseRefused(422, "not_eligible", "the owner must be an analyst")
    if not is_member(conn, case_id, user_id):
        raise CaseRefused(409, "not_a_member", "the new owner must already be a member")
    if user_id == row["owner_id"]:
        return
    conn.execute("UPDATE cases SET owner_id = ? WHERE id = ?", (user_id, case_id))
    add_member(conn, case_id, user_id)
    history(conn, case_id, actor, "owner_changed", user_id, "admin_assignment" if by_admin else None)


def close(conn: sqlite3.Connection, case_id: str, actor: str, outcome: str, note: str | None) -> None:
    row = _row(conn, case_id)
    _require_owner(row, actor)
    if outcome not in CLOSED_OUTCOMES:
        raise CaseRefused(422, "outcome_invalid", "unknown outcome")
    if row["outcome"] != "open":
        raise CaseRefused(409, "case_closed", "the case is already closed; reopen it first")
    note = (note or "").strip() or None
    if outcome == "closed_other" and not note:
        raise CaseRefused(422, "note_required", "closed_other needs a note")
    now = now_utc()
    conn.execute("UPDATE cases SET outcome = ?, outcome_note = ?, outcome_by = ?, outcome_at = ? WHERE id = ?",
                 (outcome, note, actor, ts(now), case_id))
    history(conn, case_id, actor, "closed", None, outcome + (f": {note}" if note else ""), now)


def reopen(conn: sqlite3.Connection, case_id: str, actor: str, reason: str) -> None:
    row = _row(conn, case_id)
    _require_owner(row, actor)
    if row["outcome"] == "open":
        raise CaseRefused(409, "case_open", "the case is open")
    if not reason.strip():
        raise CaseRefused(422, "reason_required", "reopening needs a reason")
    now = now_utc()
    conn.execute("UPDATE cases SET outcome = 'open', outcome_note = NULL, outcome_by = ?, outcome_at = ? "
                 "WHERE id = ?", (actor, ts(now), case_id))
    history(conn, case_id, actor, "reopened", None, reason.strip(), now)


def notes(conn: sqlite3.Connection, case_id: str) -> tuple[NoteView, ...]:
    return tuple(NoteView(note_id=n["id"], author=n["author"], author_name=n["username"], text=n["text"],
                          corrects=n["corrects"], created_at=n["created_at"])
                 for n in conn.execute("SELECT n.*, u.username FROM case_notes n JOIN users u ON u.id = n.author "
                                       "WHERE n.case_id = ? ORDER BY n.id", (case_id,)))


def add_note(conn: sqlite3.Connection, case_id: str, actor: str, text: str, corrects: int | None = None) -> int:
    if not text.strip():
        raise CaseRefused(422, "text_required", "a note needs text")
    if corrects is not None and conn.execute("SELECT 1 FROM case_notes WHERE id = ? AND case_id = ?",
                                             (corrects, case_id)).fetchone() is None:
        raise CaseRefused(422, "note_not_found", "the corrected note is not a note of this case")
    cur = conn.execute("INSERT INTO case_notes (case_id, author, text, corrects, created_at) VALUES (?, ?, ?, ?, ?)",
                       (case_id, actor, text.strip(), corrects, ts(now_utc())))
    return cur.lastrowid


class AdminCaseView(Contract):
    """What an admin sees to reassign an owner: no title, notes, findings or evidence."""

    case_id: str
    owner_id: str
    owner_name: str
    owner_is_analyst: bool
    members: int
    outcome: Outcome
    created_at: UtcDatetime


def admin_list(conn: sqlite3.Connection) -> list[AdminCaseView]:
    analysts = {r[0] for r in conn.execute("SELECT ur.user_id FROM user_roles ur JOIN role_permissions rp "
                                           "ON rp.role = ur.role WHERE rp.permission = 'cases.write'")}
    return [AdminCaseView(case_id=r["id"], owner_id=r["owner_id"], owner_name=r["username"],
                          owner_is_analyst=r["owner_id"] in analysts, members=r["members"], outcome=r["outcome"],
                          created_at=r["created_at"])
            for r in conn.execute("SELECT c.id, c.owner_id, u.username, c.outcome, c.created_at, "
                                  "(SELECT count(*) FROM case_members m WHERE m.case_id = c.id) AS members "
                                  "FROM cases c JOIN users u ON u.id = c.owner_id ORDER BY c.created_at")]
