"""15B rule model: canonical hashing over thresholds, prompt and model settings; schema validation of definitions
and model output; nested evaluation on inline facts; dedup and cooldown; forecast denominators; the publication
guard. Structural fixtures only (opaque tokens, inline facts)."""

from datetime import UTC, date, datetime, timedelta

import pytest
from pydantic import ValidationError

from argus.rules import (
    Approval,
    Revision,
    RuleDefinition,
    RuleFact,
    content_hash,
    evaluate,
    fire,
    may_publish_rule,
    rule_block,
)
from argus.rules.proposal import validate_output
from argus.rules.replay import forecast
from argus.rules.rollout import Activation, Gate
from argus.settings import Settings

D0 = date(2026, 1, 1)
NOW = datetime(2026, 1, 1, tzinfo=UTC)


def fact(kind="deviation", subject="subj-a", day=0, ref=None, **attrs):
    return RuleFact(kind=kind, subject_ref=subject, day=D0 + timedelta(days=day), attrs=attrs,
                    refs=(ref or f"{kind}-{subject}-{day}",))


def n(d: date) -> int:
    return (d - D0).days


def leaf(kind="deviation", where=(), min_count=1):
    return {"type": "fact", "kind": kind, "where": list(where), "min_count": min_count}


def z_at_least(v):
    return {"field": "robust_z", "op": "abs_gte", "value": v}


def rule(condition=None, **kw) -> RuleDefinition:
    body = {"name": "rule-1", "condition": condition or leaf(where=[z_at_least(3)]), "dedup_by": ["subject", "day"],
            "cooldown_days": 0, "severity_hint": "medium", **kw}
    return RuleDefinition.model_validate(body)


JUDGMENT = {"task": "rules.judgment", "prompt_template": "tpl-1", "prompt_version": "1", "route": "prov-1"}


# Hashing -----------------------------------------------------------------------------------------------------

def test_hash_is_canonical_and_covers_thresholds_prompt_and_model():
    base = rule(judgment=JUDGMENT)
    assert content_hash(base) == content_hash(rule(judgment=dict(reversed(JUDGMENT.items()))))
    assert content_hash(rule(condition=leaf(where=[z_at_least(3)]))) == content_hash(
        rule(condition=leaf(where=[z_at_least(3.0)])))  # 3 and 3.0 are the same threshold
    edits = [rule(condition=leaf(where=[z_at_least(3.5)]), judgment=JUDGMENT),
             rule(judgment={**JUDGMENT, "prompt_version": "2"}),
             rule(judgment={**JUDGMENT, "prompt_template": "tpl-2"}),
             rule(judgment={**JUDGMENT, "route": "prov-2"}),
             rule(judgment={**JUDGMENT, "task": "rules.judgment2"}),
             rule(judgment=JUDGMENT, cooldown_days=1), rule(judgment=JUDGMENT, dedup_by=["subject"]),
             rule()]
    hashes = {content_hash(e) for e in edits}
    assert content_hash(base) not in hashes and len(hashes) == len(edits)


@pytest.mark.parametrize("bad", [
    {"condition": leaf(where=[{"field": "no_such", "op": "eq", "value": "x"}])},  # unknown attribute
    {"condition": leaf(where=[{"field": "robust_z", "op": "contains", "value": "x"}])},  # wrong operator
    {"condition": leaf(where=[{"field": "robust_z", "op": "gte", "value": "x"}])},  # wrong value type
    {"condition": leaf(where=[{"field": "robust_z", "op": "gte", "value": float("nan")}])},
    {"condition": leaf(kind="person_score")},  # unknown kind
    {"condition": {"type": "expr", "code": "__import__('os')"}},  # no expression language
    {"dedup_by": []}, {"dedup_by": ["subject", "subject"]}, {"cooldown_days": -1}, {"severity_hint": "guilty"},
    {"script": "x"},  # unknown fields refused
    {"name": "a\x00b"},
])
def test_invalid_definitions_are_refused(bad):
    with pytest.raises(ValidationError):
        rule(**bad)


