"""05B selection service: list parsing and dedup, CSV bounds, tenure roster, sampling without replacement.
Structural fixtures only: opaque tokens and a handful of inline roster rows written in tmp."""

import json
from datetime import date

import pytest

from argus.cases.roster import RosterUnavailable, list_rosters, load_roster
from argus.cases.selection import (
    MAX_CSV_ROWS,
    Method,
    Reason,
    SelectionError,
    _Builder,
    from_list,
    parse_csv,
    random_sample,
    split_pasted,
)
from argus.settings import Settings

AS_OF = date(2026, 6, 1)
ROSTER_ROWS = [  # subject, start, end, group
    ("subj-1", "2020-01-01", "", "g-1"),
    ("subj-2", "2021-01-01", "2030-01-01", "g-1"),
    ("subj-3", "2022-01-01", "", "g-1"),
    ("subj-4", "", "", "g-1"),  # unknown start
    ("subj-5", "2020-01-01", "not-a-date", "g-1"),  # unparseable end
    ("subj-6", "2020-01-01", "2025-12-31", "g-1"),  # ended before the as-of date
    ("subj-7", "2020-01-01", "", "g-2"),  # filter mismatch
    ("subj-8", "2026-06-01", "", "g-1"),  # starts on the as-of date
    ("bad id", "2020-01-01", "", "g-1"),  # not an opaque token
]


def roster_settings(tmp_path, rows=ROSTER_ROWS, **overrides) -> Settings:
    imp = tmp_path / "imports"
    imp.mkdir(exist_ok=True)
    (imp / "roster.csv").write_text("sid,start,end,grp\n" + "".join(f"{a},{b},{c},{d}\n" for a, b, c, d in rows))
    (tmp_path / "config" / "rosters").mkdir(parents=True, exist_ok=True)
    definition = {"id": "roster-1", "version": "1", "approved": True, "approved_by": "approval-1",
                  "authority": "authority-1", "path": str(imp / "roster.csv"), "subject_field": "sid",
                  "tenure_start_field": "start", "tenure_end_field": "end", "attributes": {"group": "grp"},
                  "date_format": "%Y-%m-%d", "max_bytes": 10_000, "max_rows": 100, **overrides}
    (tmp_path / "config" / "rosters" / "roster-1.json").write_text(json.dumps(definition))
    return Settings(config_dir=tmp_path / "config", import_dir=imp)


def excl(record) -> dict:
    return {e.reason: e for e in record.exclusions}


def test_pasted_ids_are_split_deduplicated_and_invalid_tokens_reported_without_echo():
    tokens = split_pasted("subj-a subj-b,subj-a;;subj-c\n\tsubj-b bad!id")
    r = from_list([(t, None) for t in tokens], method=Method.pasted)
    assert (r.raw_count, r.unique_count, r.duplicates_removed) == (6, 3, 2)
    assert r.subject_ids == ("subj-a", "subj-b", "subj-c")
    inv = excl(r)[Reason.invalid_id]
    assert inv.count == 1 and inv.subject_ids == ()  # never echoed


def test_pasted_text_is_bounded():
    with pytest.raises(SelectionError) as e:
        split_pasted("x" * 200_001)
    assert e.value.code == "input_too_large"


def test_csv_single_column_and_named_column_report_malformed_rows():
    b = _Builder()
    parse_csv("subj-a\nsubj-b\n\nsubj-a\nsubj-c,extra\n", None, b)
    r = from_list(None, method=Method.csv, builder=b)
    assert r.subject_ids == ("subj-a", "subj-b") and r.duplicates_removed == 1
    assert excl(r)[Reason.malformed_row].rows == (5,)
    b = _Builder()
    parse_csv("name,sid\nx,subj-a\ny\nz,subj-b\nw,bad!id\n", "sid", b)
    r = from_list(None, method=Method.csv, builder=b, csv_column="sid")
    assert r.subject_ids == ("subj-a", "subj-b") and r.raw_count == 4
    assert excl(r)[Reason.malformed_row].rows == (3,) and excl(r)[Reason.invalid_id].rows == (5,)


@pytest.mark.parametrize(("text", "column", "code"), [
    ("a\n" * (MAX_CSV_ROWS + 1), None, "csv_too_many_rows"),
    ("x" * 1_000_001, None, "csv_too_large"),
    ("name,sid\nx,subj-a\n", "other", "csv_column_missing"),
    ('"unterminated\n', None, "csv_malformed"),
])
def test_csv_bounds_and_malformed_files_are_refused_whole(text, column, code):
    with pytest.raises(SelectionError) as e:
        parse_csv(text, column, _Builder())
    assert e.value.code == code


