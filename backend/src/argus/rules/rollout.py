"""Limited rollout of rule revisions (15C): rollout approval, activation, ceilings, pause, rollback and warnings.

    approve_rollout(conn, approver, rule_id, rev, reviewed_hash, replay_id, scope, evaluation_ref)
    activate(conn, approver, rule_id, rev, daily_ceiling)        # one current activation per rule
    pause(conn, actor, rule_id, reason) / resume(conn, approver, rule_id)
    deactivate(conn, approver, rule_id, reason) / rollback(conn, approver, rule_id, to_revision)
    set_global_pause(conn, actor, paused, reason)                 # kill switch for every rule publisher
    gate(conn, settings, rule_id, rev, day)                       # state read by argus.rules.guard

Approval for limited rollout is a second, hash-bound approval of a revision already approved for shadow, by an
approver who is not its author, resting on evidence: an unexpired replay of exactly that revision and hash with an
available forecast, at least one evaluated shadow run of that hash and an explicit limited scope (cases, optional
subjects, maximum alerts per day). A forecast whose busiest day exceeds that maximum is refused. An optional 18B
evaluation record reference is stored with it. Any edit of the rule supersedes the revision, revokes the approval
and ends the activation (argus.rules.store).

Pause: an approver resumes. Anyone holding rules.pause may pause one rule or all of them. Automatic pauses (daily
ceiling exceeded, a replay forecast over the ceiling, the global ceiling reached) record exactly one operational
warning per pause event. Rollback ends the current activation and reinstates an earlier revision that was
activated before and lost its rollout approval only by being superseded; later revisions are superseded.

Nothing here creates or publishes an alert; argus.alerts.rollout does, through the alerts service gates.
Suppressed matches are counters per rule, revision, UTC day and reason; never stored drafts or a queue.
"""

import json
import sqlite3
import uuid
from datetime import date
from typing import Annotated, Literal

from pydantic import Field, PositiveInt

from argus.contracts import Contract, UtcDatetime
from argus.db import audit, now_utc, ts
from argus.db.idempotency import serialize
from argus.settings import Settings

from .replay import Forecast, ReplayResult
from .replay import load as load_replay
from .store import Approval, RuleError, get_revision

SYSTEM = "system:rollout"
Token = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:@/-]+$")]
ActivationState = Literal["active", "paused", "deactivated"]
# Outcomes counted per day. created: an alert was created; every other outcome is a suppressed match.
OUTCOMES = ("created", "test_run", "production_disabled", "global_paused", "paused", "out_of_scope",
            "global_ceiling_unset", "rule_ceiling", "global_ceiling", "refused", "duplicate", "cooled")


class RolloutScope(Contract):
    case_ids: tuple[Token, ...] = Field(min_length=1, max_length=50)
    subject_refs: tuple[Token, ...] = Field(default=(), max_length=1000)  # empty: every subject of those runs
    max_alerts_per_day: PositiveInt


class RolloutEvidence(Contract):
    replay_id: str
    shadow_runs: int
    forecast: Forecast
    evaluation_ref: str | None = None


class RolloutApproval(Contract):
    approval: Approval
    evidence: RolloutEvidence
    scope: RolloutScope


class Activation(Contract):
    activation_id: str
    rule_id: str
    revision: int
    approval_id: int
    daily_ceiling: int
    state: ActivationState
    pause_reason: str | None = None
    paused_at: UtcDatetime | None = None
    paused_by: str | None = None  # None with a pause_reason: automatic pause
    pauses: int = 0
    activated_by: str
    activated_at: UtcDatetime
    rolled_back_from: str | None = None
    ended_at: UtcDatetime | None = None
    ended_by: str | None = None
    end_reason: str | None = None


class GlobalControl(Contract):
    paused: bool
    reason: str | None = None
    changed_by: str | None = None
    changed_at: UtcDatetime | None = None


class OperationalWarning(Contract):
    warning_id: int
    code: str
    rule_id: str | None
    revision: int | None
    activation_id: str | None
    detail: dict[str, int | str | None]
    created_at: UtcDatetime
    acknowledged_at: UtcDatetime | None = None
    acknowledged_by: str | None = None


class Gate(Contract):
    """What the publication guard needs beyond the revision and approval."""

    activation: Activation | None
    scope: RolloutScope | None
    global_paused: bool
    global_ceiling: int | None
    created_today: int  # rule alerts of this revision created this UTC day
    global_created_today: int  # rule alerts of every rule created this UTC day


