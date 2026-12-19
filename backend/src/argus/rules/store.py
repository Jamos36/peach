"""Rules, immutable revisions and hash-bound approvals.

Lifecycle of a revision: draft -> proposed (by an analyst) -> approved_for_shadow (by an approver who is not its
author, naming the exact hash they reviewed). 15C adds a limited_rollout approval of such a revision
(argus.rules.rollout; the revision state stays approved_for_shadow). A new revision of a rule supersedes every
earlier one, revokes their approvals and ends the rule's activation: any edit (threshold, prompt, model, anything in the
definition) needs a fresh approval. A model proposal stays a draft; an analyst adopts it as a new revision.
"""

import sqlite3
import uuid
from typing import Literal

from argus.contracts import Contract, UtcDatetime
from argus.db import audit, now_utc, ts
from argus.db.idempotency import serialize

from .model import RuleDefinition, content_hash

State = Literal["draft", "proposed", "approved_for_shadow", "superseded"]
Origin = Literal["analyst", "model_proposal"]


class RuleError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class Approval(Contract):
    approval_id: int
    rule_id: str
    revision: int
    revision_hash: str
    level: Literal["shadow", "limited_rollout"]
    approver: str
    approved_at: UtcDatetime
    revoked_at: UtcDatetime | None = None
    revoked_reason: str | None = None


class Revision(Contract):
    rule_id: str
    revision: int
    content_hash: str
    definition: RuleDefinition
    origin: Origin
    state: State
    author: str
    created_at: UtcDatetime
    proposed_at: UtcDatetime | None = None
    approvals: tuple[Approval, ...] = ()

    @property
    def ref(self) -> str:
        return f"{self.rule_id}@{self.revision}"

    def intact(self) -> bool:
        """The stored hash still matches the stored definition."""
        return content_hash(self.definition) == self.content_hash

    def live_approval(self, level: str) -> Approval | None:
        """A non-revoked approval at `level` bound to this revision's current hash, if any."""
        if not self.intact():
            return None
        return next((a for a in self.approvals if a.level == level and a.revoked_at is None
                     and a.revision == self.revision and a.revision_hash == self.content_hash), None)


def _approvals(conn: sqlite3.Connection, rule_id: str, revision: int) -> tuple[Approval, ...]:
    return tuple(Approval(approval_id=r["id"], rule_id=r["rule_id"], revision=r["revision"],
                          revision_hash=r["revision_hash"], level=r["level"], approver=r["approver"],
                          approved_at=r["approved_at"], revoked_at=r["revoked_at"],
                          revoked_reason=r["revoked_reason"])
                 for r in conn.execute("SELECT * FROM rule_approvals WHERE rule_id = ? AND revision = ? ORDER BY id",
                                       (rule_id, revision)))


def _revision(conn: sqlite3.Connection, r: sqlite3.Row) -> Revision:
    return Revision(rule_id=r["rule_id"], revision=r["revision"], content_hash=r["content_hash"],
                    definition=RuleDefinition.model_validate_json(r["definition_json"]), origin=r["origin"],
                    state=r["state"], author=r["author"], created_at=r["created_at"], proposed_at=r["proposed_at"],
                    approvals=_approvals(conn, r["rule_id"], r["revision"]))


def get_revision(conn: sqlite3.Connection, rule_id: str, revision: int) -> Revision:
    row = conn.execute("SELECT * FROM rule_revisions WHERE rule_id = ? AND revision = ?",
                       (rule_id, revision)).fetchone()
    if row is None:
        raise RuleError(404, "not_found", "not found")
    return _revision(conn, row)


def revisions(conn: sqlite3.Connection, rule_id: str) -> list[Revision]:
    rows = conn.execute("SELECT * FROM rule_revisions WHERE rule_id = ? ORDER BY revision", (rule_id,)).fetchall()
    if not rows:
        raise RuleError(404, "not_found", "not found")
    return [_revision(conn, r) for r in rows]


def list_rules(conn: sqlite3.Connection) -> list[Revision]:
    """The latest revision of every rule."""
    rows = conn.execute("SELECT r.* FROM rule_revisions r WHERE r.revision = "
                        "(SELECT max(revision) FROM rule_revisions WHERE rule_id = r.rule_id) "
                        "ORDER BY r.created_at, r.rule_id").fetchall()
    return [_revision(conn, r) for r in rows]


def shadow_revisions(conn: sqlite3.Connection) -> list[Revision]:
    """Revisions approved for shadow whose approval still binds to their hash."""
    rows = conn.execute("SELECT * FROM rule_revisions WHERE state = 'approved_for_shadow' "
                        "ORDER BY rule_id, revision").fetchall()
    return [rev for r in rows if (rev := _revision(conn, r)).live_approval("shadow")]


