"""08B bounded exploration: ordinary-looking periods sampled under a recorded, reproducible policy (seed, strata,
denominators), never inside a candidate window, reviewed like candidates but labeled exploration. Structural
fixtures only: opaque tokens and a handful of inline rows."""

import asyncio
from datetime import date, timedelta

import pytest
from test_discovery_api import (
    ANALYTICS,
    API,
    CONFIG,
    Script,
    ScriptedInference,
    at,
    candidates,
    dev,
    final,
    good,
    make_env,
)
from test_discovery_policy import day_windows, set_plan

from argus.analytics.store import store
from argus.contracts import AnalysisMode, Interval, RunPlan
from argus.discovery.background import record_coverage, review_job, with_review
from argus.discovery.candidates import Candidate
from argus.discovery.coverage import CoverageConfig
from argus.discovery.exploration import ExplorationConfig, Unit, derived_seed, draw
from argus.inference.scheduler import CallContext, JobBudget, Scheduler, UsageLedger
from argus.inference.scoped import open_scope
from argus.worker import Outcome, Runner

D0 = date(2026, 1, 1)


def units(sources=("src-1", "src-2"), days=range(10), events=2) -> list[Unit]:
    return [Unit(subject_ref="subj-a", source_id=s, day=D0 + timedelta(days=d), events=events)
            for s in sources for d in days]


def cand(lo: int, hi: int) -> Candidate:
    start = CONFIG_START + timedelta(days=lo)
    return Candidate.model_construct(subject_ref="subj-a", period=Interval(start=start, end=start + timedelta(
        days=hi - lo + 1)))


CONFIG_START = dev(0, 1.0).period.start


def cfg(**kw) -> ExplorationConfig:
    return ExplorationConfig(**{"max_windows": 4, "min_events": 1, "strata": ("weekday", "source"), "review_max": 1,
                                "seed": 11, **kw})


def test_sample_is_bounded_reproducible_recorded_and_excludes_candidates():
    a = draw("job-1", "run-1", units(), 3, [cand(3, 4)], cfg())
    b = draw("job-1", "run-1", list(reversed(units())), 3, [cand(3, 4)], cfg())
    assert a == b and len(a.windows) == 4
    assert a.eligible == 16 and a.excluded_candidate == 4 and a.excluded_not_examined == 3
    assert sum(s.eligible for s in a.strata) == 16 and sum(s.sampled for s in a.strata) == 4
    assert a.seed == 11 and a.seed_source == "config" and a.method == "stratified_round_robin/1"
    days = {w.period.start.date() for w in a.windows}
    assert not days & {D0 + timedelta(days=3), D0 + timedelta(days=4)}
    assert {w.label for w in a.windows} == {"exploration"}
    assert len({w.stratum for w in a.windows}) == 4  # round-robin: one per stratum before any repeats


def test_seed_is_derived_from_the_run_when_unset_and_changes_the_draw():
    a = draw("job-1", "run-1", units(), 0, [], cfg(seed=None, max_windows=3, strata=()))
    assert a.seed == derived_seed("run-1") and a.seed_source == "run_id"
    draws = {tuple(w.window_id for w in draw("job-1", "run-1", units(), 0, [], cfg(seed=s, max_windows=3,
                                                                                    strata=())).windows)
             for s in range(5)}
    assert len(draws) > 1


def test_min_events_and_small_pools():
    s = draw("job-1", "run-1", units(sources=("src-1",), days=range(2), events=0), 0, [], cfg(min_events=1))
    assert s.eligible == 0 and s.excluded_below_min_events == 2 and s.windows == ()
    s = draw("job-1", "run-1", units(sources=("src-1",), days=range(2)), 0, [], cfg(max_windows=10))
    assert len(s.windows) == 2 == s.eligible


# Job integration ------------------------------------------------------------------------------------------

EXPLORE = CoverageConfig(exploration=ExplorationConfig(max_windows=2, min_events=1, strata=("weekday",),
                                                       review_max=1, seed=3))


@pytest.fixture
def env(tmp_path):
    e = make_env(tmp_path)
    set_plan(e, AnalysisMode.deep)
    day_windows(e)
    store(e.db, e.job, ANALYTICS, (dev(3, 4.0), dev(4, 3.5), dev(8, 9.0)))
    e.cfg = CONFIG.model_copy(update={"coverage": EXPLORE})
    e.app.state.discovery_config = e.cfg
    return e


def plan_of(e) -> tuple[RunPlan, str]:
    with e.db.transaction() as conn:
        row = conn.execute("SELECT case_id, plan_json FROM jobs WHERE id = ?", (e.job,)).fetchone()
    return RunPlan.model_validate_json(row["plan_json"]), row["case_id"]


