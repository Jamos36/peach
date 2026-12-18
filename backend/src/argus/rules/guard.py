"""The single publication guard for rule-originated alerts (Publication policy, D-014, 15C).

`may_publish_rule` is True only for a production request on a production-enabled deployment, for a revision whose
stored hash still matches its definition, that holds a live limited_rollout approval bound to exactly that revision
and hash, and whose rollout gate (argus.rules.rollout.Gate) passes: an active (not paused) activation of that
approval, rule publication not globally paused, a global daily ceiling configured and neither the activation's
daily ceiling nor the global one reached. Draft, proposed, shadow-approved, superseded (edited), tampered,
unactivated, paused and test-mode requests are refused. The alerts publication boundary (argus.alerts.publish)
refuses every rule-originated alert that does not pass this check, and the database refuses an alert row naming a
rule without a live rollout approval and an active activation within its ceiling (migrations 0022, 0030).
"""

import sqlite3
from collections.abc import Callable

from argus.db import now_utc
from argus.settings import Settings

from .rollout import Gate, gate
from .store import Approval, Revision, RuleError, get_revision


def rule_block(settings: Settings, revision: Revision | None, approval: Approval | None, mode: str,
               rollout: Gate | None = None) -> str | None:
    """Why a rule alert cannot be published, or None. `rollout` is the revision's rollout gate state."""
    if mode != "production":
        return "test_mode"
    if not settings.alerts_production_enabled:
        return "production_publication_disabled"
    if revision is None:
        return "rule_unknown"
    if not revision.intact():
        return "revision_hash_mismatch"
    if revision.state == "superseded":
        return "revision_superseded"
    if approval is None or approval.level != "limited_rollout":
        return "rule_not_approved_for_rollout"
    if approval.revoked_at is not None:
        return "approval_revoked"
    if (approval.rule_id, approval.revision, approval.revision_hash) != (
            revision.rule_id, revision.revision, revision.content_hash):
        return "approval_not_for_this_revision"
    act = rollout.activation if rollout else None
    if rollout is None or act is None or act.state == "deactivated" or (act.rule_id, act.revision) != (
            revision.rule_id, revision.revision):
        return "rule_not_activated"
    if act.approval_id != approval.approval_id:
        return "activation_not_for_this_approval"
    if rollout.global_paused:
        return "rule_publication_paused"
    if act.state == "paused":
        return "rule_publisher_paused"
    if rollout.global_ceiling is None:
        return "global_ceiling_unset"
    if rollout.created_today >= act.daily_ceiling:
        return "rule_ceiling_reached"
    if rollout.global_created_today >= rollout.global_ceiling:
        return "global_ceiling_reached"
    return None


def may_publish_rule(settings: Settings, revision: Revision | None, approval: Approval | None, mode: str,
                     rollout: Gate | None = None) -> bool:
    return rule_block(settings, revision, approval, mode, rollout) is None


def parse_ref(rule_ref: str) -> tuple[str, int] | None:
    rule_id, sep, rev = rule_ref.rpartition("@")
    return (rule_id, int(rev)) if sep and rule_id and rev.isdigit() else None


def rule_check(conn: sqlite3.Connection, settings: Settings) -> Callable[[str, str], bool]:
    """`check(rule_ref, mode)` for the alerts publication boundary: loads the revision, its live rollout
    approval and its rollout gate for the current UTC day and applies may_publish_rule."""

    def check(rule_ref: str, mode: str) -> bool:
        parsed = parse_ref(rule_ref)
        if parsed is None:
            return False
        try:
            rev = get_revision(conn, *parsed)
        except RuleError:
            return False
        state = gate(conn, settings, rev.rule_id, rev.revision, now_utc().date())
        return may_publish_rule(settings, rev, rev.live_approval("limited_rollout"), mode, state)

    return check