# Reading -----------------------------------------------------------------------------------------------------

def _activation(r: sqlite3.Row) -> Activation:
    return Activation(activation_id=r["id"], rule_id=r["rule_id"], revision=r["revision"],
                      approval_id=r["approval_id"], daily_ceiling=r["daily_ceiling"], state=r["state"],
                      pause_reason=r["pause_reason"], paused_at=r["paused_at"], paused_by=r["paused_by"],
                      pauses=r["pauses"], activated_by=r["activated_by"], activated_at=r["activated_at"],
                      rolled_back_from=r["rolled_back_from"], ended_at=r["ended_at"], ended_by=r["ended_by"],
                      end_reason=r["end_reason"])


def current(conn: sqlite3.Connection, rule_id: str) -> Activation | None:
    """The rule's active or paused activation, if any."""
    r = conn.execute("SELECT * FROM rule_activations WHERE rule_id = ? AND state <> 'deactivated'",
                     (rule_id,)).fetchone()
    return _activation(r) if r else None


def current_activations(conn: sqlite3.Connection) -> list[Activation]:
    return [_activation(r) for r in conn.execute(
        "SELECT * FROM rule_activations WHERE state <> 'deactivated' ORDER BY rule_id")]


def history(conn: sqlite3.Connection, rule_id: str) -> list[Activation]:
    return [_activation(r) for r in conn.execute(
        "SELECT * FROM rule_activations WHERE rule_id = ? ORDER BY activated_at, id", (rule_id,))]


def rollout_approval(conn: sqlite3.Connection, approval_id: int) -> RolloutApproval | None:
    r = conn.execute("SELECT a.*, ra.* FROM rule_approvals a JOIN rule_rollout_approvals ra "
                     "ON ra.approval_id = a.id WHERE a.id = ?", (approval_id,)).fetchone()
    if r is None:
        return None
    return RolloutApproval(
        approval=Approval(approval_id=r["id"], rule_id=r["rule_id"], revision=r["revision"],
                          revision_hash=r["revision_hash"], level=r["level"], approver=r["approver"],
                          approved_at=r["approved_at"], revoked_at=r["revoked_at"],
                          revoked_reason=r["revoked_reason"]),
        evidence=RolloutEvidence(replay_id=r["replay_id"], shadow_runs=r["shadow_runs"],
                                 forecast=Forecast.model_validate_json(r["forecast_json"]),
                                 evaluation_ref=r["evaluation_ref"]),
        scope=RolloutScope(case_ids=tuple(json.loads(r["case_ids_json"])),
                           subject_refs=tuple(json.loads(r["subject_refs_json"])),
                           max_alerts_per_day=r["max_alerts_per_day"]))


def global_control(conn: sqlite3.Connection) -> GlobalControl:
    r = conn.execute("SELECT * FROM rollout_control WHERE id = 1").fetchone()
    return GlobalControl(paused=bool(r["paused"]), reason=r["reason"], changed_by=r["changed_by"],
                         changed_at=r["changed_at"])


def created_on(conn: sqlite3.Connection, day: date, rule_ref: str | None = None) -> int:
    """Rule alerts created on a UTC day: of one rule revision, or of every rule."""
    if rule_ref is None:
        return conn.execute("SELECT count(*) FROM alerts WHERE rule_ref IS NOT NULL AND substr(created_at, 1, 10) = ?",
                            (day.isoformat(),)).fetchone()[0]
    return conn.execute("SELECT count(*) FROM alerts WHERE rule_ref = ? AND substr(created_at, 1, 10) = ?",
                        (rule_ref, day.isoformat())).fetchone()[0]


def gate(conn: sqlite3.Connection, settings: Settings, rule_id: str, revision: int, day: date) -> Gate:
    act = current(conn, rule_id)
    if act is not None and act.revision != revision:
        act = None
    ra = rollout_approval(conn, act.approval_id) if act else None
    return Gate(activation=act, scope=ra.scope if ra else None, global_paused=global_control(conn).paused,
                global_ceiling=settings.alerts_rule_daily_ceiling,
                created_today=created_on(conn, day, f"{rule_id}@{revision}"),
                global_created_today=created_on(conn, day))


