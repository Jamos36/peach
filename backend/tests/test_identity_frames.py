"""04C vectorized resolution, exact dedup, cross-source copy links and independent corroboration."""

from datetime import UTC, datetime, timedelta

import polars as pl

from argus.identity import (
    AliasRecord,
    Directory,
    Resolved,
    dedup_exact,
    independent_corroboration,
    link_copies,
    resolve_frame,
)

UTC_US = pl.Datetime("us", "UTC")


def t(day: int, hour: int = 0, sec: int = 0) -> datetime:
    return datetime(2026, 1, day, hour, 0, sec, tzinfo=UTC)


def a(subject, alias="alias-1", ns="ns-ad", frm=1, to=None, auth="auth-1", kind="user"):
    return AliasRecord(subject_id=subject, alias=alias, namespace=ns, effective_from=t(frm),
                       effective_to=None if to is None else t(to), authority=auth, account_type=kind)


def frame(rows):
    cols = ("source_id", "tenant", "source_event_id", "ts_utc", "subject_ref", "action", "resource", "raw_locator")
    schema = {c: (UTC_US if c == "ts_utc" else pl.String()) for c in cols}
    return pl.DataFrame([dict(zip(cols, r, strict=False)) for r in rows], schema=schema)


def test_vectorized_resolution_equals_scalar():
    d = Directory([a("subj-a", frm=1, to=10), a("subj-b", frm=10, to=20), a("subj-c", frm=15, to=18),
                   a("subj-a", alias="alias-2", auth="auth-1"), a("subj-b", alias="alias-2", frm=4, auth="auth-2"),
                   a("subj-s", alias="alias-3", kind="shared"), a("subj-a", alias="Alias-4", ns="ns-vpn"),
                   a("subj-v", alias="alias-5", kind="service", frm=3),
                   a("subj-a", alias="Alias-6", ns="ns-vpn", auth="auth-1"),
                   a("subj-b", alias="alias-6", ns="ns-vpn", auth="auth-2")],
                  case_insensitive={"ns-vpn"})
    aliases = ["alias-1", "alias-2", "alias-3", "ALIAS-4", "alias-5", "alias-6", "alias-x", None]
    rows = [(src, None, None, t(day, hour), al, None, None, None)
            for src in ("src-1", "src-2", "src-3") for al in aliases for day in (1, 2, 4, 9, 10, 15, 17, 18, 25)
            for hour in (0, 13)]
    ns = {"src-1": "ns-ad", "src-2": "ns-vpn"}
    out, counts = resolve_frame(frame(rows), d, ns)
    assert out.height == len(rows)
    for r in out.iter_rows(named=True):
        if r["subject_ref"] is None:
            expected = ("missing_alias", None)
        elif r["source_id"] not in ns:
            expected = ("unmapped_source", None)
        else:
            res = d.resolve(r["subject_ref"], ns[r["source_id"]], r["ts_utc"])
            expected = ("resolved", res.subject_id) if isinstance(res, Resolved) else (res.reason, None)
        assert (r["resolution_status"], r["resolved_subject"]) == expected, r
    assert counts.resolved + sum(counts.unresolved.values()) == len(rows)
    assert counts.resolved == out.filter(pl.col("resolution_status") == "resolved").height
    assert set(counts.unresolved) >= {"shared_account", "ambiguous", "conflicting_authorities", "outside_effective_dates",
                                      "unknown_alias", "missing_alias", "unmapped_source"}


def test_resolve_frame_keeps_row_order_and_columns():
    f = frame([("src-1", None, "e2", t(5), "alias-1"), ("src-1", None, "e1", t(2), "alias-1")])
    out, _ = resolve_frame(f, Directory([a("subj-a")]), {"src-1": "ns-ad"})
    assert out["source_event_id"].to_list() == ["e2", "e1"]
    assert out.columns[: len(f.columns)] == f.columns


def test_exact_dedup_by_source_event_id_and_by_content():
    f = frame([
        ("src-1", "tn-1", "e1", t(2), "alias-1", "act-1", "res-1", "loc-1"),
        ("src-1", "tn-1", "e1", t(2), "alias-1", "act-1", "res-1", "loc-9"),  # replay
        ("src-1", "tn-2", "e1", t(2), "alias-1", "act-1", "res-1", "loc-2"),  # other tenant: distinct
        ("src-2", "tn-1", "e1", t(2), "alias-1", "act-1", "res-1", "loc-3"),  # other source: distinct
        ("src-1", None, None, t(3), "alias-1", "act-1", "res-1", "loc-4"),
        ("src-1", None, None, t(3), "alias-1", "act-1", "res-1", "loc-5"),  # identical content, no id
        ("src-1", None, None, t(3), "alias-1", "act-2", "res-1", "loc-6"),
        ("src-2", None, None, t(3), "alias-1", "act-1", "res-1", "loc-7"),  # same content, other source
    ])
    out, c = dedup_exact(f)
    assert out["raw_locator"].to_list() == ["loc-1", "loc-2", "loc-3", "loc-4", "loc-6", "loc-7"]
    assert (c.input_rows, c.removed_by_id, c.removed_by_content, c.kept_rows) == (8, 1, 1, 6)


