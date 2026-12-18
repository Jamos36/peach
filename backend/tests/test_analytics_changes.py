"""06B change points, before/after windows, seasonal calendars and context. Tiny inline series, opaque tokens.

Config values here are explicit test values (P-007), not policy."""

from datetime import UTC, date, datetime, timedelta

import polars as pl
import pytest

from argus.aigov import GrantRecord
from argus.analytics import (
    Z_SCALE,
    AnalyticsConfig,
    ChangeConfig,
    ChangeInputs,
    Feature,
    Hint,
    Label,
    SeasonalCalendar,
    WorkloadRecord,
    analyze_features,
    compare,
    detect,
)
from argus.contracts import Interval
from argus.identity import Directory, MembershipRecord
from argus.pipeline import Features
from argus.pipeline.features import ACTION_DAYS, PROCESS_DAYS, SUBJECT_DAYS

D0 = date(2026, 1, 5)  # a Monday
ONE = timedelta(days=1)
LOW = [10, 12, 14, 10, 12, 14, 12]  # median 12, MAD 2
HIGH = [30, 32, 34, 30, 32, 34, 32]  # median 32, MAD 2
STEP = LOW + HIGH  # level shift on day 7


def at(day: int, hour: int = 0) -> datetime:
    return datetime(D0.year, D0.month, D0.day, tzinfo=UTC) + timedelta(days=day, hours=hour)


def day(n: int) -> date:
    return D0 + n * ONE


def rows(values, subj="subj-a", src="src-1", first=0, versions=None, gaps=(), by=None):
    """One examined day per value starting at `first`; days in `gaps` are partial (not examined)."""
    out = []
    for i, v in enumerate(values):
        d = first + i
        gap = d in gaps
        out.append((src, at(d), at(d + 1), subj, None if gap else v, v, None if gap else v,
                    [versions(d) if versions else "map-1:1"], "partial" if gap else "examined",
                    "page_limit" if gap else None, (by(d) if by else "detailed"), None, None))
    return out


def feats(*parts) -> Features:
    sd = pl.DataFrame([r for p in parts for r in p], schema=SUBJECT_DAYS, orient="row")
    return Features(subject_days=sd, action_days=pl.DataFrame(schema=ACTION_DAYS), expired_windows=(),
                    process_days=pl.DataFrame(schema=PROCESS_DAYS))


def changes_cfg(**kw) -> ChangeConfig:
    return ChangeConfig(**({"min_segment_days": 3, "min_support": 3, "min_abs_change": 5, "min_effect": 3,
                            "max_change_points": 3, "max_bridge_gap_days": 1, "context_days": 2,
                            "min_peer_subjects": 3, "telemetry_share": 0.6, "features": (Feature.events,)} | kw))


def cfg(calendar=None, **kw) -> AnalyticsConfig:
    return AnalyticsConfig(lookback_days=28, min_support=3, comparison="all_days", calendar=calendar,
                           changes=changes_cfg(**kw))


def analyze(*parts, config=None, interval=None):
    return analyze_features(feats(*parts), config or cfg(), interval)


def points(result, subj="subj-a"):
    return [p for p in result.change_points if p.subject_ref == subj]


def dev(result, n: int, subj="subj-a"):
    found = [r for r in result.deviations if r.subject_ref == subj and r.feature == Feature.events
             and r.period.start == at(n)]
    assert len(found) == 1
    return found[0]


# --- change points ----------------------------------------------------------------------------------------------

