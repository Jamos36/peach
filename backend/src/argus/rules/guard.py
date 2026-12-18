"""The single publication guard for rule-originated alerts (Publication policy, D-014).

`may_publish_rule` is True only for a production request on a production-enabled deployment, for a revision whose
stored hash still matches its definition and that holds a live limited_rollout approval (15C) bound to exactly
that revision and hash. Draft, proposed, shadow-approved, superseded (edited), tampered and test-mode requests are
refused. No limited_rollout approval can be created before 15C, so today nothing passes. The alerts publication
boundary (argus.alerts.publish) refuses every rule-originated alert that does not pass this check, and the
database refuses an alert row naming a rule without such an approval (migration 0022).
"""

import sqlite3
from collections.abc import Callable

from argus.settings import Settings

from .store import Approval, Revision, RuleError, get_revision


def rule_block(settings: Settings, revision: Revision | None, approval: Approval | None, mode: str) -> str | None:
    """Why a rule alert cannot be published, or None."""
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
    return None


def may_publish_rule(settings: Settings, revision: Revision | None, approval: Approval | None, mode: str) -> bool:
    return rule_block(settings, revision, approval, mode) is None


def parse_ref(rule_ref: str) -> tuple[str, int] | None:
    rule_id, sep, rev = rule_ref.rpartition("@")
    return (rule_id, int(rev)) if sep and rule_id and rev.isdigit() else None


def rule_check(conn: sqlite3.Connection, settings: Settings) -> Callable[[str, str], bool]:
    """`check(rule_ref, mode)` for the alerts publication boundary: loads the revision and its live rollout
    approval and applies may_publish_rule."""

    def check(rule_ref: str, mode: str) -> bool:
        parsed = parse_ref(rule_ref)
        if parsed is None:
            return False
        try:
            rev = get_revision(conn, *parsed)
        except RuleError:
            return False
        return may_publish_rule(settings, rev, rev.live_approval("limited_rollout"), mode)

    return check
