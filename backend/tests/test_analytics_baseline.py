"""06A daily features, baselines and deviations. Structural fixtures only: opaque tokens, a few inline rows.

Config values here are explicit test values (P-007), not policy."""

import math
from datetime import UTC, date, datetime, timedelta

import polars as pl
import pytest

from argus.analytics import (
    UNCLASSIFIED,
    Z_SCALE,
    AnalyticsConfig,
    Feature,
    Label,
    analyze_features,
    normalize_application,
)
from argus.contracts import Interval
from argus.pipeline import Features
from argus.pipeline.features import ACTION_DAYS, PROCESS_DAYS, SUBJECT_DAYS

D0 = date(2026, 1, 5)  # a Monday
H = timedelta(hours=1)


def at(day: int, hour: int = 0) -> datetime:
    return datetime(D0.year, D0.month, D0.day, tzinfo=UTC) + timedelta(days=day, hours=hour)


def subject_days(rows) -> pl.DataFrame:
    """rows: dicts with day, events and optional state, reason, start_h, end_h, uniq, by, subj, src."""
    out = []
    for r in rows:
        state = r.get("state", "examined")
        ok = state == "examined"
        ev = r.get("events")
        out.append((r.get("src", "src-1"), at(r["day"], r.get("start_h", 0)), at(r["day"], r.get("end_h", 24)),
                    r.get("subj", "subj-a"), ev if ok else None, ev, r.get("uniq", ev) if ok else None, [],
                    state, r.get("reason"), r.get("by", "detailed"), None, None))
    return pl.DataFrame(out, schema=SUBJECT_DAYS, orient="row")


def features(rows, actions=(), processes=(), expired=()) -> Features:
    acts = pl.DataFrame([(r.get("src", "src-1"), at(r["day"]), r.get("subj", "subj-a"), r["action"], r["n"])
                         for r in actions], schema=ACTION_DAYS, orient="row")
    procs = pl.DataFrame([(r.get("src", "src-1"), at(r["day"]), r.get("subj", "subj-a"), r["proc"], r["n"])
                          for r in processes], schema=PROCESS_DAYS, orient="row")
    return Features(subject_days=subject_days(rows), action_days=acts, expired_windows=tuple(expired),
                    process_days=procs)


def cfg(**kw) -> AnalyticsConfig:
    return AnalyticsConfig(**({"lookback_days": 28, "min_support": 3, "comparison": "all_days"} | kw))


def run(rows, config=None, interval=None, **kw):
    return analyze_features(features(rows, **kw), config or cfg(), interval)


def rec(analysis, day: int, feature: Feature = Feature.events, key=None, subj="subj-a"):
    found = [r for r in analysis.records() if r.period.start == at(day) and r.feature == feature and r.key == key
             and r.subject_ref == subj]
    assert len(found) == 1, found
    return found[0]


# --- robust z ----------------------------------------------------------------------------------------------

def test_robust_z_formula_is_exact():
    history = [10, 12, 14, 16, 18]  # median 14, MAD 2
    a = run([{"day": i, "events": v} for i, v in enumerate(history)] + [{"day": 5, "events": 30}])
    r = rec(a, 5)
    assert r.label is Label.scored
    assert r.baseline.median == 14 and r.baseline.mad == 2 and r.baseline.support == 5
    assert r.robust_z == pytest.approx(Z_SCALE * (30 - 14) / 2)
    assert r.abs_change == 16
    assert (r.numerator, r.denominator, r.value) == (30, 1, 30.0)


def test_flat_history_reports_no_z_but_absolute_change():
    a = run([{"day": i, "events": 7} for i in range(5)] + [{"day": 5, "events": 9}])
    r = rec(a, 5)
    assert r.label is Label.flat_baseline
    assert r.robust_z is None and r.abs_change == 2 and r.baseline.mad == 0


def test_cold_start_and_limited_support():
    a = run([{"day": 0, "events": 3}, {"day": 1, "events": 4}, {"day": 2, "events": 9}])
    first, third = rec(a, 0), rec(a, 2)
    assert first.label is Label.cold_start and first.robust_z is None and first.abs_change is None
    assert first.baseline.support == 0 and first.baseline.comparable_days == ()
    assert third.label is Label.limited_support and third.robust_z is None
    assert third.abs_change == 9 - 3.5 and third.baseline.support == 2


# --- gaps and look-ahead -----------------------------------------------------------------------------------