def test_step_series_gives_one_change_point_on_the_exact_day_with_exact_windows():
    r = detect(analyze(rows(STEP)))
    [p] = points(r)
    assert p.day == day(7) and p.method == "l1_binary_segmentation"
    assert p.before.days == tuple(day(i) for i in range(7)) and p.before.values == tuple(LOW)
    assert p.after.days == tuple(day(i) for i in range(7, 14)) and p.after.values == tuple(HIGH)
    assert (p.before.n, p.before.median, p.before.mad) == (7, 12, 2)
    assert (p.after.n, p.after.median, p.after.mad) == (7, 32, 2)
    assert p.before.period == Interval(start=at(0), end=at(7)) and p.after.period == Interval(start=at(7), end=at(14))
    assert p.abs_change == 20 and p.effect == pytest.approx(Z_SCALE * 20 / 2)
    assert p.gap_days_between == 0 and p.support_labels == () and p.before.covered_share == 1
    # a single subject and no records nearby: nothing distinguishes telemetry from activity
    assert p.classification_hint is Hint.undetermined and p.context == ()
    assert "insufficient_peers:1" in p.hint_reasons


@pytest.mark.parametrize("values", [[10, 12, 14] * 5, [10] * 14, [10, 14, 11, 13, 12, 10, 14, 11, 13, 12, 10, 14]])
def test_flat_or_noisy_within_tolerance_series_has_no_change_point(values):
    assert detect(analyze(rows(values))).change_points == ()


def test_min_support_and_segment_length_bound_where_a_split_can_fall():
    # a shift on the last day alone cannot be reported with min_support 3
    assert detect(analyze(rows(LOW + LOW + [40]))).change_points == ()


def test_gaps_are_listed_between_windows_never_bridged_silently():
    values = LOW[:5] + [0, 0, 0] + HIGH[:6]  # days 5..7 are partial windows: gaps, not zeros
    r = detect(analyze(rows(values, gaps={5, 6, 7})))
    [p] = points(r)
    assert p.day == day(8) and p.before.days[-1] == day(4)
    assert p.gap_days_between == 3 and [g.day for g in p.between] == [day(5), day(6), day(7)]
    assert {g.reason for g in p.between} == {"partial:page_limit"}
    assert {"spans_gap", "coverage_hole"} <= set(p.support_labels)
    assert "label:coverage_hole" in p.hint_reasons
    assert 0 not in p.before.values + p.after.values
    # the source as a whole had no coverage on those days: resumed coverage is a telemetry change
    assert p.classification_hint is Hint.telemetry_change and "telemetry:coverage_resumed" in p.hint_reasons


def test_gap_inside_a_window_is_listed_with_its_reason():
    r = detect(analyze(rows(STEP, subj="subj-a"), rows([5] * 14, subj="subj-b", gaps={3})))
    [p] = points(r)
    assert p.before.gaps == () and p.after.gaps == ()
    b = compare([d for d in r.deviations if d.subject_ref == "subj-b" and d.feature == Feature.events], day(7), 7, 7)
    assert [(g.day, g.reason) for g in b.before.gaps] == [(day(3), "partial:page_limit")]
    assert b.before.n == 6 and b.before.covered_share == pytest.approx(6 / 7)


# --- before / after -------------------------------------------------------------------------------------------

def test_before_after_comparison_stats_are_exact_and_inspectable():
    r = detect(analyze(rows(STEP)))
    series = [d for d in r.deviations if d.feature == Feature.events]
    c = compare(series, day(7), 4, 3)
    assert c.before.days == (day(3), day(4), day(5), day(6)) and c.before.values == (10, 12, 14, 12)
    assert c.before.median == 12 and c.before.mad == 1  # |-2|, 0, 2, 0 -> 1
    assert c.after.days == (day(7), day(8), day(9)) and (c.after.median, c.after.mad) == (32, 2)
    assert c.abs_change == 20 and c.effect == pytest.approx(Z_SCALE * 20 / (2.5 ** 0.5))
    # days outside the job's records are listed, not invented
    edge = compare(series, day(12), 2, 4)
    assert [(g.day, g.reason) for g in edge.after.gaps] == [(day(14), "no_record"), (day(15), "no_record")]
    assert edge.after.n == 2


# --- context and classification hints ---------------------------------------------------------------------------