def counts(conn: sqlite3.Connection, rule_id: str, revision: int | None = None) -> list[dict]:
    """Outcome counts per day (created and suppressed by reason) of a rule, optionally of one revision."""
    sql, args = "SELECT * FROM rule_rollout_days WHERE rule_id = ?", [rule_id]
    if revision is not None:
        sql += " AND revision = ?"
        args.append(revision)
    return [dict(r) for r in conn.execute(f"{sql} ORDER BY day, revision, outcome", args)]


def warnings(conn: sqlite3.Connection, *, rule_id: str | None = None, open_only: bool = False,
             limit: int = 200) -> list[OperationalWarning]:
    where, args = [], []
    if rule_id is not None:
        where.append("rule_id = ?")
        args.append(rule_id)
    if open_only:
        where.append("acknowledged_at IS NULL")
    sql = "SELECT * FROM operational_warnings" + (f" WHERE {' AND '.join(where)}" if where else "")
    return [OperationalWarning(warning_id=r["id"], code=r["code"], rule_id=r["rule_id"], revision=r["revision"],
                               activation_id=r["activation_id"], detail=json.loads(r["detail_json"]),
                               created_at=r["created_at"], acknowledged_at=r["acknowledged_at"],
                               acknowledged_by=r["acknowledged_by"])
            for r in conn.execute(f"{sql} ORDER BY id DESC LIMIT ?", (*args, limit))]


# Counting and warnings -----------------------------------------------------------------------------------------

def count(conn: sqlite3.Connection, rule_id: str, revision: int, day: date, outcome: str, n: int = 1) -> None:
    if outcome not in OUTCOMES:
        raise ValueError(outcome)
    if n:
        conn.execute("INSERT INTO rule_rollout_days (rule_id, revision, day, outcome, count) VALUES (?, ?, ?, ?, ?) "
                     "ON CONFLICT (rule_id, revision, day, outcome) DO UPDATE SET count = count + excluded.count",
                     (rule_id, revision, day.isoformat(), outcome, n))


def warn(conn: sqlite3.Connection, dedup_key: str, code: str, detail: dict, *, rule_id: str | None = None,
         revision: int | None = None, activation_id: str | None = None) -> bool:
    """Record one operational warning per dedup key. True when recorded now."""
    cur = conn.execute("INSERT INTO operational_warnings (dedup_key, code, rule_id, revision, activation_id, "
                       "detail_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (dedup_key) DO NOTHING",
                       (dedup_key, code, rule_id, revision, activation_id, json.dumps(detail, sort_keys=True),
                        ts(now_utc())))
    return cur.rowcount == 1


def acknowledge(conn: sqlite3.Connection, actor: str, warning_id: int) -> None:
    cur = conn.execute("UPDATE operational_warnings SET acknowledged_at = ?, acknowledged_by = ? "
                       "WHERE id = ? AND acknowledged_at IS NULL", (ts(now_utc()), actor, warning_id))
    if cur.rowcount != 1:
        raise RuleError(404, "not_found", "no open warning with this id")
    audit(conn, actor, "rollout.warning.ack", "operational_warning", str(warning_id), "acknowledged")


# Changes -------------------------------------------------------------------------------------------------------

def _refuse(conn: sqlite3.Connection, actor: str, action: str, rule_id: str, status: int, code: str,
            message: str) -> RuleError:
    audit(conn, actor, action, "rule", rule_id, code)
    conn.commit()
    return RuleError(status, code, message)


