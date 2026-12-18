"""Alert records, the production gate, review status transitions, assignment and notes."""

import json
import sqlite3
import uuid
from collections import defaultdict
from collections.abc import Callable, Sequence
from datetime import date
from typing import Literal

from pydantic import TypeAdapter

from argus.commands.model import IndicatorCode, ParsedCapture, ParsedCommand
from argus.commands.policy import INDICATOR_ONLY, alert_block
from argus.contracts import Contract, EventRef, Interval, UtcDatetime
from argus.db import audit, now_utc, retention_expiry, ts
from argus.settings import Settings

from .publish import AlertPublisher, publish

Status = Literal["draft", "open", "in_review", "closed_valid", "closed_benign", "closed_insufficient_evidence"]
Mode = Literal["test", "production"]
STATUSES: tuple[str, ...] = ("draft", "open", "in_review", "closed_valid", "closed_benign",
                             "closed_insufficient_evidence")
CLOSED = frozenset({"closed_valid", "closed_benign", "closed_insufficient_evidence"})
# Review lifecycle. A test-mode alert starts (and stays local) as draft; a production alert starts open. Mode never
# changes after creation. A closed alert can be reopened into review.
TRANSITIONS: dict[str, frozenset[str]] = {
    "draft": frozenset({"in_review"} | CLOSED),
    "open": frozenset({"in_review"} | CLOSED),
    "in_review": CLOSED,
    **{c: frozenset({"in_review"}) for c in CLOSED},
}
_REFS = TypeAdapter(tuple[EventRef, ...])


class AlertError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class NoteView(Contract):
    note_id: int
    author: str
    author_name: str
    text: str
    created_at: UtcDatetime


class AlertView(Contract):
    alert_id: str
    case_id: str
    job_id: str
    finding_id: str | None
    finding_version: int | None
    origin: Literal["manual", "rule"]
    rule_ref: str | None  # None: manual alert; rule@revision for a rule alert (15C)
    author: str
    author_name: str
    reason: str
    subject_ref: str | None
    period: Interval
    day: date  # UTC day of the period start: the queue's day group
    evidence: tuple[EventRef, ...]
    output_refs: tuple[str, ...] = ()  # rule alerts: opaque references to the stored run outputs that matched
    mode: Mode
    status: Status
    assignee: str | None
    assignee_name: str | None
    created_at: UtcDatetime
    updated_at: UtcDatetime
    notes: tuple[NoteView, ...] = ()


def production_block(settings: Settings, run_is_test: bool, requested: Mode) -> str | None:
    """Why a requested mode cannot be used, or None. Test mode is always allowed."""
    if requested != "production":
        return None
    if not settings.alerts_production_enabled:
        return "production_publication_disabled"
    if run_is_test:
        return "production_from_test_run"
    return None


def command_block(basis: tuple[str, ...], commands: Sequence[ParsedCommand | ParsedCapture] = ()) -> str | None:
    """Encoded or obfuscated command content alone never raises an alert (11B policy). A basis made only of
    indicator flags is refused outright; every parsed command among the evidence must pass
    `argus.commands.policy.may_alert` with the alert's basis."""
    flags = {c.value for c in IndicatorCode}
    if basis and all(not b.strip() or b.strip().lower() in flags for b in basis):
        return INDICATOR_ONLY
    return next((block for p in commands if (block := alert_block(p, basis))), None)


def _refuse(conn: sqlite3.Connection, actor: str, action: str, object_type: str, object_id: str | None,
            status: int, code: str, message: str) -> AlertError:
    audit(conn, actor, action, object_type, object_id, code)
    conn.commit()
    return AlertError(status, code, message)