def test_gaps_are_excluded_from_target_and_baseline():
    rows = [{"day": 0, "events": 10}, {"day": 1, "events": 500, "state": "truncated", "reason": "source_truncated"},
            {"day": 2, "events": 12}, {"day": 3, "events": 5, "start_h": 0, "end_h": 12},  # partial day
            {"day": 4, "events": 14}, {"day": 5, "events": 20}]
    a = run(rows, cfg(min_support=1))
    gap = rec(a, 1)
    assert gap.label is Label.excluded_gap and gap.value is None and gap.numerator is None
    assert gap.reason == "truncated:source_truncated" and gap.baseline is None
    assert rec(a, 3).label is Label.excluded_gap and rec(a, 3).reason == "partial_day"
    r = rec(a, 5)
    assert r.baseline.comparable_days == (at(0).date(), at(2).date(), at(4).date())
    assert r.baseline.median == 12


def test_days_without_windows_and_expired_features_are_gaps():
    iv = Interval(start=at(0), end=at(4))
    a = run([{"day": 0, "events": 1}, {"day": 2, "events": 1}], interval=iv,
            expired=[("src-1", at(3).isoformat())])
    assert rec(a, 1).reason == "not_processed" and rec(a, 1).label is Label.excluded_gap
    assert rec(a, 3).reason == "features_expired"


def test_no_look_ahead_future_days_do_not_change_a_baseline():
    base = [{"day": i, "events": v} for i, v in enumerate([3, 8, 5, 9, 4, 6])]
    a = run(base)
    b = run(base + [{"day": 6, "events": 900}, {"day": 7, "events": 0}])
    for day in range(6):
        assert rec(a, day) == rec(b, day)
    changed = [{**r, "events": 1000} if r["day"] == 5 else r for r in base]
    assert rec(run(changed), 4) == rec(a, 4)


def test_same_weekday_comparison_uses_only_that_weekday():
    rows = [{"day": i, "events": 100 if i % 7 == 0 else 1} for i in range(22)]
    a = run(rows, cfg(comparison="same_weekday", min_support=2))
    r = rec(a, 21)  # Monday: compares with days 0, 7, 14 only
    assert r.baseline.comparable_days == (at(0).date(), at(7).date(), at(14).date())
    assert r.baseline.median == 100 and r.label is Label.flat_baseline and r.abs_change == 0
    assert r.baseline.method == "median_mad_same_weekday"


def test_lookback_bounds_the_comparison_period():
    a = run([{"day": i, "events": i} for i in range(10)], cfg(lookback_days=3, min_support=1))
    r = rec(a, 9)
    assert r.baseline.period == Interval(start=at(6), end=at(9))
    assert r.baseline.comparable_days == (at(6).date(), at(7).date(), at(8).date())


# --- provenance fields --------------------------------------------------------------------------------------

def test_every_deviation_carries_numerator_denominator_period_and_sources():
    rows = [{"day": i, "events": 2 + i, "src": s, "subj": u} for i in range(4) for s in ("src-1", "src-2")
            for u in ("subj-a", "subj-b")]
    a = run(rows, actions=[{"day": i, "action": "act-1", "n": 1} for i in range(4)])
    recs = a.records()
    assert {r.source_ids for r in recs} == {("src-1",), ("src-2",)}
    for r in recs:
        assert len(r.source_ids) == 1 and r.period.end - r.period.start == timedelta(days=1)
        if r.label is not Label.excluded_gap and r.value is not None:
            assert r.numerator is not None and r.denominator is not None and r.baseline is not None
            assert r.baseline.period.end == r.period.start
            assert r.comparison().comparator == r.period
    rate = rec(a, 2, Feature.action_rate, "act-1")
    assert (rate.numerator, rate.denominator, rate.value) == (1, 4, 0.25)


def test_action_rate_is_zero_filled_and_zero_denominator_is_unavailable():
    a = run([{"day": 0, "events": 2}, {"day": 1, "events": 0}, {"day": 2, "events": 3}],
            actions=[{"day": 0, "action": "act-1", "n": 2}])
    assert rec(a, 1, Feature.action_rate, "act-1").label is Label.unavailable
    assert rec(a, 1, Feature.action_rate, "act-1").reason == "zero_denominator"
    r = rec(a, 2, Feature.action_rate, "act-1")
    assert (r.numerator, r.denominator, r.value) == (0, 3, 0.0)


def test_action_rate_keys_are_categorical():
    """D-019: action values carrying record text are counted under `other`; stored keys never hold that text."""
    cred = "pass" + "word=pw-x9q7z"
    a = run([{"day": 0, "events": 4}], actions=[{"day": 0, "action": "act-1", "n": 1},
                                                {"day": 0, "action": f"act-2 {cred}", "n": 1},
                                                {"day": 0, "action": "act-3 a b c d e", "n": 1}])
    keys = {r.key for r in a.records() if r.feature == Feature.action_rate}
    assert keys == {"act-1", "other"}
    assert rec(a, 0, Feature.action_rate, "other").numerator == 2
    assert "pw-x9q7z" not in str([r.model_dump_json() for r in a.records()])