def approve_rollout(conn: sqlite3.Connection, actor: str, rule_id: str, revision: int, reviewed_hash: str,
                    replay_id: str, scope: RolloutScope, evaluation_ref: str | None = None) -> RolloutApproval:
    """Approve exactly the reviewed revision for limited rollout, on recorded replay, forecast and shadow evidence."""
    action = "rule.approve_rollout"
    rev = get_revision(conn, rule_id, revision)
    if rev.author == actor:
        raise _refuse(conn, actor, action, rule_id, 403, "self_approval", "the author of a revision cannot approve it")
    if reviewed_hash != rev.content_hash or not rev.intact():
        raise _refuse(conn, actor, action, rule_id, 409, "hash_mismatch",
                      "the reviewed hash does not match this revision")
    if rev.state != "approved_for_shadow" or rev.live_approval("shadow") is None:
        raise _refuse(conn, actor, action, rule_id, 409, "invalid_state",
                      "only a revision approved for shadow can be approved for limited rollout")
    if rev.live_approval("limited_rollout") is not None:
        raise _refuse(conn, actor, action, rule_id, 409, "already_approved", "already approved for limited rollout")
    found = load_replay(conn, rule_id, revision, replay_id)
    result: ReplayResult | None = found[1] if found else None
    if result is None or result.revision_hash != rev.content_hash:
        raise _refuse(conn, actor, action, rule_id, 409, "replay_required",
                      "name an unexpired replay of this exact revision")
    fc = result.forecast
    if fc.state != "available" or fc.max_per_day is None:
        raise _refuse(conn, actor, action, rule_id, 409, "forecast_unavailable",
                      "the replay has no forecast (insufficient coverage)")
    if fc.max_per_day > scope.max_alerts_per_day:
        raise _refuse(conn, actor, action, rule_id, 409, "forecast_over_budget",
                      "the replay's busiest day exceeds the requested maximum alerts per day")
    shadow_runs = conn.execute("SELECT count(*) FROM rule_shadow_runs WHERE rule_id = ? AND revision = ? AND "
                               "revision_hash = ? AND state = 'evaluated'",
                               (rule_id, revision, rev.content_hash)).fetchone()[0]
    if shadow_runs < 1:
        raise _refuse(conn, actor, action, rule_id, 409, "shadow_results_required",
                      "no evaluated shadow run of this revision yet")
    unknown = [c for c in scope.case_ids if not conn.execute("SELECT 1 FROM cases WHERE id = ?", (c,)).fetchone()]
    if unknown:
        raise _refuse(conn, actor, action, rule_id, 422, "unknown_case", "the scope names a case that does not exist")
    cur = conn.execute("INSERT INTO rule_approvals (rule_id, revision, revision_hash, level, approver, approved_at) "
                       "VALUES (?, ?, ?, 'limited_rollout', ?, ?)",
                       (rule_id, revision, rev.content_hash, actor, ts(now_utc())))
    approval_id = cur.lastrowid
    conn.execute("INSERT INTO rule_rollout_approvals (approval_id, replay_id, shadow_runs, forecast_json, "
                 "evaluation_ref, case_ids_json, subject_refs_json, max_alerts_per_day) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 (approval_id, replay_id, shadow_runs, fc.model_dump_json(), evaluation_ref,
                  json.dumps(list(dict.fromkeys(scope.case_ids))), json.dumps(list(dict.fromkeys(scope.subject_refs))),
                  scope.max_alerts_per_day))
    audit(conn, actor, action, "rule", rule_id, f"limited_rollout:r{revision}")
    out = rollout_approval(conn, approval_id)
    assert out is not None
    return out


def activate(conn: sqlite3.Connection, actor: str, rule_id: str, revision: int,
             daily_ceiling: int | None = None) -> Activation:
    """Activate a revision under its live rollout approval. The ceiling defaults to the approved maximum."""
    action = "rule.activate"
    rev = get_revision(conn, rule_id, revision)
    approval = rev.live_approval("limited_rollout")
    if rev.state == "superseded" or approval is None:
        raise _refuse(conn, actor, action, rule_id, 409, "not_approved_for_rollout",
                      "the revision has no live limited rollout approval")
    if current(conn, rule_id) is not None:
        raise _refuse(conn, actor, action, rule_id, 409, "already_active",
                      "the rule already has an activation; deactivate or roll back first")
    ra = rollout_approval(conn, approval.approval_id)
    assert ra is not None
    ceiling = daily_ceiling or ra.scope.max_alerts_per_day
    if ceiling > ra.scope.max_alerts_per_day:
        raise _refuse(conn, actor, action, rule_id, 422, "ceiling_above_approval",
                      "the daily ceiling exceeds the approved maximum alerts per day")
    return _insert_activation(conn, actor, rev.rule_id, revision, approval.approval_id, ceiling, None)


def _insert_activation(conn: sqlite3.Connection, actor: str, rule_id: str, revision: int, approval_id: int,
                       ceiling: int, rolled_back_from: str | None) -> Activation:
    activation_id = f"act-{uuid.uuid4().hex}"
    conn.execute("INSERT INTO rule_activations (id, rule_id, revision, approval_id, daily_ceiling, state, "
                 "activated_by, activated_at, rolled_back_from) VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?)",
                 (activation_id, rule_id, revision, approval_id, ceiling, actor, ts(now_utc()), rolled_back_from))
    audit(conn, actor, "rule.activate", "rule", rule_id,
          f"r{revision}:ceiling={ceiling}" + (f":rollback_from={rolled_back_from}" if rolled_back_from else ""))
    return _activation(conn.execute("SELECT * FROM rule_activations WHERE id = ?", (activation_id,)).fetchone())


