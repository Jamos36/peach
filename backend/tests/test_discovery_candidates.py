"""08A: candidate windows from stored deviations and change points. Pure ranking, no API. Structural fixtures only:
opaque tokens and a handful of inline records."""

from datetime import UTC, date, datetime, timedelta

import pytest

from argus.analytics import Baseline, ChangePoint, Deviation, Feature, Hint, Label, WindowStats
from argus.contracts import Interval
from argus.discovery import DiscoveryConfig, may_publish, rank

D0 = date(2026, 2, 2)
DAY = timedelta(days=1)


def at(day: int) -> datetime:
    return datetime.combine(D0 + timedelta(days=day), datetime.min.time(), UTC)


def dev(day: int, z: float | None = None, label: Label = Label.scored, source="src-1", feature=Feature.events,
        abs_change: float | None = None, subject="subj-a", key=None, reason=None) -> Deviation:
    base = None if label in (Label.excluded_gap, Label.cold_start) else Baseline(
        method="median_mad_all_days", period=Interval(start=at(day - 7), end=at(day)), comparable_days=(),
        support=5, median=2.0, mad=1.0 if label == Label.scored else 0.0)
    return Deviation(source_ids=(source,), subject_ref=subject, period=Interval(start=at(day), end=at(day + 1)),
                     feature=feature, key=key, value=None if label == Label.excluded_gap else 3.0, baseline=base,
                     robust_z=z, abs_change=abs_change, label=label, reason=reason)


def cfg(**kw) -> DiscoveryConfig:
    base = {"min_robust_z": 3.0, "min_abs_change": {Feature.events: 10.0}, "join_gap_days": 1, "max_candidates": 50,
            "review_top_k": 2, "review_context_days": 0}
    return DiscoveryConfig(**{**base, **kw})  # test values (P-007), not production policy


def ranked(devs, changes=(), derived_from=None, **kw):
    return rank("job-1", devs, changes, cfg(**kw), derived_from=derived_from or {})


def test_empty_input_and_no_qualifying_day_give_an_empty_valid_result():
    assert ranked([]) == ()
    assert ranked([dev(0, z=1.0), dev(1, z=-2.9), dev(2, label=Label.cold_start)]) == ()


def test_adjacent_and_nearby_deviating_days_group_into_one_window_per_subject():
    c = ranked([dev(0, z=4.0), dev(1, z=3.5), dev(3, z=5.0),  # gap of one quiet day: joined (join_gap_days=1)
                dev(6, z=3.1),                                 # two quiet days: a new window
                dev(1, z=4.0, subject="subj-b")])
    windows = sorted((x.subject_ref, x.period.start, x.period.end) for x in c)
    assert windows == [("subj-a", at(0), at(4)), ("subj-a", at(6), at(7)), ("subj-b", at(1), at(2))]
    first = next(x for x in c if x.period.start == at(0) and x.subject_ref == "subj-a")
    assert (first.persistence.deviating_days, first.persistence.span_days, first.persistence.longest_run_days) == (
        3, 4, 2)
    assert first.magnitude.robust_z == 5.0 and first.magnitude.z_signal.day == D0 + 3 * DAY


def test_ranking_components_are_separate_and_ordering_is_documented():
    c = ranked([
        dev(0, z=9.0),                                        # A: one source, one day, big z
        dev(10, z=3.2), dev(11, z=3.3),                       # B: one source, two days
        dev(20, z=3.1), dev(20, z=3.4, source="src-2"),       # C: two independent sources
        dev(30, z=3.1, source="src-3"), dev(30, z=3.2),       # D: two sources, but src-3 derives from src-1
    ], derived_from={"src-3": "src-1"})
    order = [x.period.start for x in c]
    assert order == [at(20), at(10), at(0), at(30)]
    assert [x.rank for x in c] == [1, 2, 3, 4]
    top = c[0]
    assert top.corroboration.independent_sources == 2 and top.corroboration.lineages == ("src-1", "src-2")
    d = next(x for x in c if x.period.start == at(30))
    assert d.corroboration.sources == ("src-1", "src-3") and d.corroboration.independent_sources == 1
    assert not hasattr(top, "score") and "score" not in top.model_dump()  # no single opaque score


def test_absolute_change_qualifies_only_for_listed_features_and_never_orders_by_z():
    c = ranked([dev(0, label=Label.flat_baseline, abs_change=12.0),
                dev(5, label=Label.limited_support, abs_change=50.0, feature=Feature.distinct_applications),
                dev(9, z=3.5)])
    assert [x.period.start for x in c] == [at(9), at(0)]
    flat = c[1]
    assert flat.magnitude.robust_z is None and flat.magnitude.abs_signal.abs_change == 12.0
    assert flat.magnitude.abs_signal.label == Label.flat_baseline


def test_gap_days_inside_a_window_are_flagged_and_rank_lower():
    c = ranked([dev(0, z=4.0), dev(1, label=Label.excluded_gap, reason="truncated"), dev(2, z=4.0),
                dev(10, z=4.0), dev(11, z=4.0)])
    gappy = next(x for x in c if x.period.start == at(0))
    assert gappy.coverage.state == "gaps"
    assert [(g.source_id, g.day, g.reason) for g in gappy.coverage.gap_days] == [("src-1", D0 + DAY, "truncated")]
    clean = next(x for x in c if x.period.start == at(10))
    assert clean.coverage.state == "complete" and clean.rank < gappy.rank


def change_point(day: int, subject="subj-a") -> ChangePoint:
    w = WindowStats(period=Interval(start=at(day - 3), end=at(day)), n=3, median=1.0, mad=0.0, days=(), values=(),
                    gaps=(), covered_share=1.0)
    return ChangePoint(source_id="src-2", subject_ref=subject, feature=Feature.events, day=D0 + day * DAY,
                       method="m", before=w, after=w, abs_change=4.0, effect=6.0, gap_days_between=0,
                       support_labels=(), classification_hint=Hint.undetermined, hint_reasons=())


def test_change_points_seed_and_corroborate_windows():
    c = ranked([dev(0, z=4.0)], changes=[change_point(1), change_point(20)])
    joined = next(x for x in c if x.period.start == at(0))
    assert joined.period.end == at(2) and joined.corroboration.change_points == 1
    assert joined.corroboration.independent_sources == 2  # src-1 deviation + src-2 change point
    alone = next(x for x in c if x.period.start == at(20))
    assert alone.persistence.deviating_days == 0 and alone.corroboration.change_points == 1


def test_candidate_ids_are_stable_and_bounded_by_max_candidates():
    devs = [dev(i * 5, z=4.0) for i in range(4)]
    assert [x.candidate_id for x in ranked(devs)] == [x.candidate_id for x in ranked(list(reversed(devs)))]
    assert len(ranked(devs, max_candidates=2)) == 2


def test_isolated_deviation_is_marked_and_cannot_publish():
    (c,) = ranked([dev(0, z=12.0)])
    assert c.isolated and c.basis == "isolated_deviation"
    assert may_publish(c) is False
    (d,) = ranked([dev(0, z=4.0), dev(0, z=4.0, source="src-2"), dev(1, z=4.0)])
    assert not d.isolated and may_publish(d) is False  # discovery never publishes by itself


@pytest.mark.parametrize("bad", [{"min_robust_z": 0}, {"max_candidates": 0}, {"join_gap_days": -1}])
def test_config_has_no_silent_defaults_and_validates(bad):
    with pytest.raises(ValueError):
        cfg(**bad)
    with pytest.raises(ValueError):
        DiscoveryConfig()
