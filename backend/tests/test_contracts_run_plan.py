from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from argus.contracts import AnalysisMode, Budgets, Interval, RunPlan, config_hash

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _plan(**overrides):
    data = {
        "run_id": "run-1",
        "purpose": "purpose-a",
        "actor": "actor-a",
        "scope_ref": "scope-1",
        "interval": Interval(start=T0, end=T0 + timedelta(days=1)),
        "source_ids": ("src-1",),
        "modules": ("core",),
        "analysis_mode": AnalysisMode.survey,
        "test": True,
    }
    data.update(overrides)
    return RunPlan(**data)


def test_interval_rejects_naive_datetimes():
    with pytest.raises(ValidationError):
        Interval(start=datetime(2026, 1, 1), end=datetime(2026, 1, 2))


def test_interval_rejects_start_not_before_end():
    with pytest.raises(ValidationError):
        Interval(start=T0, end=T0)
    with pytest.raises(ValidationError):
        Interval(start=T0 + timedelta(hours=1), end=T0)


def test_interval_normalizes_to_utc_and_is_half_open():
    plus2 = timezone(timedelta(hours=2))
    iv = Interval(start=datetime(2026, 1, 1, 2, tzinfo=plus2), end=datetime(2026, 1, 2, 2, tzinfo=plus2))
    assert iv.start == T0 and iv.start.utcoffset() == timedelta(0)
    assert iv.contains(T0)
    assert not iv.contains(iv.end)


def test_budgets_default_to_unset_not_a_policy():
    b = Budgets()
    assert all(v is None for v in b.model_dump().values())


def test_run_plan_is_frozen():
    plan = _plan()
    with pytest.raises(ValidationError):
        plan.purpose = "other"


def test_config_hash_is_stable_and_sensitive():
    a, b = _plan(), _plan()
    assert a.config_hash == b.config_hash
    # subject_ids is left out of the hash while empty, so plans written before the field keep their hash
    # likewise budgets.max_model_requests while unset (05C/07C, added later)
    assert a.config_hash == config_hash(a.model_dump(mode="json", exclude={
        "run_id": True, "config_hash": True, "subject_ids": True, "budgets": {"max_model_requests"}}))
    assert _plan(subject_ids=("subj-a",)).config_hash != a.config_hash
    assert _plan(budgets=Budgets(max_rows=10)).config_hash != a.config_hash
    assert _plan(run_id="run-2").config_hash == a.config_hash


def test_config_hash_ignores_key_order():
    assert config_hash({"a": 1, "b": [1, 2]}) == config_hash({"b": [1, 2], "a": 1})


def test_run_plan_round_trips_and_rejects_tampered_hash():
    plan = _plan()
    assert RunPlan.model_validate_json(plan.model_dump_json()) == plan
    tampered = plan.model_dump(mode="json") | {"config_hash": "0" * 64}
    with pytest.raises(ValidationError):
        RunPlan.model_validate(tampered)


def test_run_plan_requires_explicit_test_flag():
    data = _plan().model_dump(exclude={"test", "config_hash"})
    with pytest.raises(ValidationError):
        RunPlan.model_validate(data)