def _current_or_404(conn: sqlite3.Connection, rule_id: str) -> Activation:
    act = current(conn, rule_id)
    if act is None:
        raise RuleError(404, "not_active", "the rule has no current activation")
    return act


def pause(conn: sqlite3.Connection, actor: str, rule_id: str, reason: str) -> Activation:
    """Manual pause of one rule's publisher (no warning: a person chose it). Pausing a paused rule is a no-op."""
    act = _current_or_404(conn, rule_id)
    if conn.execute("UPDATE rule_activations SET state = 'paused', pause_reason = ?, paused_at = ?, paused_by = ?, "
                    "pauses = pauses + 1 WHERE id = ? AND state = 'active'",
                    (reason, ts(now_utc()), actor, act.activation_id)).rowcount:
        audit(conn, actor, "rule.pause", "rule", rule_id, f"r{act.revision}")
    return _current_or_404(conn, rule_id)


def auto_pause(conn: sqlite3.Connection, act: Activation, code: str, detail: dict) -> bool:
    """Pause an active activation automatically and record exactly one operational warning for this pause event.
    False when it was not active (already paused or ended): no second warning."""
    if not conn.execute("UPDATE rule_activations SET state = 'paused', pause_reason = ?, paused_at = ?, "
                        "paused_by = NULL, pauses = pauses + 1 WHERE id = ? AND state = 'active'",
                        (code, ts(now_utc()), act.activation_id)).rowcount:
        return False
    pauses = conn.execute("SELECT pauses FROM rule_activations WHERE id = ?", (act.activation_id,)).fetchone()[0]
    warn(conn, f"activation:{act.activation_id}:pause:{pauses}", code, detail, rule_id=act.rule_id,
         revision=act.revision, activation_id=act.activation_id)
    audit(conn, SYSTEM, "rule.pause", "rule", act.rule_id, f"auto:{code}:r{act.revision}")
    return True


def resume(conn: sqlite3.Connection, actor: str, rule_id: str) -> Activation:
    serialize(conn)  # read the activation and its approval under the write lock: a racing deactivation waits
    act = _current_or_404(conn, rule_id)
    rev = get_revision(conn, rule_id, act.revision)
    live = rev.live_approval("limited_rollout")
    if live is None or live.approval_id != act.approval_id:
        raise _refuse(conn, actor, "rule.resume", rule_id, 409, "not_approved_for_rollout",
                      "the activation's rollout approval is no longer live")
    if act.state == "paused" and conn.execute(
            "UPDATE rule_activations SET state = 'active', pause_reason = NULL, paused_at = NULL, paused_by = NULL "
            "WHERE id = ? AND state = 'paused'", (act.activation_id,)).rowcount == 1:
        audit(conn, actor, "rule.resume", "rule", rule_id, f"r{act.revision}")
    return _current_or_404(conn, rule_id)


def _end(conn: sqlite3.Connection, actor: str, act: Activation, reason: str) -> None:
    conn.execute("UPDATE rule_activations SET state = 'deactivated', ended_at = ?, ended_by = ?, end_reason = ? "
                 "WHERE id = ?", (ts(now_utc()), actor, reason, act.activation_id))


def deactivate(conn: sqlite3.Connection, actor: str, rule_id: str, reason: str = "deactivated") -> Activation:
    """End the current activation. Alerts already created stay; only further creation stops."""
    act = _current_or_404(conn, rule_id)
    _end(conn, actor, act, reason)
    audit(conn, actor, "rule.deactivate", "rule", rule_id, f"r{act.revision}")
    return _activation(conn.execute("SELECT * FROM rule_activations WHERE id = ?", (act.activation_id,)).fetchone())