def test_documented_access_change_appears_beside_the_change_point_and_the_deviation():
    directory = Directory((), [MembershipRecord(subject_id="subj-a", group="proj-1", kind="project",
                                                effective_from=at(6, 9), authority="dir-export-1")])
    grants = [GrantRecord(principal="proj-1", principal_kind="group", target_kind="model", target="cat-1",
                          effective_from=at(7, 2), authority="grants-1"),
              GrantRecord(principal="subj-a", principal_kind="subject", target_kind="route", target="route-1",
                          effective_from=at(1), effective_to=at(2), authority="grants-1")]
    r = detect(analyze(rows(STEP)), ChangeInputs(directory=directory, grants=grants))
    [p] = points(r)
    ctx = [(e.kind.value, e.type, e.at, e.detail, e.authority) for e in p.context]
    assert ctx == [("access_change", "granted", at(6, 9), "project:proj-1", "dir-export-1"),
                   ("access_change", "granted", at(7, 2), "grant model:cat-1 via group proj-1", "grants-1")]
    assert p.classification_hint is Hint.access_change_context
    d7 = dev(r, 7)
    assert d7.label is Label.scored and d7.robust_z > 3
    assert [e.detail for e in d7.context] == ["project:proj-1", "grant model:cat-1 via group proj-1"]
    assert d7.classification_hint is Hint.access_change_context
    assert "access:granted@2026-01-11" in d7.hint_reasons
    # records outside +-context_days are not attached; all stay in the job context
    assert all(e.detail != "grant route:route-1" for e in p.context)
    assert {e.type for e in r.context if e.detail == "grant route:route-1"} == {"granted", "revoked"}


def test_source_onboarding_gives_a_telemetry_hint():
    # the job covers days 0..15 but the source's first covered day is 3 (within context_days of the change)
    r = detect(analyze(rows([10, 12, 14, 12] + HIGH, first=3), interval=Interval(start=at(0), end=at(16)),
                       config=cfg(context_days=4)))
    [p] = points(r)
    assert p.day == day(7)
    onboard = [e for e in p.context if e.type == "source_first_covered"]
    assert [(e.at, e.source_id, e.authority) for e in onboard] == [(at(3), "src-1", "job_coverage")]
    assert p.classification_hint is Hint.telemetry_change
    assert "telemetry:source_first_covered" in p.hint_reasons


def test_same_day_change_across_most_subjects_of_a_source_is_a_telemetry_hint():
    parts = [rows(STEP, subj=s) for s in ("subj-a", "subj-b", "subj-c")] + [rows([20] * 14, subj="subj-d")]
    r = detect(analyze(*parts))
    assert {p.subject_ref for p in r.change_points} == {"subj-a", "subj-b", "subj-c"}
    for p in r.change_points:
        assert p.classification_hint is Hint.telemetry_change
        assert "peers_shifted:3/4" in p.hint_reasons
        assert [e.detail for e in p.context if e.type == "source_wide_shift"] == ["events: 3/4 subjects"]
    assert any(e.type == "source_wide_shift" for e in r.context)


def test_a_change_only_one_subject_shows_against_stable_peers_is_an_activity_hint():
    parts = [rows(STEP)] + [rows(LOW + LOW, subj=s) for s in ("subj-b", "subj-c", "subj-d")]
    r = detect(analyze(*parts))
    [p] = r.change_points
    assert p.classification_hint is Hint.activity_change and "peers_stable:1/4" in p.hint_reasons


def test_mapping_version_change_gives_a_telemetry_hint():
    r = detect(analyze(rows(STEP, versions=lambda d: "map-1:1" if d < 7 else "map-1:2")))
    [p] = points(r)
    [m] = [e for e in p.context if e.type == "mapping_version_change"]
    assert m.at == at(7) and m.detail == "map-1:1 -> map-1:2"
    assert p.classification_hint is Hint.telemetry_change


