"""04C scope: approved subjects -> per-source alias queries. Narrowing only; shortages reported."""

from datetime import UTC, datetime

from argus.contracts import CoverageState, Interval
from argus.identity import AliasRecord, Directory, scope_aliases


def t(day: int) -> datetime:
    return datetime(2026, 1, day, tzinfo=UTC)


def a(subject, alias, ns="ns-ad", frm=1, to=None, auth="auth-1", kind="user"):
    return AliasRecord(subject_id=subject, alias=alias, namespace=ns, effective_from=t(frm),
                       effective_to=None if to is None else t(to), authority=auth, account_type=kind)


SOURCES = {"src-1": "ns-ad", "src-2": "ns-vpn"}
IV = Interval(start=t(5), end=t(20))


def test_queries_only_approved_subjects_clipped_to_interval_and_effective_dates():
    d = Directory([a("subj-a", "alias-1", frm=1, to=10), a("subj-b", "alias-1", frm=10),
                   a("subj-a", "alias-2", frm=25), a("subj-c", "alias-3")])
    s = scope_aliases(d, ["subj-a"], IV, SOURCES)
    assert [(q.source_id, q.alias, q.subject_id, q.interval.start, q.interval.end) for q in s.queries] == [
        ("src-1", "alias-1", "subj-a", t(5), t(10))]
    assert all(q.subject_id == "subj-a" for q in s.queries)
    assert all(IV.start <= q.interval.start and q.interval.end <= IV.end for q in s.queries)


def test_shared_periods_are_excluded_not_queried():
    d = Directory([a("subj-a", "alias-1"), a("subj-b", "alias-1", frm=8, to=12)])
    s = scope_aliases(d, ["subj-a"], IV, {"src-1": "ns-ad"})
    assert [(q.interval.start, q.interval.end) for q in s.queries] == [(t(5), t(8)), (t(12), t(20))]
    assert [(e.reason, e.interval.start, e.interval.end) for e in s.excluded] == [("shared_account", t(8), t(12))]
    gaps = [(c.interval.start, c.interval.end, c.state, c.reason) for c in s.shortages]
    assert gaps == [(t(8), t(12), CoverageState.absent, "alias_unresolved")]


def test_shortage_when_subject_has_no_alias_in_source_or_partial_window():
    d = Directory([a("subj-a", "alias-1", frm=10), a("subj-a", "alias-9", ns="ns-vpn", frm=1, to=7)])
    s = scope_aliases(d, ["subj-a", "subj-z"], IV, SOURCES)
    short = {(c.source_id, c.subject_ref, c.interval.start, c.interval.end, c.reason) for c in s.shortages}
    assert short == {
        ("src-1", "subj-a", t(5), t(10), "no_alias_in_namespace"),
        ("src-2", "subj-a", t(7), t(20), "no_alias_in_namespace"),
        ("src-1", "subj-z", t(5), t(20), "subject_not_in_directory"),
        ("src-2", "subj-z", t(5), t(20), "subject_not_in_directory"),
    }
    assert all(c.state is CoverageState.absent and c.stage == "identity" for c in s.shortages)
    assert s.unknown_subjects == ("subj-z",)


def test_agreeing_records_merge_into_one_window():
    d = Directory([a("subj-a", "alias-1", auth="auth-1"), a("subj-a", "alias-1", frm=3, auth="auth-2")])
    s = scope_aliases(d, ["subj-a"], IV, {"src-1": "ns-ad"})
    assert [(q.interval.start, q.interval.end) for q in s.queries] == [(t(5), t(20))]
    assert s.shortages == ()
