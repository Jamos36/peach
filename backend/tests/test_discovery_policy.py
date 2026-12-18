"""08B coverage policies and stage accounting: policy objects, denominators per stage, the exhaustive label only for
a complete run, partial with reasons otherwise, and model review counted apart from machine processing.
Structural fixtures only: opaque tokens and a handful of inline rows."""

import json

import pytest
from test_discovery_api import ANALYTICS, API, CONFIG, at, candidates, dev, make_env, reviewed

from argus.analytics import ChangeConfig
from argus.analytics.store import store
from argus.contracts import AnalysisMode, Interval, RunPlan
from argus.db import ts
from argus.discovery.coverage import (
    REQUIRED,
    CoverageConfig,
    CoveragePolicy,
    Stage,
    account,
    label,
    resolve_policy,
)
from argus.discovery.exploration import ExplorationConfig

CHANGES = ChangeConfig(min_segment_days=3, min_support=3, min_abs_change=5, min_effect=3, max_change_points=5,
                       max_bridge_gap_days=1, context_days=1, min_peer_subjects=2, telemetry_share=0.5)
EXPLORE = ExplorationConfig(max_windows=2, min_events=1, strata=("weekday",), review_max=1, seed=7)


def plan(mode: AnalysisMode) -> RunPlan:
    return RunPlan(run_id="run-1", purpose="p", actor="a", scope_ref="scope-1", subject_ids=("subj-a",),
                   interval=Interval(start=at(0), end=at(2)), source_ids=("src-1",), modules=("discovery",),
                   analysis_mode=mode, test=True)


# Policy objects -------------------------------------------------------------------------------------------

def test_builtin_policies_follow_the_planner_modes():
    survey = resolve_policy(plan(AnalysisMode.survey), None, False)
    assert survey.detail == "aggregate" and Stage.normalization not in survey.stages
    deep = resolve_policy(plan(AnalysisMode.deep), None, True)
    assert deep.detail == "nonzero" and set(REQUIRED) <= set(deep.stages) and Stage.llm_review in deep.stages
    full = resolve_policy(plan(AnalysisMode.exhaustive), CoverageConfig(exploration=EXPLORE), False)
    assert full.detail == "all" and Stage.exploration_sampling in full.stages
    assert Stage.sequence_mining not in full.stages and Stage.semantic_retrieval not in full.stages
    assert full.version == "coverage/1" and full.requested is AnalysisMode.exhaustive


def test_custom_policy_declares_its_explicit_stage_list_and_parameters_are_hashed():
    cfg = CoverageConfig(custom_stages=(Stage.retrieval, Stage.features, Stage.semantic_retrieval))
    custom = resolve_policy(plan(AnalysisMode.custom), cfg, True)
    assert custom.stages == (Stage.retrieval, Stage.features, Stage.semantic_retrieval)
    assert custom.detail == "nonzero"
    other = resolve_policy(plan(AnalysisMode.custom), cfg.model_copy(update={"exploration": EXPLORE}), True)
    assert other.parameters_hash != custom.parameters_hash


# Label rule -----------------------------------------------------------------------------------------------

def complete_stages(policy: CoveragePolicy) -> list:
    return [account(s, True, "units", eligible=4, processed=4) for s in policy.stages]


def test_exhaustive_label_only_when_every_declared_stage_is_complete():
    p = resolve_policy(plan(AnalysisMode.exhaustive), None, False)
    lab, complete, reasons = label(p, "complete", tuple(complete_stages(p)))
    assert (lab, complete, reasons) == ("exhaustive", True, ())


@pytest.mark.parametrize(("change", "reason"), [
    ({"eligible": None, "reason": "window_truncated"}, "unknown_denominator:normalization:window_truncated"),
    ({"truncated": True}, "truncated:normalization"),
    ({"processed": 3, "skipped": {"invalid_rows": 1}}, "skipped:normalization:invalid_rows=1"),
    ({"processed": 3}, "incomplete:normalization:3/4"),
    ({"sampled": 2}, "sampled:normalization"),
])
def test_any_gap_makes_the_run_partial_with_reasons(change, reason):
    p = resolve_policy(plan(AnalysisMode.exhaustive), None, False)
    stages = [a if a.stage is not Stage.normalization else
              account(Stage.normalization, True, "events", **{"eligible": 4, "processed": 4, **change})
              for a in complete_stages(p)]
    lab, complete, reasons = label(p, "complete", tuple(stages))
    assert lab == "partial" and not complete and reason in reasons