def _insert_revision(conn: sqlite3.Connection, rule_id: str, defn: RuleDefinition, actor: str,
                     origin: Origin) -> Revision:
    now = ts(now_utc())
    prior = conn.execute("SELECT max(revision) FROM rule_revisions WHERE rule_id = ?", (rule_id,)).fetchone()[0]
    revision = (prior or 0) + 1
    if prior:  # any edit supersedes earlier revisions and revokes their approvals
        conn.execute("UPDATE rule_approvals SET revoked_at = ?, revoked_reason = 'superseded' "
                     "WHERE rule_id = ? AND revoked_at IS NULL", (now, rule_id))
        conn.execute("UPDATE rule_revisions SET state = 'superseded' WHERE rule_id = ? AND state <> 'superseded'",
                     (rule_id,))
        # 15C: the edit also ends the rule's activation; created alerts stay, further creation stops.
        conn.execute("UPDATE rule_activations SET state = 'deactivated', ended_at = ?, ended_by = ?, "
                     "end_reason = 'superseded' WHERE rule_id = ? AND state <> 'deactivated'", (now, actor, rule_id))
    conn.execute("INSERT INTO rule_revisions (rule_id, revision, content_hash, definition_json, origin, state, "
                 "author, created_at) VALUES (?, ?, ?, ?, ?, 'draft', ?, ?)",
                 (rule_id, revision, content_hash(defn), defn.model_dump_json(), origin, actor, now))
    audit(conn, actor, "rule.revision", "rule", rule_id, f"{origin}:r{revision}")
    return get_revision(conn, rule_id, revision)


def create_rule(conn: sqlite3.Connection, actor: str, defn: RuleDefinition,
                origin: Origin = "analyst") -> Revision:
    rule_id = f"rul-{uuid.uuid4().hex}"
    conn.execute("INSERT INTO rules (id, created_by, created_at) VALUES (?, ?, ?)", (rule_id, actor, ts(now_utc())))
    return _insert_revision(conn, rule_id, defn, actor, origin)


def new_revision(conn: sqlite3.Connection, actor: str, rule_id: str, defn: RuleDefinition) -> Revision:
    """An analyst's edit (or adoption of a model proposal): always a new draft revision with its own hash."""
    revisions(conn, rule_id)  # 404 when the rule does not exist
    return _insert_revision(conn, rule_id, defn, actor, "analyst")


def _refuse(conn: sqlite3.Connection, actor: str, action: str, rule_id: str, status: int, code: str,
            message: str) -> RuleError:
    audit(conn, actor, action, "rule", rule_id, code)
    conn.commit()
    return RuleError(status, code, message)


def propose(conn: sqlite3.Connection, actor: str, rule_id: str, revision: int) -> Revision:
    rev = get_revision(conn, rule_id, revision)
    if rev.origin == "model_proposal":
        raise _refuse(conn, actor, "rule.propose", rule_id, 409, "model_proposal_needs_analyst_revision",
                      "a model proposal is never proposed for approval; adopt it as an analyst revision first")
    if rev.state != "draft":
        raise RuleError(409, "invalid_state", f"a {rev.state} revision cannot be proposed")
    conn.execute("UPDATE rule_revisions SET state = 'proposed', proposed_at = ? WHERE rule_id = ? AND revision = ?",
                 (ts(now_utc()), rule_id, revision))
    audit(conn, actor, "rule.propose", "rule", rule_id, f"r{revision}")
    return get_revision(conn, rule_id, revision)


def approve_shadow(conn: sqlite3.Connection, actor: str, rule_id: str, revision: int, reviewed_hash: str) -> Revision:
    """Approve exactly the reviewed revision for shadow evaluation. The approver names the hash they reviewed.
    Checked and written under the write lock, so a concurrent edit either lands first (this revision is then no
    longer current: refused) or after (and revokes this approval as usual)."""
    serialize(conn)
    rev = get_revision(conn, rule_id, revision)
    if rev.author == actor:
        raise _refuse(conn, actor, "rule.approve", rule_id, 403, "self_approval",
                      "the author of a revision cannot approve it")
    latest = conn.execute("SELECT max(revision) FROM rule_revisions WHERE rule_id = ?", (rule_id,)).fetchone()[0]
    if rev.state != "proposed" or latest != revision:
        raise _refuse(conn, actor, "rule.approve", rule_id, 409, "invalid_state",
                      f"a {rev.state} revision cannot be approved")
    if reviewed_hash != rev.content_hash or not rev.intact():
        raise _refuse(conn, actor, "rule.approve", rule_id, 409, "hash_mismatch",
                      "the reviewed hash does not match this revision")
    now = ts(now_utc())
    conn.execute("INSERT INTO rule_approvals (rule_id, revision, revision_hash, level, approver, approved_at) "
                 "VALUES (?, ?, ?, 'shadow', ?, ?)", (rule_id, revision, rev.content_hash, actor, now))
    conn.execute("UPDATE rule_revisions SET state = 'approved_for_shadow' WHERE rule_id = ? AND revision = ?",
                 (rule_id, revision))
    audit(conn, actor, "rule.approve", "rule", rule_id, f"shadow:r{revision}")
    return get_revision(conn, rule_id, revision)
