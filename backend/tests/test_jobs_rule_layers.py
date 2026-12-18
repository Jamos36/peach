"""21B-M3: rule shadow evaluation and rule rollout run inside jobs only while their modules are available. With
`rules` disabled a job leaves no shadow rows and creates no rule alert; with `alerts` disabled shadow still runs but
rollout does not. Structural fixtures only (reuses the 15C rollout fixture: inline deviations for a tmp job)."""

from types import SimpleNamespace

import test_alerts_rollout as rollout
from test_alerts_rollout import ON, active_rule, live_run, n_rows

from argus.jobs.runners import ALERTS_CAPABILITY, RULES_CAPABILITY, build_runners, with_rule_layers
from argus.pipeline import KIND as SINGLE
from argus.registry import ModuleRegistry
from argus.settings import Settings
from argus.worker import Outcome, Runner

env = rollout.env  # the 15C fixture
ALL = frozenset({RULES_CAPABILITY, ALERTS_CAPABILITY})


def _fresh_job(e):
    """An activated rule whose job has not been shadow-evaluated or rolled out yet."""
    rid = active_rule(e)
    live_run(e)
    with e.db.transaction() as conn:
        conn.execute("DELETE FROM rule_shadow_days")  # one job only: its days
        for table in ("rule_shadow_samples", "rule_shadow_cooldowns", "rule_shadow_runs", "rule_rollout_jobs"):
            conn.execute(f"DELETE FROM {table} WHERE job_id = ?", (e.job,))
    return rid


def _run(e, capabilities):
    inner = Runner(run=lambda ctx: Outcome.complete())
    runner = with_rule_layers(inner, e.db, ON, capabilities, publisher=lambda: e.spy)
    ctx = SimpleNamespace(job_id=e.job, log=lambda *a, **kw: None)
    assert runner.run(ctx).state.value == "complete"


def test_disabled_rules_module_evaluates_nothing(env):
    _fresh_job(env)
    _run(env, frozenset({ALERTS_CAPABILITY}))
    assert n_rows(env, "rule_shadow_runs") == 0 and n_rows(env, "rule_rollout_jobs") == 0
    assert n_rows(env, "alerts") == 0 and env.spy.calls == []


def test_disabled_alerts_module_keeps_shadow_but_creates_no_rule_alert(env):
    _fresh_job(env)
    _run(env, frozenset({RULES_CAPABILITY}))
    assert n_rows(env, "rule_shadow_runs") == 1
    assert n_rows(env, "rule_rollout_jobs") == 0 and n_rows(env, "alerts") == 0


def test_both_modules_available_run_shadow_and_rollout(env):
    _fresh_job(env)
    _run(env, ALL)
    assert n_rows(env, "rule_shadow_runs") == 1 and n_rows(env, "alerts") == 2


def test_build_runners_follows_the_registry(tmp_path):
    s = Settings(state_dir=tmp_path / "state", config_dir=tmp_path / "config", scratch_dir=tmp_path / "scratch")
    from argus.db import Database
    db = Database(s.database_path)
    db.migrate()
    off = build_runners(s, db, binder=lambda ctx, source_id: None)  # default settings: no optional module
    on_settings = s.model_copy(update={"enabled_modules": frozenset({"analytics", "rules", "alerts"})})
    on = build_runners(on_settings, db, binder=lambda ctx, source_id: None,
                       registry=ModuleRegistry.resolve(settings=on_settings))
    assert off[SINGLE].run.__qualname__ != on[SINGLE].run.__qualname__
    assert "with_rollout" in on[SINGLE].run.__qualname__ and "with_shadow" not in off[SINGLE].run.__qualname__