def test_job_state_and_non_exhaustive_policies_are_partial():
    p = resolve_policy(plan(AnalysisMode.exhaustive), None, False)
    assert label(p, "partial", tuple(complete_stages(p)))[2] == ("job_state:partial",)
    deep = resolve_policy(plan(AnalysisMode.deep), None, False)
    lab, complete, reasons = label(deep, "complete", tuple(complete_stages(deep)))
    assert lab == "partial" and complete and reasons == ("policy_not_exhaustive:deep",)
    survey = resolve_policy(plan(AnalysisMode.survey), None, False)
    assert "stage_not_declared:normalization" in label(survey, "complete", tuple(complete_stages(survey)))[2]


def test_review_stages_are_sampled_but_not_machine_processing():
    p = resolve_policy(plan(AnalysisMode.exhaustive), CoverageConfig(exploration=EXPLORE), True)
    stages = [account(s, True, "units", eligible=4, processed=4) if s not in (Stage.exploration_sampling,
                                                                             Stage.llm_review)
              else account(s, True, "windows", eligible=10, processed=2, sampled=2) for s in p.stages]
    assert {a.kind for a in stages if a.sampled is not None} == {"review"}
    assert label(p, "complete", tuple(stages))[0] == "exhaustive"


# Accounting from the job's records ------------------------------------------------------------------------

def set_plan(e, mode: AnalysisMode, state: str = "complete") -> None:
    with e.db.transaction() as conn:
        raw = json.loads(conn.execute("SELECT plan_json FROM jobs WHERE id = ?", (e.job,)).fetchone()[0])
        p = RunPlan.model_validate({**raw, "analysis_mode": mode.value, "config_hash": ""})
        conn.execute("UPDATE jobs SET plan_json = ?, plan_hash = ?, state = ? WHERE id = ?",
                     (p.model_dump_json(), p.config_hash, state, e.job))


def day_windows(e, days=range(10), events=2, **meta) -> None:
    """Replace the job's checkpoints with one committed detailed window per day, subj-a examined."""
    with e.db.transaction() as conn:
        conn.execute("DELETE FROM checkpoints WHERE job_id = ?", (e.job,))
        for d in days:
            m = {"events": events, "invalid_rows": 0, "source_rejected": 0, "subjects": 1, "subjects_incomplete": 0,
                 "truncated": False, **meta}
            conn.execute("INSERT INTO checkpoints (job_id, source_id, window_start, window_end, committed_at, "
                         "meta_json) VALUES (?, 'src-1', ?, ?, ?, ?)",
                         (e.job, ts(at(d)), ts(at(d + 1)), ts(at(0)), json.dumps(m)))
            conn.execute("INSERT INTO checkpoint_subjects (job_id, source_id, window_start, subject_ref, state, "
                         "events) VALUES (?, 'src-1', ?, 'subj-a', 'examined', ?)", (e.job, ts(at(d)), events))


def analytics(e, *deviations, changes=True) -> None:
    store(e.db, e.job, ANALYTICS.model_copy(update={"changes": CHANGES if changes else None}),
          deviations or (dev(3, 1.0),))


def report(e, user="user-a"):
    r = e.c.get(f"{API}/investigations/{e.job}/coverage-policy", headers=e.h[user])
    assert r.status_code == 200, r.json()
    return r.json()


def stage(body, name):
    return next(s for s in body["stages"] if s["stage"] == name)


@pytest.fixture
def env(tmp_path):
    e = make_env(tmp_path)
    e.app.state.discovery_config = CONFIG.model_copy(update={"review": None})
    return e


def test_complete_exhaustive_run_is_labeled_exhaustive(env):
    set_plan(env, AnalysisMode.exhaustive)
    day_windows(env)
    analytics(env)
    body = report(env)
    assert body["label"] == "exhaustive" and body["reasons"] == [] and body["policy_complete"]
    assert (stage(body, "retrieval")["eligible"], stage(body, "retrieval")["processed"]) == (10, 10)
    assert (stage(body, "normalization")["eligible"], stage(body, "normalization")["processed"]) == (20, 20)
    assert (stage(body, "features")["eligible"], stage(body, "features")["processed"]) == (10, 10)
    assert stage(body, "semantic_retrieval")["state"] == "unavailable"
    assert stage(body, "semantic_retrieval")["reason"] == "route_not_configured"
    assert body["sampled_stages"] == [] and body["policy_recorded"] is False