def _resolved(rows):
    d = Directory([a("subj-a"), a("subj-a", ns="ns-2"), a("subj-a", ns="ns-3")])
    out, _ = resolve_frame(frame(rows), d, {"src-1": "ns-ad", "src-2": "ns-2", "src-3": "ns-3"})
    return out


def test_cross_source_copies_are_linked_not_removed():
    f = _resolved([
        ("src-1", None, "e1", t(2, 0, 0), "alias-1", "act-1", "res-1"),
        ("src-2", None, "x9", t(2, 0, 3), "alias-1", "act-1", "res-1"),  # within tolerance, other source
        ("src-1", None, "e2", t(2, 0, 4), "alias-1", "act-2", "res-1"),  # other action
        ("src-1", None, "e3", t(3, 0, 0), "alias-1", "act-1", "res-1"),  # same source pair: no copy
        ("src-1", None, "e4", t(3, 0, 1), "alias-1", "act-1", "res-1"),
        ("src-3", None, "z1", t(3, 0, 2), "alias-1", "act-1", "res-1"),  # cluster with 2x src-1: ambiguous
        ("src-2", None, "x8", t(4, 0, 0), "alias-1", "act-1", "res-1"),
        ("src-3", None, "z2", t(4, 0, 9), "alias-1", "act-1", "res-1"),  # beyond tolerance
    ])
    out, c = link_copies(f, timedelta(seconds=5))
    assert out.height == f.height
    groups = out.filter(pl.col("copy_group").is_not_null())
    assert sorted(groups["source_event_id"].to_list()) == ["e1", "x9"]
    assert groups["copy_group"].n_unique() == 1 and groups["copy_basis"][0]
    assert (c.copy_groups, c.linked_rows, c.ambiguous_clusters) == (1, 2, 1)


def test_unresolved_rows_never_link():
    d = Directory([a("subj-a", kind="shared"), a("subj-a", ns="ns-2", kind="shared")])
    f, _ = resolve_frame(frame([("src-1", None, "e1", t(2), "alias-1", "act-1", "res-1"),
                                ("src-2", None, "e2", t(2), "alias-1", "act-1", "res-1")]),
                         d, {"src-1": "ns-ad", "src-2": "ns-2"})
    out, c = link_copies(f, timedelta(seconds=5))
    assert out["copy_group"].null_count() == 2 and c.copy_groups == 0


def test_derived_sources_and_replays_do_not_inflate_corroboration():
    rows = [("src-edr", None, "e1", t(2), "alias-1", "act-1", "res-1"),
            ("src-edr", None, "e1", t(2), "alias-1", "act-1", "res-1"),  # replay
            ("src-siem", None, "s1", t(2), "alias-1", "act-1", "res-1"),  # ingests src-edr
            ("src-siem2", None, "s2", t(2), "alias-1", "act-1", "res-1")]  # ingests src-siem
    f = frame(rows)
    derived = {"src-siem": "src-edr", "src-siem2": "src-siem"}
    assert independent_corroboration(f, derived) == 1
    assert independent_corroboration(f, {}) == 3
    f2 = frame([*rows, ("src-ad", None, "a1", t(5), "alias-1", "act-9", "res-9")])
    assert independent_corroboration(f2, derived) == 2


def test_copy_group_across_independent_lineages_counts_once():
    f = _resolved([("src-1", None, "e1", t(2, 0, 0), "alias-1", "act-1", "res-1"),
                   ("src-2", None, "x9", t(2, 0, 1), "alias-1", "act-1", "res-1")])
    linked, _ = link_copies(f, timedelta(seconds=5))
    assert independent_corroboration(f, {}) == 2
    assert independent_corroboration(linked, {}) == 1


def test_lineage_cycle_is_rejected():
    import pytest
    with pytest.raises(ValueError):
        independent_corroboration(frame([("src-1",)]), {"src-1": "src-2", "src-2": "src-1"})
