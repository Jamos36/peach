"""09B builders: daily, monthly and window roll-ups exact on tiny inline data, links back to source windows with
read-back availability (expired source, removed source, scope), sessions split by gap, subjects limited to the
run. Structural fixtures only: opaque tokens and a handful of inline rows."""

from datetime import UTC, date, datetime, timedelta

import pytest

from argus.analytics import Baseline, Deviation, Feature, Label
from argus.contracts import Interval, NormalizedEvent, RunPlan
from argus.contracts.event import Provenance
from argus.correlation import summaries as sm
from argus.correlation.model import SourceRead

T0 = datetime(2026, 1, 30, tzinfo=UTC)  # spans a month boundary: Jan 30 .. Feb 3
DAY = timedelta(days=1)
PLAN = RunPlan(run_id="run-1", purpose="purpose-a", actor="user-a", scope_ref="scope-1",
               subject_ids=("subj-a", "subj-b"), interval={"start": T0, "end": T0 + 4 * DAY},
               source_ids=("src-1", "src-2"), modules=("core",), analysis_mode="survey", test=True)
ALL = {"src-1": None, "src-2": None}
PROV = Provenance(adapter="adapter-1", adapter_version="0", retrieved_at=T0)


def at(day: float) -> datetime:
    return T0 + day * DAY


def win(source, day, events=1, state="examined", reason=None, days=1):
    return sm.WindowRow(source, at(day), at(day + days), state, events if state == "examined" else None, reason)


def dev(day, feature=Feature.action_rate, key="act-1", numerator=2, label=Label.scored, z=None):
    base = Baseline(method="m", period=Interval(start=at(day - 3), end=at(day)), comparable_days=(), support=3,
                    median=1.0, mad=1.0)
    return Deviation(source_ids=("src-1",), subject_ref="subj-a", period=Interval(start=at(day), end=at(day + 1)),
                     feature=feature, key=key, numerator=numerator, denominator=4, value=0.5, baseline=base,
                     robust_z=z, label=label)


def data(windows, deviations=(), touched_extra=()):
    touched = {"src-1": set(), "src-2": set()}
    for w in windows:
        d = w.start
        while d < w.end:
            touched[w.source_id].add(d.date())
            d += DAY
    return sm.SubjectData(list(windows), touched, list(deviations), [], [])


FULL = [win(s, d, events=d + 1 + (10 if s == "src-2" else 0)) for s in ("src-1", "src-2") for d in range(4)]


def test_daily_counts_and_monthly_rollup_are_exact():
    d = data(FULL, [dev(0), dev(1, numerator=3), dev(2, key="act-2", numerator=5),
                    dev(2, feature=Feature.command_family_events, key="fam-1", numerator=1)])
    days = sm.daily("job-1", PLAN, "subj-a", d, PLAN.interval, ALL)
    assert [s.events for s in days] == [1 + 11, 2 + 12, 3 + 13, 4 + 14]
    assert all(s.complete and s.level == "daily" for s in days)
    assert [(c.source_id, c.events) for c in days[0].sources] == [("src-1", 1), ("src-2", 11)]
    months = sm.monthly("job-1", PLAN, "subj-a", d, PLAN.interval, ALL, days)
    assert [(m.period.start.date(), m.period.end.date()) for m in months] == [
        (date(2026, 1, 30), date(2026, 2, 1)), (date(2026, 2, 1), date(2026, 2, 3))]
    assert [m.events for m in months] == [12 + 14, 16 + 18]
    assert sum(m.events for m in months) == sum(s.events for s in days)
    assert months[0].children == tuple(s.summary_id for s in days[:2])
    assert [(t.key, t.count) for t in months[0].actions] == [("act-1", 5)]
    assert [(t.key, t.count) for t in months[1].actions] == [("act-2", 5)]
    assert [(t.key, t.count) for t in months[1].command_families] == [("fam-1", 1)]
    assert [(t.key, t.count) for t in months[0].deviation_labels] == [("scored", 2)]
    whole = sm.rollup("job-1", PLAN, "subj-a", "window", PLAN.interval, d, ALL, days)
    assert whole.events == sum(s.events for s in days) and len(whole.children) == 4


def test_links_back_to_source_windows():
    d = data(FULL)
    (day,) = sm.daily("job-1", PLAN, "subj-a", d, Interval(start=at(1), end=at(2)), ALL)
    assert [(w.source_id, w.start, w.end, w.state, w.events, w.available) for w in day.windows] == [
        ("src-1", at(1), at(2), "examined", 2, True), ("src-2", at(1), at(2), "examined", 12, True)]
    assert day.unavailable == ()


def test_gaps_stay_unknown_never_zero():
    windows = [win("src-1", 0), win("src-1", 1, state="partial", reason="truncated"), win("src-2", 0),
               win("src-1", 2, days=2), win("src-2", 2), win("src-2", 3)]
    d = data(windows)
    days = sm.daily("job-1", PLAN, "subj-a", d, PLAN.interval, ALL)
    assert days[0].events == 2 and days[0].complete
    assert days[1].events is None and not days[1].complete
    reasons = {(c.source_id): c.reason for c in days[1].sources}
    assert reasons == {"src-1": "partial:truncated", "src-2": "not_committed"}
    missing = [w for w in days[1].windows if w.state == "not_committed"]
    assert [(w.source_id, w.available, w.unavailable_reason) for w in missing] == [("src-2", False, "not_committed")]
    assert {c.source_id: c.reason for c in days[2].sources}["src-1"] == "window_spans_period"
    # the two-day window lies inside February's part of the run: known there
    feb = sm.monthly("job-1", PLAN, "subj-a", d, PLAN.interval, ALL, days)[1]
    assert {c.source_id: c.events for c in feb.sources} == {"src-1": 1, "src-2": 2} and feb.events == 3