def create_manual(conn: sqlite3.Connection, settings: Settings, publisher: AlertPublisher, *, actor: str,
                  permissions: frozenset[str], case_id: str, job_id: str, run_is_test: bool,
                  evidence: tuple[EventRef, ...], period: Interval, subject_ref: str | None, reason: str,
                  mode: Mode = "test", finding: tuple[str, int] | None = None,
                  basis: tuple[str, ...] = (), commands: Sequence[ParsedCommand | ParsedCapture] = ()) -> AlertView:
    """The single alert creation path: an analyst's explicit request with a reason. Callers have checked case
    scope and that evidence, subject and period lie in the run's scope. `basis` names what the alert rests on
    (the route's default is the analyst's explicit decision); `commands` are the parsed command records among the
    evidence, checked against the command alert policy."""
    if "alerts.create" not in permissions:
        raise _refuse(conn, actor, "alert.create", "job", job_id, 403, "forbidden", "permission required")
    if not reason.strip():
        raise AlertError(422, "reason_required", "a manual alert needs a reason")
    if not evidence:
        raise AlertError(422, "evidence_required", "a manual alert needs at least one event reference")
    if block := command_block(basis, commands):
        raise _refuse(conn, actor, "alert.create", "job", job_id, 422, block,
                      "encoded or obfuscated command content alone cannot raise an alert; name an independent basis")
    if block := production_block(settings, run_is_test, mode):
        raise _refuse(conn, actor, "alert.create", "job", job_id, 403, block,
                      "production alerts are not authorized for this deployment" if block.endswith("disabled")
                      else "a test run cannot raise a production alert")
    alert_id = f"alr-{uuid.uuid4().hex}"
    now = ts(now_utc())
    conn.execute(
        "INSERT INTO alerts (id, case_id, job_id, finding_id, finding_version, author, reason, subject_ref, "
        "period_start, period_end, evidence_json, rule_ref, mode, status, created_at, updated_at, expires_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?)",
        (alert_id, case_id, job_id, *(finding or (None, None)), actor, reason.strip(), subject_ref,
         ts(period.start), ts(period.end), _REFS.dump_json(tuple(dict.fromkeys(evidence))).decode(), mode,
         "open" if mode == "production" else "draft", now, now, retention_expiry(conn, "alerts")))
    audit(conn, actor, "alert.create", "alert", alert_id, "production" if mode == "production" else "test_draft")
    view = get(conn, alert_id)
    if mode == "production":
        publish(settings, publisher, view)
    return view


def create_rule_alert(conn: sqlite3.Connection, settings: Settings, publisher: AlertPublisher, *,
                      rule_check: Callable[[str, str], bool], rule_ref: str, actor: str, case_id: str, job_id: str,
                      run_is_test: bool, period: Interval, subject_ref: str, reason: str,
                      output_refs: tuple[str, ...]) -> AlertView:
    """The single creation path for rule-originated alerts (15C), called only by argus.alerts.rollout for a match of
    an activated revision. The same service gates as a manual production alert apply (command basis policy,
    production authorization, non-test run), then the rule publication guard (argus.rules.guard.rule_check: live
    rollout approval, active activation, no pause, ceilings). Any failed gate raises before anything is written.
    `actor` is the user who activated the revision. The alert is a production alert in `open` status, handed to
    the deployment's publisher. The caller holds the transaction (no commit here)."""
    basis = (f"rule:{rule_ref}",)
    if block := command_block(basis):
        raise AlertError(422, block, "a rule alert needs a rule basis")
    if block := production_block(settings, run_is_test, "production"):
        raise AlertError(403, block, "production rule alerts are not authorized here")
    if not rule_check(rule_ref, "production"):
        raise AlertError(403, "rule_not_publishable", "the rule revision may not publish now")
    alert_id = f"alr-{uuid.uuid4().hex}"
    now = ts(now_utc())
    conn.execute(
        "INSERT INTO alerts (id, case_id, job_id, finding_id, finding_version, author, reason, subject_ref, "
        "period_start, period_end, evidence_json, rule_ref, output_refs_json, mode, status, created_at, updated_at, "
        "expires_at) VALUES (?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, '[]', ?, ?, 'production', 'open', ?, ?, ?)",
        (alert_id, case_id, job_id, actor, reason, subject_ref, ts(period.start), ts(period.end), rule_ref,
         json.dumps(list(output_refs)), now, now, retention_expiry(conn, "alerts")))
    audit(conn, actor, "alert.create", "alert", alert_id, f"rule:{rule_ref}")
    view = get(conn, alert_id)
    publish(settings, publisher, view, lambda ref, mode: ref == rule_ref and mode == "production")  # checked above
    return view


# Reading -----------------------------------------------------------------------------------------------------

_SELECT = ("SELECT a.*, au.username AS author_name, asg.username AS assignee_name FROM alerts a "
           "JOIN users au ON au.id = a.author LEFT JOIN users asg ON asg.id = a.assignee")