def test_list_restricted_to_scope_and_checked_against_roster(tmp_path):
    roster = load_roster(roster_settings(tmp_path), "roster-1")
    tokens = [(s, None) for s in ("subj-1", "subj-4", "subj-6", "subj-7", "subj-9", "subj-x")]
    r = from_list(tokens, method=Method.pasted, scope_ids={"subj-1", "subj-4", "subj-6", "subj-7", "subj-9"},
                  roster=roster, as_of=AS_OF, filters={"group": ("g-1",)})
    assert r.subject_ids == ("subj-1",)
    e = excl(r)
    assert e[Reason.not_in_scope].subject_ids == ("subj-x",)
    assert e[Reason.unknown_tenure].subject_ids == ("subj-4",)
    assert e[Reason.outside_tenure].subject_ids == ("subj-6",)
    assert e[Reason.ineligible].subject_ids == ("subj-7",)
    assert e[Reason.unresolved_identity].subject_ids == ("subj-9",)
    assert r.roster.id == "roster-1" and r.as_of == AS_OF


def test_random_sample_without_replacement_reproducible_and_unknown_tenure_reported(tmp_path):
    roster = load_roster(roster_settings(tmp_path), "roster-1")
    args = {"as_of": AS_OF, "filters": {"group": ("g-1",)}}
    r = random_sample(roster, sample_size=2, seed=7, **args)
    assert len(r.subject_ids) == len(set(r.subject_ids)) == 2
    assert set(r.subject_ids) <= {"subj-1", "subj-2", "subj-3", "subj-8"}
    assert r.eligible_count == 4 and r.shortage == 0 and r.seed == 7
    assert random_sample(roster, sample_size=2, seed=7, **args).subject_ids == r.subject_ids
    e = excl(r)
    assert e[Reason.unknown_tenure].count == 2 and set(e[Reason.unknown_tenure].subject_ids) == {"subj-4", "subj-5"}
    assert e[Reason.outside_tenure].count == 1 and e[Reason.outside_tenure].subject_ids == ()
    assert e[Reason.ineligible].count == 1
    assert e[Reason.invalid_roster_row].count == 1 and e[Reason.invalid_roster_row].rows == (10,)
    full = random_sample(roster, sample_size=4, seed=1, **args)
    assert sorted(full.subject_ids) == ["subj-1", "subj-2", "subj-3", "subj-8"]  # every eligible once


def test_random_sample_shortage_is_reported_never_widened(tmp_path):
    roster = load_roster(roster_settings(tmp_path), "roster-1")
    r = random_sample(roster, as_of=AS_OF, sample_size=10, filters={"group": ("g-1",)}, seed=None,
                      scope_ids={"subj-1", "subj-2", "subj-7"})
    assert r.subject_ids == ("subj-1", "subj-2") and r.shortage == 8 and r.eligible_count == 2
    assert r.seed is not None  # a generated seed is recorded
    assert excl(r)[Reason.not_in_scope].count == 5


def test_random_sample_refuses_unknown_filters(tmp_path):
    roster = load_roster(roster_settings(tmp_path), "roster-1")
    with pytest.raises(SelectionError) as e:
        random_sample(roster, as_of=AS_OF, sample_size=1, filters={"title": ("x",)}, seed=1)
    assert e.value.code == "unknown_filter"


@pytest.mark.parametrize(("overrides", "code"), [
    ({"approved": False}, "roster_not_approved"),
    ({"max_rows": 3}, "roster_too_large"),
    ({"max_bytes": 20}, "roster_too_large"),
    ({"subject_field": "missing"}, "roster_columns_missing"),
    ({"path": "/etc/hostname"}, "path_outside_import_dir"),
])
def test_roster_refusals(tmp_path, overrides, code):
    with pytest.raises(RosterUnavailable) as e:
        load_roster(roster_settings(tmp_path, **overrides), "roster-1")
    assert e.value.code == code


def test_roster_listing_shows_definitions_only(tmp_path):
    infos = list_rosters(roster_settings(tmp_path))
    assert [i.model_dump() for i in infos] == [
        {"id": "roster-1", "version": "1", "authority": "authority-1", "attributes": ("group",)}]
    with pytest.raises(RosterUnavailable):
        load_roster(roster_settings(tmp_path), "../roster-1")
