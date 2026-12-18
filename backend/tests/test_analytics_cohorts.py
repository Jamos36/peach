"""06C optional behavior-derived peer context. Structural fixtures only: opaque tokens, a few inline rows.

Config values here are explicit test values (P-007), not policy."""

import json
from datetime import UTC, date, datetime, timedelta

import polars as pl
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from argus.analytics import (
    Z_SCALE,
    AnalyticsConfig,
    CohortConfig,
    Feature,
    PeerLabel,
    analyze_features,
    peer_context,
)
from argus.analytics.store import store
from argus.app import create_app
from argus.auth import create_session, create_user
from argus.cases import create_case
from argus.contracts import RunPlan
from argus.jobs import create_job
from argus.jobs.runners import AnalyticsSiteConfig
from argus.pipeline import Features
from argus.pipeline.features import ACTION_DAYS, PROCESS_DAYS, SUBJECT_DAYS
from argus.settings import Settings

D0 = date(2026, 1, 5)
COHORT = {"min_subjects": 3, "min_covered_days": 3, "min_shared_features": 1, "k": 2, "max_distance": 5.0,
          "min_peer_support": 2}
# events per day 0..4; None = the day's window was not examined (a gap)
SERIES = {"subj-a": [10, 10, 10, 10, 10], "subj-b": [11, 13, 11, 13, 11], "subj-c": [12, 14, 12, None, 12],
          "subj-d": [100] * 5, "subj-e": [105] * 5, "subj-f": [7]}


def at(day: int) -> datetime:
    return datetime(D0.year, D0.month, D0.day, tzinfo=UTC) + timedelta(days=day)


def features(series=SERIES) -> Features:
    rows = []
    for subj, values in series.items():
        for day, ev in enumerate(values):
            ok = ev is not None
            rows.append(("src-1", at(day), at(day + 1), subj, ev, ev, ev, [], "examined" if ok else "unknown",
                         None if ok else "timeout", "detailed", None, None))
    return Features(subject_days=pl.DataFrame(rows, schema=SUBJECT_DAYS, orient="row"),
                    action_days=pl.DataFrame([], schema=ACTION_DAYS), expired_windows=(),
                    process_days=pl.DataFrame([], schema=PROCESS_DAYS))


def cfg(cohorts=COHORT) -> AnalyticsConfig:
    return AnalyticsConfig(lookback_days=28, min_support=3, comparison="all_days",
                           cohorts=None if cohorts is None else CohortConfig(**cohorts))


def peers(series=SERIES, **over):
    config = cfg(COHORT | over)
    return peer_context(analyze_features(features(series), config), config.cohorts)


def sets(result):
    return {p.subject_ref: p for p in result.peer_sets}


def comp(result, subj, day, feature=Feature.events):
    found = [c for c in result.comparisons if c.subject_ref == subj and c.period.start == at(day)
             and c.feature == feature]
    assert len(found) == 1, found
    return found[0]


def test_knn_peer_sets_are_deterministic_nearest_within_distance():
    a, b = peers(), peers()
    assert a == b
    s = sets(a)
    assert [p.subject_ref for p in s["subj-a"].peers] == ["subj-b", "subj-c"]
    assert [p.subject_ref for p in s["subj-b"].peers] == ["subj-a", "subj-c"]  # tie on distance: by id
    assert s["subj-a"].peers[0].distance == pytest.approx(Z_SCALE * 1 / 2)  # events median 10 vs 11, MAD 2
    assert s["subj-a"].eligibility == "eligible" and s["subj-a"].size == 2
    assert s["subj-a"].profile_features == ("events", "unique_resources")
    assert s["subj-a"].comparable_subjects == 5
    assert "profile_features_flat_dropped=1" in s["subj-a"].limitations  # distinct_applications: MAD 0
    # far apart behavior is not a peer: d has only e within max_distance -> limited
    assert [p.subject_ref for p in s["subj-d"].peers] == ["subj-e"]
    assert s["subj-d"].eligibility == "limited" and s["subj-d"].reasons == ("fewer_peers_than_k",)