def _views(conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> list[AlertView]:
    notes: dict[str, list[NoteView]] = defaultdict(list)
    ids = [r["id"] for r in rows]
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for n in conn.execute(
                "SELECT n.*, u.username FROM alert_notes n JOIN users u ON u.id = n.author "
                f"WHERE n.alert_id IN ({','.join('?' * len(chunk))}) ORDER BY n.id", chunk):
            notes[n["alert_id"]].append(NoteView(note_id=n["id"], author=n["author"], author_name=n["username"],
                                                 text=n["text"], created_at=n["created_at"]))
    out = []
    for r in rows:
        period = Interval(start=r["period_start"], end=r["period_end"])
        out.append(AlertView(
            alert_id=r["id"], case_id=r["case_id"], job_id=r["job_id"], finding_id=r["finding_id"],
            finding_version=r["finding_version"], origin="rule" if r["rule_ref"] else "manual", rule_ref=r["rule_ref"],
            author=r["author"], author_name=r["author_name"], reason=r["reason"], subject_ref=r["subject_ref"],
            period=period, day=period.start.date(), evidence=_REFS.validate_json(r["evidence_json"]),
            output_refs=tuple(json.loads(r["output_refs_json"])) if r["output_refs_json"] else (),
            mode=r["mode"], status=r["status"], assignee=r["assignee"], assignee_name=r["assignee_name"],
            created_at=r["created_at"], updated_at=r["updated_at"], notes=tuple(notes[r["id"]])))
    return out


def get(conn: sqlite3.Connection, alert_id: str) -> AlertView:
    return _views(conn, conn.execute(f"{_SELECT} WHERE a.id = ?", (alert_id,)).fetchall())[0]


def list_for_user(conn: sqlite3.Connection, user_id: str, *, case_id: str | None = None,
                  statuses: tuple[str, ...] = (), assignee: str | None = None, mode: str | None = None,
                  subject_ref: str | None = None) -> list[AlertView]:
    """Alerts of the cases `user_id` is a member of, filtered. assignee: a user id or "unassigned"."""
    where, args = ["a.case_id IN (SELECT case_id FROM case_members WHERE user_id = ?)"], [user_id]
    if case_id:
        where.append("a.case_id = ?")
        args.append(case_id)
    if statuses:
        where.append(f"a.status IN ({','.join('?' * len(statuses))})")
        args.extend(statuses)
    if assignee == "unassigned":
        where.append("a.assignee IS NULL")
    elif assignee:
        where.append("a.assignee = ?")
        args.append(assignee)
    if mode:
        where.append("a.mode = ?")
        args.append(mode)
    if subject_ref:
        where.append("a.subject_ref = ?")
        args.append(subject_ref)
    rows = conn.execute(f"{_SELECT} WHERE {' AND '.join(where)} ORDER BY a.period_start, a.created_at, a.id",
                        args).fetchall()
    return _views(conn, rows)


def reviewers(conn: sqlite3.Connection, case_id: str) -> list[sqlite3.Row]:
    """Members of the case holding the alert_reviewer role: the possible assignees."""
    return conn.execute("SELECT u.id, u.username FROM users u JOIN case_members m ON m.user_id = u.id "
                        "JOIN user_roles r ON r.user_id = u.id AND r.role = 'alert_reviewer' "
                        "WHERE m.case_id = ? ORDER BY u.username", (case_id,)).fetchall()


# Changes (caller has loaded the alert in the actor's case scope) ----------------------------------------------

def _touch(conn: sqlite3.Connection, alert_id: str) -> None:
    conn.execute("UPDATE alerts SET updated_at = ? WHERE id = ?", (ts(now_utc()), alert_id))


def assign(conn: sqlite3.Connection, actor: str, permissions: frozenset[str], alert_id: str,
           assignee: str | None) -> AlertView:
    if "alerts.review" not in permissions:
        raise AlertError(403, "forbidden", "permission required")
    if assignee is not None:
        case_id = conn.execute("SELECT case_id FROM alerts WHERE id = ?", (alert_id,)).fetchone()[0]
        if not any(r["id"] == assignee for r in reviewers(conn, case_id)):
            raise _refuse(conn, actor, "alert.assign", "alert", alert_id, 422, "assignee_not_reviewer",
                          "the assignee must be a case member with the alert_reviewer role")
    conn.execute("UPDATE alerts SET assignee = ? WHERE id = ?", (assignee, alert_id))
    _touch(conn, alert_id)
    audit(conn, actor, "alert.assign", "alert", alert_id, "assigned" if assignee else "unassigned")
    return get(conn, alert_id)


def set_status(conn: sqlite3.Connection, actor: str, permissions: frozenset[str], alert_id: str,
               status: str) -> AlertView:
    if "alerts.review" not in permissions:
        raise AlertError(403, "forbidden", "permission required")
    current = conn.execute("SELECT status FROM alerts WHERE id = ?", (alert_id,)).fetchone()[0]
    if status not in TRANSITIONS[current]:
        raise AlertError(409, "invalid_transition", f"an alert in {current} cannot move to {status}")
    conn.execute("UPDATE alerts SET status = ? WHERE id = ?", (status, alert_id))
    _touch(conn, alert_id)
    audit(conn, actor, "alert.status", "alert", alert_id, status)
    return get(conn, alert_id)


def add_note(conn: sqlite3.Connection, actor: str, permissions: frozenset[str], alert_id: str,
             text: str) -> AlertView:
    if not {"alerts.review", "alerts.create"} & permissions:
        raise AlertError(403, "forbidden", "permission required")
    if not text.strip():
        raise AlertError(422, "note_required", "a note needs text")
    conn.execute("INSERT INTO alert_notes (alert_id, author, text, created_at) VALUES (?, ?, ?, ?)",
                 (alert_id, actor, text.strip(), ts(now_utc())))
    _touch(conn, alert_id)
    audit(conn, actor, "alert.note", "alert", alert_id, "added")
    return get(conn, alert_id)
