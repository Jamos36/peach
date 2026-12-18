"""Versioned detection rules (15B): definitions, revisions, approvals, replay, forecast and shadow evaluation.

    rev = create_rule(conn, actor, RuleDefinition(...))           # draft revision, content-hashed
    propose(conn, actor, rule_id, rev.revision)                     # analyst asks for review
    approve_shadow(conn, approver, rule_id, revision, reviewed_hash)  # approver, not the author, exact hash
    replay(conn, rev, job_ids, discovery_config, min_forecast_days=N)  # counts per day + forecast; no alerts
    approve_rollout / activate / pause / resume / rollback        # 15C limited rollout (argus.rules.rollout)
    may_publish_rule(settings, rev, approval, mode, gate)           # the only rule publication gate

Publication policy: no rule raises or publishes an alert here. Shadow evaluation records would-be alerts as counts
and a bounded reference sample. Rule-originated alerts (created only by argus.alerts.rollout) need a limited_rollout
approval of the exact revision, an active activation within its ceilings, no global pause, a production-enabled
deployment, a non-test run and production mode.
"""

from .evaluate import Firing, Match, RuleFact, evaluate, fire
from .guard import may_publish_rule, rule_block, rule_check
from .model import (
    FIELDS,
    All,
    Any_,
    Fact,
    ModelJudgment,
    Not,
    RuleDefinition,
    TechniqueRef,
    Test,
    canonical,
    content_hash,
)
from .store import (
    Approval,
    Revision,
    RuleError,
    approve_shadow,
    create_rule,
    get_revision,
    list_rules,
    new_revision,
    propose,
    revisions,
    shadow_revisions,
)

__all__ = ["FIELDS", "All", "Any_", "Approval", "Fact", "Firing", "Match", "ModelJudgment", "Not", "Revision",
           "RuleDefinition", "RuleError", "RuleFact", "TechniqueRef", "Test", "approve_shadow", "canonical",
           "content_hash", "create_rule", "evaluate", "fire", "get_revision", "list_rules", "may_publish_rule",
           "new_revision", "propose", "revisions", "rule_block", "rule_check", "shadow_revisions"]