def test_background_pass_records_policy_and_sample_without_a_model(env):
    no_review = env.cfg.model_copy(update={"review": None})
    ran = []

    class Ctx:
        job_id, plan = env.job, plan_of(env)[0]

        def log(self, *a, **k):
            ran.append(a)

    runner = with_review(Runner(run=lambda ctx: Outcome.complete(), needs_scratch=False), env.db,
                         env.app.state.settings, config=lambda: no_review)
    assert runner.run(Ctx()).state.value == "complete" and env.calls == 0
    body = env.c.get(f"{API}/investigations/{env.job}/exploration", headers=env.h["user-a"]).json()
    assert body["state"] == "available" and len(body["windows"]) == 2
    assert body["sample"]["eligible"] == 7 and body["sample"]["excluded_candidate"] == 3  # days 3, 4 and 8
    cand_days = {"2026-01-04", "2026-01-05", "2026-01-09"}
    assert not {w["window"]["period"]["start"][:10] for w in body["windows"]} & cand_days
    policy = env.c.get(f"{API}/investigations/{env.job}/coverage-policy", headers=env.h["user-a"]).json()
    assert policy["policy_recorded"] is True and "exploration_sampling" in policy["sampled_stages"]
    expl = next(s for s in policy["stages"] if s["stage"] == "exploration_sampling")
    assert (expl["eligible"], expl["sampled"], expl["sampling"]) == (7, 2, {"method": "stratified_round_robin/1",
                                                                           "seed": 3})


def test_exploration_windows_are_reviewed_and_labeled_apart_from_candidates(env):
    plan, case_id = plan_of(env)
    sample = record_coverage(env.db, env.job, plan, env.cfg)
    day = (sample.windows[0].period.start - at(0)).days
    svc = ScriptedInference(Script(*good().steps, [final(day, [])]))  # candidate review, then the exploration one
    svc.providers = tuple(p.model_copy(update={"max_concurrent": 2, "max_queued": 4}) for p in svc.providers)
    svc.scheduler = Scheduler()

    def opener():
        with env.db.transaction() as conn:
            return open_scope(conn, plan, case_id, env.app.state.settings, factory=env.app.state.adapter_factory,
                              job_id=env.job)

    call = CallContext.background(env.job, UsageLedger(env.db, env.job, JobBudget.from_plan(plan)))
    out = asyncio.run(review_job(env.db, env.job, env.cfg, svc, opener, call, sample.windows[:1]))
    assert out.reviewed == 2  # top-1 candidate and one exploration window
    body = env.c.get(f"{API}/investigations/{env.job}/exploration", headers=env.h["user-a"]).json()
    first, second = body["windows"]
    assert first["review"]["state"] == "complete" and second["review"]["state"] == "outside_review_bound"
    assert first["window"]["label"] == "exploration"
    ids = {c["candidate"]["candidate_id"] for c in candidates(env).json()["candidates"]}
    assert first["window"]["window_id"] not in ids
    with env.db.transaction() as conn:
        kinds = dict(conn.execute("SELECT candidate_id, json_extract(review_json, '$.kind') FROM discovery_reviews "
                                  "WHERE job_id = ?", (env.job,)).fetchall())
    assert kinds[first["window"]["window_id"]] == "exploration" and sorted(kinds.values()) == ["candidate",
                                                                                               "exploration"]
    policy = env.c.get(f"{API}/investigations/{env.job}/coverage-policy", headers=env.h["user-a"]).json()
    by = {c["label"]: c for c in policy["model_review"]}
    assert by["exploration"]["reviewed"] == 1 and by["exploration"]["eligible"] == 1
    assert by["candidate"]["reviewed"] == 1


def test_draw_route_records_and_is_deterministic(env):
    url = f"{API}/investigations/{env.job}/exploration"
    assert env.c.get(url, headers=env.h["user-a"]).json()["state"] == "not_drawn"
    a = env.c.post(url, headers=env.h["user-a"]).json()
    b = env.c.post(url, headers=env.h["user-a"]).json()
    assert a["state"] == "available" and a["sample"] == b["sample"]
    assert env.c.post(url, headers=env.h["user-b"]).status_code == 404
    env.app.state.discovery_config = CONFIG
    assert env.c.get(url, headers=env.h["user-a"]).json()["state"] == "exploration_unset"


def test_exploration_records_expire_with_the_run(env):
    record_coverage(env.db, env.job, plan_of(env)[0], env.cfg)
    with env.db.transaction() as conn:
        conn.execute("DELETE FROM checkpoints WHERE job_id = ?", (env.job,))
        assert conn.execute("SELECT count(*) FROM discovery_coverage WHERE job_id = ?", (env.job,)).fetchone()[0] == 0