def test_eligibility_reasons():
    s = sets(peers())
    assert s["subj-f"].eligibility == "ineligible" and s["subj-f"].reasons == ("insufficient_coverage",)
    assert s["subj-f"].peers == () and s["subj-f"].size == 0
    s = sets(peers(max_distance=0.01))
    assert s["subj-a"].reasons == ("no_peer_within_distance",)
    s = sets(peers(min_shared_features=3))  # only two profile features remain
    assert {p.reasons for p in s.values()} >= {("no_peer_within_distance",)}


def test_too_few_subjects_gives_no_peer_context_with_reason():
    r = peers({k: SERIES[k] for k in ("subj-a", "subj-b", "subj-f")})
    s = sets(r)
    assert s["subj-a"].reasons == s["subj-b"].reasons == ("too_few_subjects",)
    assert s["subj-a"].comparable_subjects == 2
    assert r.comparisons == ()


def test_peer_comparison_robust_z_and_coverage_limited_days():
    r = peers()
    c0 = comp(r, "subj-a", 0)  # peers b=11, c=12: median 11.5, MAD 0.5
    assert c0.label is PeerLabel.scored and c0.peer_support == 2 and c0.coverage_share == 1
    assert (c0.peer_median, c0.peer_mad) == (11.5, 0.5)
    assert c0.robust_z == pytest.approx(Z_SCALE * (10 - 11.5) / 0.5)
    assert c0.peers_compared == ("subj-b", "subj-c") and c0.eligibility == "eligible" and c0.peer_set_size == 2
    c3 = comp(r, "subj-a", 3)  # c's day 3 was not examined: excluded and reported, never zero
    assert c3.peers_compared == ("subj-b",) and c3.peer_support == 1 and c3.coverage_share == 0.5
    assert [(g.subject_ref, g.reason) for g in c3.peers_excluded] == [("subj-c", "unknown:timeout")]
    assert c3.label is PeerLabel.limited_peer_support and c3.robust_z is None
    assert c3.peer_median == 13 and c3.abs_diff == -3
    assert {"peers_excluded=1", "peer_support_below_min"} <= set(c3.limitations)
    assert not [x for x in r.comparisons if x.subject_ref == "subj-c" and x.period.start == at(3)]


def test_flat_peers_get_no_z():
    c = comp(peers(min_peer_support=1), "subj-d", 0)  # single peer e=105: MAD 0
    assert c.label is PeerLabel.flat_peers and c.robust_z is None and c.abs_diff == -5
    assert "fewer_peers_than_k" in c.limitations and c.eligibility == "limited"


def test_peers_only_from_run_subjects():
    subset = {k: SERIES[k] for k in ("subj-a", "subj-b", "subj-c", "subj-f")}
    r = peers(subset)
    run = set(subset)
    assert {p.subject_ref for p in r.peer_sets} == run
    assert {q.subject_ref for p in r.peer_sets for q in p.peers} <= run
    assert {s for c in r.comparisons for s in (*c.peers_compared, *(g.subject_ref for g in c.peers_excluded))} <= run


def test_individual_results_unchanged_with_or_without_peers():
    plain = analyze_features(features(), cfg(None))
    with_peers = analyze_features(features(), cfg())
    frames = [with_peers.days.clone(), with_peers.values.clone(), with_peers.deviations.clone()]
    result = peer_context(with_peers, with_peers.config.cohorts)
    assert result.comparisons
    assert [f.equals(g) for f, g in zip(frames, [with_peers.days, with_peers.values, with_peers.deviations],
                                        strict=True)] == [True] * 3
    assert [r.model_dump_json() for r in plain.records()] == [r.model_dump_json() for r in with_peers.records()]



@pytest.fixture
def api(tmp_path):
    s = Settings(state_dir=tmp_path / "state", scratch_dir=tmp_path / "scratch", worker_in_process=False,
                 enabled_modules=frozenset({"analytics"}))  # 21B-M1: analytics routes are module-gated
    app = create_app(s)
    e = type("Env", (), {})()
    e.db, e.c, e.h = app.state.db, TestClient(app), {}
    with e.db.transaction() as conn:
        create_user(conn, "admin-1", "testpass0001", {"admin"})  # leaves first-run setup mode
        for name in ("user-a", "user-b"):
            uid = create_user(conn, name, "testpass0001", {"analyst"})
            e.h[name] = {"Authorization": f"Bearer {create_session(conn, uid, timedelta(hours=1))}"}
            if name == "user-a":
                e.uid = uid
        e.case = create_case(conn, "case-1", owner_id=e.uid)
    return e