def test_examination_method_change_is_telemetry_context():
    r = detect(analyze(rows(STEP, by=lambda d: "detailed" if d < 7 else "aggregate")))
    [p] = points(r)
    assert [e.detail for e in p.context if e.type == "examined_by_change"] == ["detailed -> aggregate"]
    assert p.classification_hint is Hint.telemetry_change


def test_workload_record_is_shown_beside_without_changing_values():
    w = WorkloadRecord(label="quarter-close", effective_from=at(6), effective_to=at(9), authority="cal-1")
    r = detect(analyze(rows(STEP)), ChangeInputs(workload=[w]))
    [p] = points(r)
    assert [(e.kind.value, e.detail) for e in p.context] == [("workload", "quarter-close")]
    assert "workload:quarter-close" in p.hint_reasons and p.after.values == tuple(HIGH)


def test_without_context_or_peers_deviations_are_undetermined():
    r = detect(analyze(rows(STEP)))
    hints = {d.classification_hint for d in r.deviations}
    assert hints == {Hint.undetermined}
    assert dev(r, 0).hint_reasons == ("not_notable:cold_start",)
    assert "no_context" not in dev(r, 7).hint_reasons and "insufficient_peers:1" in dev(r, 7).hint_reasons


def test_deviation_hints_do_not_look_ahead_at_later_telemetry():
    # the mapping changes on day 10, after the shift on day 7
    r = detect(analyze(rows(STEP + [32, 32], versions=lambda d: "map-1:1" if d < 10 else "map-1:2")))
    d7, d10 = dev(r, 7), dev(r, 10)
    assert d7.context == () and d7.classification_hint is Hint.undetermined
    assert [e.type for e in d10.context] == ["mapping_version_change"]


# --- seasonality ------------------------------------------------------------------------------------------------

def test_calendar_days_use_their_own_prior_days_and_are_reported():
    cal = SeasonalCalendar(version="cal-v1", authority="site-cal-1", dates={"holiday": (day(3), day(10))},
                           monthly={"month_end": (-1,)})
    values = [10] * 27
    r = detect(analyze(rows(values), config=cfg(calendar=cal)))
    d10, d11, d26 = dev(r, 10), dev(r, 11), dev(r, 26)  # day 26 is 2026-01-31
    assert d10.baseline.comparator == "calendar:holiday" and d10.baseline.comparable_days == (day(3),)
    assert d10.baseline.calendar_version == "cal-v1"
    assert d11.baseline.comparator == "all_days"
    assert day(3) not in d11.baseline.comparable_days and day(10) not in d11.baseline.comparable_days
    assert max(d11.baseline.comparable_days) < day(11)  # never the target day or later
    assert d26.baseline.comparator == "calendar:month_end" and d26.baseline.support == 0


def test_calendar_days_are_excluded_from_change_points_and_listed():
    cal = SeasonalCalendar(version="cal-v1", authority="site-cal-1", dates={"holiday": (day(4),)})
    values = list(STEP)
    values[4] = 0  # holiday dip
    r = detect(analyze(rows(values), config=cfg(calendar=cal)))
    [p] = points(r)
    assert p.day == day(7) and day(4) not in p.before.days
    assert [(g.day, g.reason) for g in p.before.gaps] == [(day(4), "calendar:holiday")]
    assert "calendar_excluded" in p.support_labels and "gaps_in_windows" not in p.support_labels


def test_calendar_validation():
    with pytest.raises(ValueError):
        SeasonalCalendar(version="v", authority="a", monthly={"m": (0,)})


def test_detect_requires_change_configuration():
    a = analyze_features(feats(rows(STEP)), AnalyticsConfig(lookback_days=28, min_support=3, comparison="all_days"))
    with pytest.raises(ValueError):
        detect(a)


# --- in a job: stored change points and context, /changes and /compare ------------------------------------------

API = "/api/v1"
PROV = {"adapter": "fake", "adapter_version": "0", "retrieved_at": at(0).isoformat()}
COUNTS = [1, 1, 1, 1, 1, 4, 4, 4, 4, 4]  # events per day: shift on day 5