def test_aggregate_and_split_days_leave_detail_features_unavailable():
    rows = [{"day": 0, "events": 5, "by": "aggregate"},
            {"day": 1, "events": 2, "start_h": 0, "end_h": 12}, {"day": 1, "events": 3, "start_h": 12, "end_h": 24}]
    a = run(rows)
    assert rec(a, 0, Feature.unique_resources).reason == "not_measured"
    assert rec(a, 1, Feature.unique_resources).reason == "split_day"
    assert rec(a, 1).numerator == 5  # split windows add up for counts
    assert {r.feature for r in a.records() if r.period.start == at(0)} == {
        Feature.events, Feature.unique_resources}  # no application data from aggregate counts


# --- applications and command families ----------------------------------------------------------------------

def test_new_applications_are_first_seen_against_prior_covered_days():
    rows = [{"day": i, "events": 3} for i in range(5)] + [
        {"day": 2, "events": 9, "state": "unknown", "reason": "no_source_coverage"}]
    rows = [r for r in rows if not (r["day"] == 2 and r.get("state") is None)]
    procs = [{"day": 0, "proc": "C:\\Tools\\App-1.EXE", "n": 2}, {"day": 1, "proc": "app-1.exe", "n": 1},
             {"day": 1, "proc": "/usr/bin/app-2", "n": 1}, {"day": 3, "proc": "app-2", "n": 1},
             {"day": 3, "proc": "app-3", "n": 1}, {"day": 4, "proc": "app-1.exe", "n": 1}]
    a = run(rows, cfg(lookback_days=2), processes=procs)
    assert rec(a, 0, Feature.new_applications).label is Label.cold_start
    d1 = rec(a, 1, Feature.new_applications)
    assert (d1.numerator, d1.value) == (1, 1.0)  # app-2; app-1.exe was seen on day 0
    d3 = rec(a, 3, Feature.new_applications)
    assert d3.numerator == 1 and d3.note == "history_gap_days=1"  # app-3; day 2 is a gap
    d4 = rec(a, 4, Feature.new_applications)
    assert d4.numerator == 1  # app-1.exe last seen on day 1, outside the 2-day lookback
    assert rec(a, 3, Feature.distinct_applications).numerator == 2


def test_command_family_mapping_with_unclassified():
    config = cfg(command_families={"family-1": ("app-1.exe", "APP-2")}, command_families_version="map-v1")
    procs = [{"day": 0, "proc": "C:\\x\\app-1.exe", "n": 2}, {"day": 0, "proc": "app-2", "n": 1},
             {"day": 0, "proc": "app-9", "n": 4}, {"day": 1, "proc": "app-9", "n": 1}]
    a = run([{"day": 0, "events": 7}, {"day": 1, "events": 1}], config, processes=procs)
    assert rec(a, 0, Feature.command_family_events, "family-1").numerator == 3
    assert rec(a, 0, Feature.command_family_events, UNCLASSIFIED).numerator == 4
    assert rec(a, 1, Feature.command_family_events, "family-1").numerator == 0  # zero-filled


def test_family_mapping_is_validated():
    with pytest.raises(ValueError):
        cfg(command_families={"family-1": ("app-1",), "family-2": ("APP-1",)})
    with pytest.raises(ValueError):
        cfg(command_families={UNCLASSIFIED: ("app-1",)})
    assert normalize_application("  C:\\A\\B.Exe ") == "b.exe" and normalize_application("/") is None


def test_config_has_no_default_thresholds():
    with pytest.raises(ValueError):
        AnalyticsConfig()


# --- never NaN or inf ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("history", [
    [0, 0, 0, 0], [0, 0, 0, 1], [1, 1, 1, 1], [0], [], [2**31, 0, 2**31, 1], [5, 5, 5, 6, 5, 5],
    [0, 2**32 - 1, 0, 2**32 - 1], [1, 2, 3, 0, 0, 0],
])
@pytest.mark.parametrize("target", [0, 1, 2**32 - 1])
def test_no_nan_or_inf_on_edge_histories(history, target):
    rows = [{"day": i, "events": v} for i, v in enumerate(history)] + [{"day": len(history), "events": target}]
    procs = [{"day": i, "proc": f"app-{i % 2}", "n": v % 3} for i, v in enumerate(history)]
    acts = [{"day": i, "action": "act-1", "n": v} for i, v in enumerate(history)]
    a = run(rows, cfg(min_support=1), processes=procs, actions=acts)
    for r in a.records():
        for x in (r.value, r.robust_z, r.abs_change, *(() if r.baseline is None else
                                                       (r.baseline.median, r.baseline.mad))):
            assert x is None or math.isfinite(x)
        if r.robust_z is not None:
            assert r.label is Label.scored and r.baseline.mad > 0
    num = a.deviations.select(pl.selectors.float())
    assert not any(num[c].is_nan().any() or num[c].is_infinite().any() for c in num.columns)


def test_empty_features_produce_no_records():
    assert run([]).records() == ()