def _job(e, run_id: str) -> str:
    plan = RunPlan(run_id=run_id, purpose="purpose-a", actor="user-a", scope_ref="scope-1",
                   subject_ids=tuple(SERIES), interval={"start": at(0), "end": at(5)}, source_ids=("src-1",),
                   modules=("core", "analytics"), analysis_mode="survey", test=True)
    with e.db.transaction() as conn:
        row, _ = create_job(conn, e.case, plan, e.uid, f"key-{run_id}", kind="planned")
        conn.execute("INSERT INTO checkpoints (job_id, source_id, window_start, window_end, committed_at) "
                     "VALUES (?, 'src-1', ?, ?, ?)", (row["id"], at(0).isoformat(), at(5).isoformat(),
                                                       at(5).isoformat()))
    return row["id"]


def test_stored_individual_results_identical_and_peers_endpoint(api):
    e = api
    plain = analyze_features(features(), cfg(None))
    with_peers = analyze_features(features(), cfg())
    result = peer_context(with_peers, with_peers.config.cohorts)
    jobs = {"plain": _job(e, "run-1"), "peers": _job(e, "run-2")}
    store(e.db, jobs["plain"], plain.config, plain.records())
    store(e.db, jobs["peers"], with_peers.config, with_peers.records(), peers=result)

    def get(job, path="peers", user="user-a", **params):
        return e.c.get(f"/api/v1/investigations/{job}/{path}", params=params, headers=e.h[user])

    devs = {k: get(j, "deviations").json() for k, j in jobs.items()}
    assert devs["plain"]["deviations"] == devs["peers"]["deviations"] != []
    assert get(jobs["plain"]).json()["state"] == "cohorts_unset"
    body = get(jobs["peers"], subject_ref="subj-a", feature="events").json()
    assert body["state"] == "available" and body["run"]["peer_sets"] == 6
    assert [p["subject_ref"] for p in body["peer_sets"]] == ["subj-a"]
    assert body["total"] == len(body["comparisons"]) == 5
    assert body["comparisons"][0]["eligibility"] == "eligible" and body["comparisons"][0]["peer_set_size"] == 2
    every = get(jobs["peers"]).json()
    assert {p["subject_ref"]: p["eligibility"] for p in every["peer_sets"]}["subj-f"] == "ineligible"
    assert get(jobs["peers"], user="user-b").status_code == 404
    with e.db.transaction() as conn:
        conn.execute("DELETE FROM checkpoints WHERE job_id = ?", (jobs["peers"],))
        for t in ("analytics_peer_sets", "analytics_peer_comparisons"):
            assert conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] == 0
    assert get(jobs["peers"]).json()["peer_sets"] == []


def test_hr_attributes_are_rejected_not_ignored():
    fields = set(CohortConfig.model_fields) | set(AnalyticsConfig.model_fields)
    assert not fields & {"job_title", "title", "department", "role", "manager", "team"}
    for bad in ("job_title", "department", "role", "Team"):
        with pytest.raises(ValidationError, match="not peer inputs"):
            CohortConfig(**COHORT, **{bad: "x"})
        with pytest.raises(ValidationError, match="not analytics inputs"):
            AnalyticsConfig(lookback_days=28, min_support=3, **{bad: "x"})
    site = {"approved": True, "approved_by": "ref-1", "version": "v1",
            "config": {"lookback_days": 28, "min_support": 3, "cohorts": COHORT | {"job_title": "x"}}}
    with pytest.raises(ValidationError):
        AnalyticsSiteConfig.model_validate_json(json.dumps(site))
    site["config"]["cohorts"] = COHORT
    assert AnalyticsSiteConfig.model_validate_json(json.dumps(site)).config.cohorts == CohortConfig(**COHORT)


def test_cohort_config_has_no_defaults():
    with pytest.raises(ValidationError):
        CohortConfig()
    assert all(f.is_required() for f in CohortConfig.model_fields.values())