def test_expired_and_unavailable_sources_are_marked():
    windows = [win("src-1", 0, state="absent", reason="before_retention"), win("src-2", 0)]
    (day,) = sm.daily("job-1", PLAN, "subj-a", data(windows), Interval(start=at(0), end=at(1)),
                      {"src-1": None, "src-2": "source_disconnected"})
    assert [(w.source_id, w.available, w.unavailable_reason) for w in day.windows] == [
        ("src-1", False, "source_expired"), ("src-2", False, "source_disconnected")]
    assert [(m.source_id, m.reason) for m in day.unavailable] == [("src-1", "source_expired"),
                                                                  ("src-2", "source_disconnected")]
    assert day.events is None  # the expired window has no count
    again = sm.with_availability(day, {"src-1": "scope_expired", "src-2": "scope_expired"})
    assert [w.unavailable_reason for w in again.windows] == ["source_expired", "scope_expired"]


def event(source, minutes, n, action="act-1", subject="subj-a"):
    return NormalizedEvent(source_id=source, source_event_id=f"eid-{n}", timestamp=T0 + timedelta(minutes=minutes),
                           timestamp_precision="second", subject_ref=subject, action=action, mapping_version="1",
                           provenance=PROV, raw_locator=f"row:{n}")


def test_sessions_split_by_gap_with_event_references():
    events = [event("src-1", 0, 1), event("src-2", 5, 2), event("src-1", 9, 3, "act-2"), event("src-1", 60, 4)]
    reads = (SourceRead(source_id="src-1", state="complete", rows=3), SourceRead(source_id="src-2", state="complete",
                                                                                 rows=1))
    out = sm.sessions("job-1", PLAN, "subj-a", events, reads, data(FULL), ALL, gap_seconds=600)
    assert [(s.events, s.complete) for s in out] == [(3, True), (1, True)]
    first = out[0]
    assert first.period.start == T0 and first.period.end == T0 + timedelta(minutes=9, microseconds=1)
    assert [r.raw_locator for r in first.event_refs] == ["row:1", "row:2", "row:3"]
    assert [(t.key, t.count) for t in first.actions] == [("act-1", 2), ("act-2", 1)]
    assert [(c.source_id, c.events) for c in first.sources] == [("src-1", 2), ("src-2", 1)]
    assert [(w.source_id, w.start) for w in first.windows] == [("src-1", at(0)), ("src-2", at(0))]


def test_action_keys_are_categorical_only():
    """20C-D2: actions carrying record text (credentials, identifiers, free text) count as `other`."""
    cred = "pass" + "word=pw-x9q7z"
    events = [event("src-1", 0, 1), event("src-1", 1, 2, f"act-2 {cred}"), event("src-1", 2, 3, "act-3 a b c d e")]
    reads = (SourceRead(source_id="src-1", state="complete", rows=3), SourceRead(source_id="src-2", state="complete",
                                                                                 rows=0))
    (s,) = sm.sessions("job-1", PLAN, "subj-a", events, reads, data(FULL), ALL, gap_seconds=600)
    assert [(t.key, t.count) for t in s.actions] == [("other", 2), ("act-1", 1)]
    d = data(FULL, [dev(0, key=f"act-2 {cred}", z=9.0), dev(0)])
    d.min_robust_z = 3.0
    day = sm.daily("job-1", PLAN, "subj-a", d, PLAN.interval, ALL)[0]
    assert [(t.key, t.count) for t in day.actions] == [("act-1", 2), ("other", 2)]
    assert [f.key for f in day.flags if f.kind == "deviation"] == ["other"]
    assert "pw-x9q7z" not in s.model_dump_json() + day.model_dump_json()


def test_session_summaries_are_not_retained():
    reads = (SourceRead(source_id="src-1", state="complete", rows=1),)
    (s,) = sm.sessions("job-1", PLAN, "subj-a", [event("src-1", 0, 1)], reads, data(FULL), ALL, gap_seconds=60)
    with pytest.raises(sm.SessionNotRetainable):
        sm.retain(None, "case-1", s, "user-a", "reason-1", None)


def test_session_with_a_failed_source_read_is_incomplete_and_marked():
    reads = (SourceRead(source_id="src-1", state="complete", rows=1),
             SourceRead(source_id="src-2", state="unavailable", reason="FileNotFoundError"))
    (s,) = sm.sessions("job-1", PLAN, "subj-a", [event("src-1", 0, 1)], reads, data(FULL), ALL, gap_seconds=60)
    assert s.events is None and s.events_read == 1 and not s.complete
    assert ("src-2", "source_read_failed:FileNotFoundError") in [(m.source_id, m.reason) for m in s.unavailable]


def test_subjects_are_limited_to_the_run():
    assert sm.check_subjects(PLAN, ["subj-b", "subj-a", "subj-b"]) == ("subj-b", "subj-a")
    with pytest.raises(sm.SubjectOutOfRun) as e:
        sm.check_subjects(PLAN, ["subj-a", "subj-x"])
    assert e.value.refused == ("subj-x",) and e.value.code == "scope_expansion_refused"