def rollback(conn: sqlite3.Connection, actor: str, rule_id: str, to_revision: int) -> Activation:
    """End the current activation and reactivate an earlier revision that was activated before and whose rollout
    approval was revoked only by supersession (its hash still verifies). Later revisions are superseded and their
    approvals revoked (reason rolled_back); the target's approvals are reinstated and the whole step audited."""
    action = "rule.rollback"
    target = get_revision(conn, rule_id, to_revision)
    cur = current(conn, rule_id)
    if cur is not None and cur.revision == to_revision:
        raise _refuse(conn, actor, action, rule_id, 409, "already_active", "that revision is the current activation")
    prior = conn.execute("SELECT * FROM rule_activations WHERE rule_id = ? AND revision = ? ORDER BY activated_at "
                         "DESC, id DESC LIMIT 1", (rule_id, to_revision)).fetchone()
    rollout = next((a for a in reversed(target.approvals) if a.level == "limited_rollout"), None)
    shadow = next((a for a in reversed(target.approvals) if a.level == "shadow"), None)
    reinstatable = {None, "superseded", "rolled_back"}
    if (prior is None or rollout is None or shadow is None or not target.intact()
            or rollout.revoked_reason not in reinstatable or shadow.revoked_reason not in reinstatable
            or rollout.revision_hash != target.content_hash or rollout.approval_id != prior["approval_id"]):
        raise _refuse(conn, actor, action, rule_id, 409, "not_rollback_target",
                      "only an earlier activated revision with an intact, supersession-revoked approval")
    now = ts(now_utc())
    if cur is not None:
        _end(conn, actor, cur, "rolled_back")
    conn.execute("UPDATE rule_approvals SET revoked_at = ?, revoked_reason = 'rolled_back' WHERE rule_id = ? AND "
                 "revision <> ? AND revoked_at IS NULL", (now, rule_id, to_revision))
    conn.execute("UPDATE rule_revisions SET state = 'superseded' WHERE rule_id = ? AND revision <> ?",
                 (rule_id, to_revision))
    conn.execute("UPDATE rule_approvals SET revoked_at = NULL, revoked_reason = NULL WHERE id IN (?, ?)",
                 (rollout.approval_id, shadow.approval_id))
    conn.execute("UPDATE rule_revisions SET state = 'approved_for_shadow' WHERE rule_id = ? AND revision = ?",
                 (rule_id, to_revision))
    audit(conn, actor, action, "rule", rule_id,
          f"r{cur.revision if cur else '-'}->r{to_revision}:reinstated={shadow.approval_id},{rollout.approval_id}")
    return _insert_activation(conn, actor, rule_id, to_revision, rollout.approval_id, prior["daily_ceiling"],
                              cur.activation_id if cur else None)


def set_global_pause(conn: sqlite3.Connection, actor: str, paused: bool, reason: str | None = None) -> GlobalControl:
    conn.execute("UPDATE rollout_control SET paused = ?, reason = ?, changed_by = ?, changed_at = ?, "
                 "pauses = pauses + ? WHERE id = 1 AND paused <> ?",
                 (int(paused), reason if paused else None, actor, ts(now_utc()), int(paused), int(paused)))
    audit(conn, actor, "rollout.global", None, None, "paused" if paused else "resumed")
    return global_control(conn)


def auto_global_pause(conn: sqlite3.Connection, code: str, detail: dict) -> bool:
    """Pause every rule publisher automatically, with exactly one operational warning per pause event."""
    if not conn.execute("UPDATE rollout_control SET paused = 1, reason = ?, changed_by = NULL, changed_at = ?, "
                        "pauses = pauses + 1 WHERE id = 1 AND paused = 0", (code, ts(now_utc()))).rowcount:
        return False
    pauses = conn.execute("SELECT pauses FROM rollout_control WHERE id = 1").fetchone()[0]
    warn(conn, f"global:pause:{pauses}", code, detail)
    audit(conn, SYSTEM, "rollout.global", None, None, f"auto:{code}")
    return True


def check_replay(conn: sqlite3.Connection, result: ReplayResult) -> bool:
    """A replay of the currently active revision whose forecast busiest day exceeds its daily ceiling pauses that
    rule's publisher (one warning). Other rules are untouched. True when it paused now."""
    act = current(conn, result.rule_id)
    fc = result.forecast
    if (act is None or act.revision != result.revision or fc.state != "available" or fc.max_per_day is None
            or fc.max_per_day <= act.daily_ceiling):
        return False
    return auto_pause(conn, act, "forecast_over_budget",
                      {"max_per_day": fc.max_per_day, "daily_ceiling": act.daily_ceiling,
                       "examined_days": fc.examined_days})