def test_nesting_is_bounded():
    c = leaf()
    for _ in range(7):
        c = {"type": "not", "of": c}
    with pytest.raises(ValidationError):
        rule(condition=c)


def test_model_output_is_schema_validated():
    good = rule().model_dump_json()
    assert validate_output(good) == rule()
    with pytest.raises(ValueError):
        validate_output(good[:-1] + ', "on_match": "run"}')
    with pytest.raises(ValueError):
        validate_output("not json")


# Evaluation --------------------------------------------------------------------------------------------------

def test_nested_conditions_on_inline_facts():
    cond = {"type": "all", "of": [
        leaf(where=[z_at_least(3), {"field": "feature", "op": "in", "value": ["events", "unique_resources"]}]),
        {"type": "any", "of": [leaf("command", where=[{"field": "flags", "op": "contains", "value": "encoded_command"}]),
                               leaf("change_point", where=[{"field": "hint", "op": "eq", "value": "activity_change"}])]},
        {"type": "not", "of": leaf("aigov", where=[{"field": "state", "op": "eq", "value": "authorized"}])},
    ]}
    facts = [
        # day 0: z and encoded command -> match
        fact(day=0, robust_z=-4.0, feature="events"), fact("command", day=0, flags=("encoded_command",)),
        # day 1: z and change point, but an authorized aigov fact -> no match
        fact(day=1, robust_z=5.0, feature="events"), fact("change_point", day=1, hint="activity_change"),
        fact("aigov", day=1, state="authorized"),
        # day 2: z too small
        fact(day=2, robust_z=2.0, feature="events"), fact("command", day=2, flags=("encoded_command",)),
        # day 3: command flags alone never satisfy the rule
        fact("command", day=3, flags=("encoded_command",)),
        # day 4: unknown z (None) never passes a threshold
        fact(day=4, robust_z=None, feature="events"), fact("command", day=4, flags=("encoded_command",)),
        # other subject on day 0: wrong feature
        fact(subject="subj-b", day=0, robust_z=9.0, feature="action_rate"),
        fact("command", subject="subj-b", day=0, flags=("encoded_command",)),
    ]
    matches = evaluate(rule(condition=cond).condition, facts)
    assert [(m.subject_ref, n(m.day)) for m in matches] == [("subj-a", 0)]
    assert matches[0].refs == ("deviation-subj-a-0", "command-subj-a-0")


def test_min_count():
    c = rule(condition=leaf(where=[z_at_least(3)], min_count=2)).condition
    assert evaluate(c, [fact(robust_z=3.0, ref="r1")]) == []
    assert len(evaluate(c, [fact(robust_z=3.0, ref="r1"), fact(robust_z=-3.0, ref="r2")])) == 1


def test_dedup_and_cooldown():
    facts = [fact(day=d, robust_z=4.0) for d in (0, 1, 2, 3, 6)] + [fact(subject="subj-b", day=1, robust_z=4.0)]
    defn = rule(cooldown_days=2)
    out = fire(defn, evaluate(defn.condition, facts))
    assert [(m.subject_ref, n(m.day)) for m in out.fired] == [("subj-a", 0), ("subj-b", 1), ("subj-a", 3),
                                                                 ("subj-a", 6)]
    assert [n(m.day) for m in out.cooled] == [1, 2] and out.duplicates == []
    # dedup by subject only: one would-be alert per subject, the rest are duplicates
    per_subject = rule(dedup_by=["subject"])
    out = fire(per_subject, evaluate(per_subject.condition, facts))
    assert len(out.fired) == 2 and len(out.duplicates) == 4
    # cooldown state carries in from earlier runs
    out = fire(defn, evaluate(defn.condition, [fact(day=1, robust_z=4.0)]), {"subj-a": D0})
    assert out.fired == [] and len(out.cooled) == 1


def test_forecast_reports_denominators_and_insufficient_coverage():
    f = forecast([1, 0, 0, 3], min_days=4)
    assert (f.state, f.examined_days, f.mean_per_day, f.median_per_day, f.p95_per_day, f.max_per_day) == (
        "available", 4, 1.0, 0.5, 3.0, 3)
    f = forecast([1, 0], min_days=4)
    assert f.state == "insufficient_coverage" and f.examined_days == 2 and f.mean_per_day is None
    assert forecast([], min_days=1).state == "insufficient_coverage"