class _Adapter:
    async def stream_pages(self, request):
        from argus.contracts import CoverageRecord, CoverageState, NormalizedEvent, Page, PageCounts

        evs = tuple(NormalizedEvent.model_validate({
            "source_id": "src-1", "timestamp": (at(d) + timedelta(minutes=i)).isoformat(),
            "timestamp_precision": "second", "subject_ref": "subj-a", "resource": "res-1", "action": "act-1",
            "mapping_version": "map-1:1", "provenance": PROV}) for d, n in enumerate(COUNTS) for i in range(n))
        rows_ = tuple(e for e in evs if request.interval.contains(e.timestamp))
        yield Page(events=rows_, counts=PageCounts(returned=len(rows_), rejected=0), resumable=True,
                   truncated=False, coverage=(CoverageRecord(source_id="src-1", subject_ref="subj-a",
                                                             interval=request.interval, stage="retrieval",
                                                             state=CoverageState.examined),))

    async def cancel(self, run_id):
        pass


@pytest.fixture
def env(tmp_path):
    from fastapi.testclient import TestClient

    from argus.app import create_app
    from argus.auth import create_session, create_user
    from argus.cases import create_case
    from argus.settings import Settings

    s = Settings(state_dir=tmp_path / "state", scratch_dir=tmp_path / "scratch", worker_in_process=False,
                 enabled_modules=frozenset({"analytics"}),  # 21B-M1: analytics routes are module-gated
                 scratch_quota_bytes=10_000_000, scratch_total_bytes=20_000_000, pipeline_memory_bytes=50_000_000,
                 pipeline_batch_rows=50)
    app = create_app(s)
    e = type("Env", (), {})()
    e.s, e.db, e.c, e.h = s, app.state.db, TestClient(app), {}
    with e.db.transaction() as conn:
        create_user(conn, "admin-1", "testpass0001", {"admin"})
        for name in ("user-a", "user-b"):
            uid = create_user(conn, name, "testpass0001", {"analyst"})
            e.h[name] = {"Authorization": f"Bearer {create_session(conn, uid, timedelta(hours=1))}"}
            e.uid = getattr(e, "uid", uid)
        e.case = create_case(conn, "case-1", owner_id=e.uid)
    return e


def _job(e, run_id: str, config, inputs=None) -> str:
    from argus.analytics import with_analysis
    from argus.contracts import JobState, RunPlan
    from argus.jobs import create_job, set_state
    from argus.pipeline import KIND, SourceBinding, run
    from argus.worker import Runner, Worker

    plan = RunPlan(run_id=run_id, purpose="purpose-a", actor="user-a", scope_ref="scope-1", subject_ids=("subj-a",),
                   interval={"start": at(0), "end": at(10)}, source_ids=("src-1",), modules=("core", "analytics"),
                   analysis_mode="survey", test=True)
    with e.db.transaction() as conn:
        row, _ = create_job(conn, e.case, plan, e.uid, f"key-{run_id}", kind=KIND)
        for target in (JobState.estimated, JobState.queued):
            set_state(conn, row["id"], target)

    def base(ctx):
        return run(ctx, e.s, lambda c, src: SourceBinding(_Adapter(), ("subj-a",), ("resource", "action")))

    if not hasattr(e, "worker"):
        e.worker = Worker(e.s, e.db, {})
        assert e.worker.startup()
    e.worker.runners = {KIND: with_analysis(Runner(run=base), lambda: config, e.db, lambda: inputs)}
    e.worker.run_once()
    return row["id"]


JOB_CFG = AnalyticsConfig(lookback_days=7, min_support=2, comparison="all_days",
                          changes=changes_cfg(min_abs_change=2, min_effect=1))
JOB_INPUTS = ChangeInputs(directory=Directory((), [MembershipRecord(
    subject_id="subj-a", group="proj-1", kind="project", effective_from=at(5, 8), authority="dir-export-1")]))