def values(node, path=()):
    if isinstance(node, dict):
        for k, v in node.items():
            yield from values(v, (*path, k))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from values(v, (*path, i))
    else:
        yield path, node


@pytest.mark.parametrize("damage", ["truncated", "missing_day", "unknown_counts", "job_partial", "no_changes"])
def test_partial_run_cannot_be_described_as_exhaustive(env, damage):
    set_plan(env, AnalysisMode.exhaustive, "partial" if damage == "job_partial" else "complete")
    if damage == "truncated":
        day_windows(env, truncated=True)
    elif damage == "missing_day":
        day_windows(env, days=[d for d in range(10) if d != 4])
    elif damage == "unknown_counts":
        day_windows(env, events=None)
    else:
        day_windows(env)
    analytics(env, changes=damage != "no_changes")
    body = report(env)
    assert body["label"] == "partial" and body["reasons"]
    # the only field equal to "exhaustive" is the requested policy, never a statement about this run
    assert [p for p, v in values(body) if v == "exhaustive"] == [("policy", "requested")]
    expected = {"truncated": "truncated:normalization",
                "missing_day": "skipped:retrieval:not_committed=1",
                "unknown_counts": "unknown_denominator:normalization:window_counts_not_recorded",
                "job_partial": "job_state:partial",
                "no_changes": "stage_not_run:change_detection:not_configured"}[damage]
    assert expected in body["reasons"]
    if damage == "missing_day":
        assert stage(body, "normalization")["eligible"] is None and stage(body, "features")["skipped"] == {
            "not_committed": 1}


def test_aggregate_windows_are_counted_not_normalized(env):
    set_plan(env, AnalysisMode.survey)
    day_windows(env, events=3, examined_by_aggregate=True)
    analytics(env)
    body = report(env)
    norm = stage(body, "normalization")
    assert norm["declared"] is False and norm["eligible"] == 30 and norm["processed"] == 0
    assert norm["skipped"] == {"aggregate_only": 30}
    assert body["machine"]["events_counted_by_aggregate"] == 30 and body["machine"]["events_processed"] == 0
    assert body["label"] == "partial" and "policy_not_exhaustive:survey" in body["reasons"]


def test_unknown_stays_unknown_without_analytics_or_counts(env):
    set_plan(env, AnalysisMode.deep)
    body = report(env)  # make_env's one checkpoint carries no counts or per-subject coverage
    assert stage(body, "normalization")["eligible"] is None
    assert stage(body, "features")["eligible"] is None
    assert stage(body, "baseline")["state"] == "not_run" and stage(body, "baseline")["eligible"] is None


def test_llm_review_is_reported_separately_from_machine_processing(tmp_path):
    e = make_env(tmp_path)
    set_plan(e, AnalysisMode.exhaustive)
    day_windows(e)
    store(e.db, e.job, ANALYTICS.model_copy(update={"changes": CHANGES}), (dev(3, 4.0), dev(4, 3.5), dev(8, 9.0)))
    cid = candidates(e).json()["candidates"][0]["candidate"]["candidate_id"]
    assert reviewed(e, cid).json()["state"] == "complete"
    body = report(e)
    cand = next(c for c in body["model_review"] if c["label"] == "candidate")
    assert cand == {"label": "candidate", "eligible": 1, "reviewed": 1, "not_complete": {},
                    "events_shown_to_model": 2}
    assert body["machine"]["events_processed"] == 20  # pipeline count, not what the model saw
    llm = stage(body, "llm_review")
    assert llm["kind"] == "review" and llm["sampled"] == 1 and llm["processed"] == 1
    assert "llm_review" in body["sampled_stages"]
    assert stage(body, "candidate_ranking")["kind"] == "machine"


def test_coverage_policy_is_case_scoped(env):
    assert env.c.get(f"{API}/investigations/{env.job}/coverage-policy", headers=env.h["user-b"]).status_code == 404