# Publication guard -------------------------------------------------------------------------------------------

def revision(state="approved_for_shadow", defn=None, **kw) -> Revision:
    defn = defn or rule()
    return Revision(rule_id="rul-1", revision=2, content_hash=content_hash(defn), definition=defn, origin="analyst",
                    state=state, author="user-a", created_at=NOW, **kw)


def approval(rev: Revision, level="limited_rollout", **kw) -> Approval:
    return Approval(**{"approval_id": 1, "rule_id": rev.rule_id, "revision": rev.revision,
                       "revision_hash": rev.content_hash, "level": level, "approver": "approver-1",
                       "approved_at": NOW, **kw})


ON = Settings(alerts_production_enabled=True)


def gate(rev: Revision, state="active", approval_id=1, ceiling=2, created=0, global_ceiling=10, global_created=0,
         paused=False) -> Gate:
    act = Activation(activation_id="act-1", rule_id=rev.rule_id, revision=rev.revision, approval_id=approval_id,
                     daily_ceiling=ceiling, state=state, activated_by="approver-1", activated_at=NOW,
                     **({"ended_at": NOW} if state == "deactivated" else {}))
    return Gate(activation=act, scope=None, global_paused=paused, global_ceiling=global_ceiling,
                created_today=created, global_created_today=global_created)


def test_may_publish_rule_needs_rollout_approval_of_the_exact_revision_production_and_not_test():
    rev = revision()
    assert may_publish_rule(ON, rev, approval(rev), "production", gate(rev))  # the only passing combination (15C)
    assert rule_block(ON, rev, approval(rev), "test") == "test_mode"
    assert rule_block(Settings(), rev, approval(rev), "production") == "production_publication_disabled"
    assert rule_block(ON, rev, None, "production") == "rule_not_approved_for_rollout"
    for state in ("draft", "proposed"):
        assert not may_publish_rule(ON, revision(state), None, "production")
    assert rule_block(ON, rev, approval(rev, level="shadow"), "production") == "rule_not_approved_for_rollout"
    assert rule_block(ON, rev, approval(rev, revoked_at=NOW), "production") == "approval_revoked"
    edited = revision(defn=rule(cooldown_days=1))  # an edit: same rule, new definition and hash
    assert rule_block(ON, edited, approval(rev), "production") == "approval_not_for_this_revision"
    assert rule_block(ON, revision("superseded"), approval(rev), "production") == "revision_superseded"
    tampered = rev.model_copy(update={"definition": rule(cooldown_days=5)})
    assert rule_block(ON, tampered, approval(rev), "production") == "revision_hash_mismatch"
    assert rule_block(ON, None, None, "production") == "rule_unknown"


def test_may_publish_rule_needs_an_active_activation_within_ceilings_and_no_pause():
    rev, ok = revision(), approval(revision())
    assert rule_block(ON, rev, ok, "production") == "rule_not_activated"  # approved but never activated
    assert rule_block(ON, rev, ok, "production", gate(rev, state="deactivated")) == "rule_not_activated"
    assert rule_block(ON, rev, ok, "production", gate(rev, approval_id=9)) == "activation_not_for_this_approval"
    assert rule_block(ON, rev, ok, "production", gate(rev, paused=True)) == "rule_publication_paused"
    assert rule_block(ON, rev, ok, "production", gate(rev, state="paused")) == "rule_publisher_paused"
    assert rule_block(ON, rev, ok, "production", gate(rev, global_ceiling=None)) == "global_ceiling_unset"
    assert rule_block(ON, rev, ok, "production", gate(rev, created=2)) == "rule_ceiling_reached"
    assert rule_block(ON, rev, ok, "production", gate(rev, global_created=10)) == "global_ceiling_reached"
    assert rule_block(Settings(), rev, ok, "production", gate(rev)) == "production_publication_disabled"