def test_job_stores_change_points_and_members_compare_both_windows(env):
    e = env
    job_id = _job(e, "run-1", JOB_CFG, JOB_INPUTS)
    r = e.c.get(f"{API}/investigations/{job_id}/changes", headers=e.h["user-a"])
    assert r.status_code == 200, r.json()
    body = r.json()
    assert body["state"] == "available" and body["run"]["change_points"] == body["total"] == 1
    assert body["run"]["changes"]["min_abs_change"] == 2
    [p] = body["changes"]
    assert p["day"] == "2026-01-10" and p["before"]["values"] == [1] * 5 and p["after"]["values"] == [4] * 5
    assert p["classification_hint"] == "access_change_context"
    assert [(c["type"], c["detail"], c["authority"]) for c in p["context"]] == [
        ("granted", "project:proj-1", "dir-export-1")]
    # the deviation on that day carries the same documented access change
    devs = e.c.get(f"{API}/investigations/{job_id}/deviations", params={"feature": "events"},
                   headers=e.h["user-a"]).json()["deviations"]
    assert [c["detail"] for c in devs[5]["context"]] == ["project:proj-1"]

    q = {"feature": "events", "subject": "subj-a", "source": "src-1", "anchor": "2026-01-10T13:00:00+02:00",
         "before": 3, "after": 2}
    c = e.c.get(f"{API}/investigations/{job_id}/compare", params=q, headers=e.h["user-a"])
    assert c.status_code == 200, c.json()
    cmp_ = c.json()["comparison"]
    assert cmp_["anchor"] == "2026-01-10"
    assert cmp_["before"]["days"] == ["2026-01-07", "2026-01-08", "2026-01-09"] and cmp_["before"]["median"] == 1
    assert cmp_["after"]["days"] == ["2026-01-10", "2026-01-11"] and cmp_["after"]["median"] == 4
    assert cmp_["abs_change"] == 3 and cmp_["effect"] is None
    assert [x["detail"] for x in cmp_["context"]] == ["project:proj-1"]

    assert e.c.get(f"{API}/investigations/{job_id}/changes", headers=e.h["user-b"]).status_code == 404
    assert e.c.get(f"{API}/investigations/{job_id}/compare", params=q, headers=e.h["user-b"]).status_code == 404
    bad = e.c.get(f"{API}/investigations/{job_id}/compare", params=q | {"anchor": "2026-01-10T13:00:00"},
                  headers=e.h["user-a"])
    assert bad.status_code == 422
    missing = e.c.get(f"{API}/investigations/{job_id}/compare", params=q | {"subject": "subj-z"},
                      headers=e.h["user-a"])
    assert missing.status_code == 404

    with e.db.transaction() as conn:
        conn.execute("DELETE FROM checkpoints WHERE job_id = ?", (job_id,))
        assert conn.execute("SELECT count(*) FROM analytics_changes").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM analytics_context").fetchone()[0] == 0
    gone = e.c.get(f"{API}/investigations/{job_id}/changes", headers=e.h["user-a"]).json()
    assert gone["state"] == "expired" and gone["changes"] == []


def test_job_without_change_configuration_reports_changes_unset(env):
    e = env
    job_id = _job(e, "run-2", AnalyticsConfig(lookback_days=7, min_support=2, comparison="all_days"))
    body = e.c.get(f"{API}/investigations/{job_id}/changes", headers=e.h["user-a"]).json()
    assert body["state"] == "changes_unset" and body["changes"] == []
    q = {"feature": "events", "subject": "subj-a", "source": "src-1", "anchor": "2026-01-10", "before": 2, "after": 2}
    c = e.c.get(f"{API}/investigations/{job_id}/compare", params=q, headers=e.h["user-a"]).json()
    assert c["state"] == "changes_unset" and c["comparison"]["after"]["values"] == [4, 4]
