"""03A import: formats, accounting, timezone, scope, paging, evidence, aggregate. Structural fixtures only."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from argus.adapters.file_export import (
    FieldMapping,
    FileExportAdapter,
    FileFormat,
    ImportBounds,
    MappingNotApproved,
    stage_file,
)
from argus.contracts import (
    AggregateRequest,
    CoverageState,
    EventRef,
    EvidenceStatus,
    HealthStatus,
    Interval,
    SourceAdapter,
    SourceRequest,
)
from argus.settings import Settings

# Test-only bounds; production bounds are site configuration (P-007).
BOUNDS = ImportBounds(
    max_file_bytes=10_000,
    max_rows=100,
    max_record_bytes=200,
    max_field_chars=50,
    max_fields=10,
    max_page_size=2,
)
CSV = FileFormat(kind="csv", encoding="utf-8", delimiter=",", quotechar='"')
JSON = FileFormat(kind="json", encoding="utf-8")
JSONL = FileFormat(kind="jsonl", encoding="utf-8")
MAPPING = FieldMapping(
    id="map-1",
    version="3",
    approved=True,
    approved_by="reviewer-1",
    timestamp_field="ts",
    subject_field="subj",
    fields={"resource": "res", "action": "act"},
    timestamp_formats=("iso8601",),
    timestamps_carry_offset=True,
    precision="second",
    required=("res",),
)
T0 = datetime(2026, 1, 1, tzinfo=UTC)
IV = Interval(start=T0, end=T0 + timedelta(days=2))


def _req(**kw):
    data = {
        "run_id": "run-1",
        "source_id": "src-1",
        "subject_refs": ("subj-a",),
        "fields": ("resource", "action"),
        "interval": IV,
    }
    return SourceRequest(**(data | kw))


def _adapter(tmp_path, text, fmt=CSV, mapping=MAPPING, bounds=BOUNDS, name="export.csv"):
    d = tmp_path / "orig"
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(text, encoding="utf-8")
    staged = stage_file(
        p,
        settings=Settings(scratch_dir=tmp_path / "scratch"),
        run_id="run-1",
        source_id="src-1",
        bounds=bounds,
    )
    return FileExportAdapter(staged, fmt, mapping, bounds, settings=Settings(state_dir=tmp_path / "state"))


def _pages(adapter, req):
    async def go():
        return [p async for p in adapter.stream_pages(req)]

    return asyncio.run(go())


def _events(adapter, req):
    return [e for p in _pages(adapter, req) for e in p.events]


GOOD_CSV = (
    "ts,subj,res,act\n"
    "2026-01-01T10:00:00Z,subj-a,res-1,act-1\n"
    "2026-01-01T09:00:00+02:00,subj-a,res-2,act-1\n"
    "2026-01-02T00:00:00Z,subj-b,res-1,act-1\n"
    "2025-12-31T23:59:59Z,subj-a,res-1,act-1\n"
)


def test_implements_source_adapter_protocol(tmp_path):
    adapter = _adapter(tmp_path, GOOD_CSV)
    assert isinstance(adapter, SourceAdapter)
    caps = adapter.capabilities()
    assert caps.adapter == "file_export" and caps.aggregate and caps.stream and caps.evidence_lookup
    assert caps.max_page_size == 2 and "resource" in caps.fields


def test_csv_accounting_scope_and_event_shape(tmp_path):
    adapter = _adapter(tmp_path, GOOD_CSV)
    counts = asyncio.run(adapter.account(_req()))
    assert (counts.rows_read, counts.accepted, counts.excluded, counts.rejected) == (4, 2, 2, 0)
    assert counts.excluded_by_reason == {"outside_subjects": 1, "outside_interval": 1}
    events = _events(adapter, _req())
    # ordered by (UTC timestamp, row number): row 2 is 07:00Z, row 1 is 10:00Z
    assert [e.raw_locator for e in events] == ["row:2", "row:1"]
    e = events[0]
    assert e.timestamp == datetime(2026, 1, 1, 7, tzinfo=UTC) and e.original_offset_minutes == 120
    assert e.mapping_version == "map-1:3" and e.subject_ref == "subj-a" and e.resource == "res-2"
    assert e.timestamp_precision == "second"
    assert e.provenance.adapter == "file_export"
    assert e.provenance.snapshot_ref == "sha256:" + adapter.staged.sha256
    assert {e.subject_ref for e in events} == {"subj-a"}


def test_fields_are_not_widened(tmp_path):
    events = _events(_adapter(tmp_path, GOOD_CSV), _req(fields=("resource",)))
    assert events and all(e.action is None and e.resource for e in events)


def test_json_array_and_jsonl_formats(tmp_path):
    rows = [
        {"ts": "2026-01-01T00:00:00Z", "subj": "subj-a", "res": "res-1", "act": 1},
        {"ts": "2026-01-01T00:00:01Z", "subj": "subj-a", "res": "res-2"},
    ]
    a = _adapter(tmp_path / "a", json.dumps(rows), fmt=JSON, name="e.json")
    b = _adapter(tmp_path / "b", "\n".join(json.dumps(r) for r in rows) + "\n\n", fmt=JSONL, name="e.jsonl")
    for adapter in (a, b):
        events = _events(adapter, _req())
        assert [(e.raw_locator, e.resource, e.action) for e in events] == [
            ("row:1", "res-1", "1"),
            ("row:2", "res-2", None),
        ]


def test_malformed_rows_are_counted_by_reason(tmp_path):
    text = (
        "ts,subj,res,act\n"
        "2026-01-01T00:00:00Z,subj-a,res-1,act-1\n"  # accepted
        "2026-01-01T00:00:00Z,subj-a,res-1\n"  # column_count
        "not-a-time,subj-a,res-1,act-1\n"  # invalid_timestamp
        "2026-01-01T00:00:00Z,subj-a,,act-1\n"  # missing_required (res)
        "2026-01-01T00:00:00Z,,res-1,act-1\n"  # missing_required (subject)
        "2026-01-01T00:00:00,subj-a,res-1,act-1\n"  # naive_timestamp
        f"2026-01-01T00:00:00Z,subj-a,{'r' * 60},act-1\n"  # oversize_field
        f"2026-01-01T00:00:00Z,subj-a,res-1,{'a' * 250}\n"  # oversize_record
        '2026-01-01T00:00:00Z,subj-a,"res-1\n'  # unterminated quote at EOF: csv_parse_error
    )
    counts = asyncio.run(_adapter(tmp_path, text).account(_req()))
    assert counts.accepted == 1 and counts.excluded == 0
    assert counts.rejected_by_reason == {
        "column_count": 1,
        "invalid_timestamp": 1,
        "missing_required": 2,
        "naive_timestamp": 1,
        "oversize_field": 1,
        "oversize_record": 1,
        "csv_parse_error": 1,
    }
    assert counts.rows_read == 9 == counts.accepted + counts.excluded + counts.rejected


def test_jsonl_malformed_rows(tmp_path):
    text = (
        '{"ts": "2026-01-01T00:00:00Z", "subj": "subj-a", "res": "res-1"}\n'
        "{not json\n"
        "[1, 2]\n"
        '{"ts": "2026-01-01T00:00:00Z", "subj": "subj-a", "res": {"k": 1}}\n'
        '{"ts": 5, "subj": "subj-a", "res": "res-1"}\n' + json.dumps({f"k{i}": i for i in range(11)}) + "\n"
    )
    counts = asyncio.run(_adapter(tmp_path, text, fmt=JSONL, name="e.jsonl").account(_req()))
    assert counts.rejected_by_reason == {
        "invalid_json": 1,
        "not_object": 1,
        "non_scalar_value": 1,
        "invalid_timestamp": 1,
        "too_many_fields": 1,
    }
    assert counts.rows_read == 6 and counts.accepted == 1


def test_invalid_encoding_is_a_row_rejection(tmp_path):
    d = tmp_path / "orig"
    d.mkdir()
    p = d / "e.jsonl"
    p.write_bytes(b'{"ts": "2026-01-01T00:00:00Z", "subj": "subj-a", "res": "res-1"}\n{"res": "\xff"}\n')
    staged = stage_file(
        p, settings=Settings(scratch_dir=tmp_path / "s"), run_id="run-1", source_id="src-1", bounds=BOUNDS
    )
    counts = asyncio.run(FileExportAdapter(staged, JSONL, MAPPING, BOUNDS, settings=Settings(state_dir=tmp_path / "state")).account(_req()))
    assert counts.rejected_by_reason == {"invalid_encoding": 1} and counts.accepted == 1


def test_multiline_quoted_csv_field_is_one_row(tmp_path):
    text = (
        'ts,subj,res,act\n2026-01-01T00:00:00Z,subj-a,"res\n1",act-1\n2026-01-01T00:00:01Z,subj-a,res-2,a\n'
    )
    events = _events(_adapter(tmp_path, text), _req())
    assert [(e.raw_locator, e.resource) for e in events] == [("row:1", "res\n1"), ("row:2", "res-2")]


def test_whole_file_failures_report_failed_coverage(tmp_path):
    bad_header = _adapter(tmp_path / "a", "ts,subj,act\n2026-01-01T00:00:00Z,subj-a,a\n")  # mapped res absent
    bad_doc = _adapter(tmp_path / "b", "{not json", fmt=JSON, name="e.json")
    for adapter, reason in ((bad_header, "mapping_column_missing"), (bad_doc, "invalid_json_document")):
        pages = _pages(adapter, _req())
        assert len(pages) == 1 and pages[0].events == () and not pages[0].resumable
        assert [c.state for c in pages[0].coverage] == [CoverageState.failed]
        assert pages[0].coverage[0].reason == reason
        counts = asyncio.run(adapter.account(_req()))
        assert counts.failure == reason and counts.rows_read == 0


def test_max_rows_truncation_is_reported(tmp_path):
    rows = "".join(f"2026-01-01T00:00:0{i}Z,subj-a,res-{i},a\n" for i in range(5))
    adapter = _adapter(tmp_path, "ts,subj,res,act\n" + rows, bounds=BOUNDS.model_copy(update={"max_rows": 3}))
    counts = asyncio.run(adapter.account(_req()))
    assert counts.truncated and counts.rows_read == 3 and counts.accepted == 3
    pages = _pages(adapter, _req())
    assert pages[-1].truncated
    assert [c.state for c in pages[-1].coverage] == [CoverageState.truncated]
    assert pages[-1].counts.matched_total is None  # partial read: total unknown


def test_exact_max_rows_is_not_truncation(tmp_path):
    rows = "".join(f"2026-01-01T00:00:0{i}Z,subj-a,res-{i},a\n" for i in range(3))
    adapter = _adapter(
        tmp_path, "ts,subj,res,act\n" + rows + "\n", bounds=BOUNDS.model_copy(update={"max_rows": 3})
    )
    counts = asyncio.run(adapter.account(_req()))
    assert not counts.truncated and counts.rows_read == 3


def test_naive_time_with_declared_timezone_and_dst(tmp_path):
    mapping = MAPPING.model_copy(update={"timezone": "America/New_York", "timestamps_carry_offset": False})
    text = (
        "ts,subj,res,act\n"
        "2026-03-08T01:30:00,subj-a,res-1,a\n"  # EST, -05:00
        "2026-03-08T02:30:00,subj-a,res-2,a\n"  # skipped by spring-forward: nonexistent
        "2026-03-08T03:30:00,subj-a,res-3,a\n"  # EDT, -04:00
        "2026-11-01T01:30:00,subj-a,res-4,a\n"  # repeated by fall-back: ambiguous
        "2026-03-08T12:00:00+00:00,subj-a,res-5,a\n"  # explicit offset is kept
    )
    adapter = _adapter(tmp_path, text, mapping=mapping)
    req = _req(
        interval=Interval(start=datetime(2026, 3, 1, tzinfo=UTC), end=datetime(2026, 12, 1, tzinfo=UTC))
    )
    counts = asyncio.run(adapter.account(req))
    assert counts.rejected_by_reason == {"nonexistent_local_time": 1, "ambiguous_local_time": 1}
    got = [(e.resource, e.timestamp, e.original_offset_minutes) for e in _events(adapter, req)]
    assert got == [
        ("res-1", datetime(2026, 3, 8, 6, 30, tzinfo=UTC), -300),
        ("res-3", datetime(2026, 3, 8, 7, 30, tzinfo=UTC), -240),
        ("res-5", datetime(2026, 3, 8, 12, tzinfo=UTC), 0),
    ]


def test_strptime_formats(tmp_path):
    mapping = MAPPING.model_copy(update={"timestamp_formats": ("%d/%m/%Y %H:%M:%S %z", "iso8601")})
    text = "ts,subj,res,act\n01/01/2026 05:00:00 +0100,subj-a,res-1,a\n2026-01-01T03:00:00Z,subj-a,res-2,a\n"
    events = _events(_adapter(tmp_path, text, mapping=mapping), _req())
    assert [(e.resource, e.timestamp.hour) for e in events] == [("res-2", 3), ("res-1", 4)]


def test_unapproved_mapping_is_refused(tmp_path):
    unapproved = MAPPING.model_copy(update={"approved": False, "approved_by": None})
    with pytest.raises(MappingNotApproved):
        _adapter(tmp_path, GOOD_CSV, mapping=unapproved)


def test_cursor_resume_yields_the_same_remaining_rows(tmp_path):
    rows = "".join(f"2026-01-01T00:00:0{9 - i}Z,subj-a,res-{i},a\n" for i in range(5))
    rows += "2026-01-01T00:00:05Z,subj-a,res-dup,a\n"  # repeated timestamp: row number breaks the tie
    adapter = _adapter(tmp_path, "ts,subj,res,act\n" + rows)
    pages = _pages(adapter, _req())
    assert [len(p.events) for p in pages] == [2, 2, 2]
    assert pages[0].counts.rejected == 0 and pages[0].counts.matched_total == 6
    assert all(p.resumable for p in pages) and pages[-1].next_cursor is None
    all_locators = [e.raw_locator for p in pages for e in p.events]
    assert all_locators == ["row:5", "row:6", "row:4", "row:3", "row:2", "row:1"]
    resumed = _events(adapter, _req(cursor=pages[0].next_cursor))
    assert [e.raw_locator for e in resumed] == all_locators[2:]
    # a cursor from another staged file is refused
    other = _adapter(tmp_path / "o", "ts,subj,res,act\n2026-01-01T00:00:00Z,subj-a,res-x,a\n")
    with pytest.raises(ValueError):
        _events(other, _req(cursor=pages[0].next_cursor))


def test_budget_max_rows_truncates_and_stays_resumable(tmp_path):
    rows = "".join(f"2026-01-01T00:00:0{i}Z,subj-a,res-{i},a\n" for i in range(5))
    adapter = _adapter(tmp_path, "ts,subj,res,act\n" + rows)
    pages = _pages(adapter, _req(budget={"max_rows": 3}))
    assert sum(len(p.events) for p in pages) == 3
    assert pages[-1].truncated and pages[-1].next_cursor
    assert pages[-1].coverage[0].state is CoverageState.truncated


def test_coverage_per_subject_is_examined(tmp_path):
    pages = _pages(_adapter(tmp_path, GOOD_CSV), _req(subject_refs=("subj-a", "subj-c")))
    cov = {c.subject_ref: c for c in pages[-1].coverage}
    assert cov["subj-a"].state is CoverageState.examined and cov["subj-a"].processed_records == 2
    assert cov["subj-c"].state is CoverageState.examined and cov["subj-c"].processed_records == 0
    assert all(c.interval == IV for c in cov.values())


def test_aggregate_daily_counts_per_subject(tmp_path):
    adapter = _adapter(tmp_path, GOOD_CSV)
    areq = AggregateRequest(**_req(subject_refs=("subj-a", "subj-b")).model_dump())
    result = asyncio.run(adapter.aggregate(areq))
    got = {(dict(b.key)["subject_ref"], b.interval.start.day): b.count for b in result.buckets}
    assert got == {("subj-a", 1): 2, ("subj-a", 2): 0, ("subj-b", 1): 0, ("subj-b", 2): 1}
    assert not result.truncated and {c.state for c in result.coverage} == {CoverageState.examined}


def test_evidence_lookup_rereads_row_and_expires_after_cleanup(tmp_path):
    adapter = _adapter(tmp_path, GOOD_CSV)
    found = asyncio.run(adapter.evidence_lookup(EventRef(source_id="src-1", raw_locator="row:2"), _req()))
    assert found.status is EvidenceStatus.found and found.event.resource == "res-2"
    scoped = asyncio.run(adapter.evidence_lookup(EventRef(source_id="src-1", raw_locator="row:3"), _req()))
    assert scoped.status is EvidenceStatus.unauthorized and scoped.event is None
    missing = asyncio.run(adapter.evidence_lookup(EventRef(source_id="src-1", raw_locator="row:99"), _req()))
    assert missing.status is EvidenceStatus.not_found
    adapter.cleanup()
    gone = asyncio.run(adapter.evidence_lookup(EventRef(source_id="src-1", raw_locator="row:2"), _req()))
    assert gone.status is EvidenceStatus.expired and gone.event is None


def test_health_and_estimate(tmp_path):
    adapter = _adapter(tmp_path, GOOD_CSV)
    assert asyncio.run(adapter.health()).status is HealthStatus.ok
    est = asyncio.run(adapter.estimate(_req()))
    assert est.rows is None and est.transfer_bytes == adapter.staged.size
    adapter.staged.original.chmod(0o644)
    adapter.staged.original.unlink()
    assert asyncio.run(adapter.health()).status is HealthStatus.unavailable


def test_cancel_stops_streaming_and_cleans_scratch(tmp_path):
    adapter = _adapter(tmp_path, GOOD_CSV)
    asyncio.run(adapter.cancel("run-1"))
    assert _pages(adapter, _req()) == []
    assert not adapter.staged.path.exists()


def test_request_for_other_source_is_refused(tmp_path):
    with pytest.raises(ValueError):
        _events(_adapter(tmp_path, GOOD_CSV), _req(source_id="src-2"))


# --- signed cursors (security review) ------------------------------------------------------------------------


def test_cursor_is_signed_and_scope_bound(tmp_path):
    from argus.adapters.common import CursorInvalid

    rows = "".join(f"2026-01-01T00:00:0{i}Z,subj-a,res-{i},a\n" for i in range(5))
    adapter = _adapter(tmp_path, "ts,subj,res,act\n" + rows)
    cursor = _pages(adapter, _req())[0].next_cursor
    payload, _, mac = cursor.partition(".")
    assert mac and "row" not in cursor
    flipped = payload[:-1] + ("A" if payload[-1] != "A" else "B")
    for bad in (f"{flipped}.{mac}", f"{payload}.{mac[:-1]}x", payload, "", "abc.def.1.2"):
        with pytest.raises(CursorInvalid):
            _events(adapter, _req(cursor=bad))
    with pytest.raises(CursorInvalid):  # same file, another scope
        _events(adapter, _req(cursor=cursor, subject_refs=("subj-b",)))
    other_key = FileExportAdapter(adapter.staged, CSV, MAPPING, BOUNDS, settings=Settings(state_dir=tmp_path / "o"))
    with pytest.raises(CursorInvalid):  # another deployment's key
        _events(other_key, _req(cursor=cursor))


# --- permission denied -> unauthorized, never zero (04D) ------------------------------------------------------


def _unreadable(tmp_path):
    import os

    d = tmp_path / "orig"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "export.csv"
    p.write_text(GOOD_CSV, encoding="utf-8")
    p.chmod(0)
    if os.access(p, os.R_OK):
        pytest.skip("running with privileges that bypass file permissions")
    return p


def test_unreadable_export_is_unauthorized_never_zero(tmp_path):
    from argus.adapters.file_export import UnreadableFile

    p = _unreadable(tmp_path)
    staged = stage_file(p, settings=Settings(scratch_dir=tmp_path / "scratch"), run_id="run-1", source_id="src-1",
                        bounds=BOUNDS)
    assert isinstance(staged, UnreadableFile) and not (tmp_path / "scratch").exists()
    adapter = FileExportAdapter(staged, CSV, MAPPING, BOUNDS, settings=Settings(state_dir=tmp_path / "state"))
    [page] = _pages(adapter, _req())
    assert {c.state for c in page.coverage} == {CoverageState.unauthorized} and not page.events
    assert all(c.processed_records is None for c in page.coverage) and page.warnings[0].code == "unauthorized"
    agg = asyncio.run(adapter.aggregate(AggregateRequest(**_req().model_dump())))
    assert {c.state for c in agg.coverage} == {CoverageState.unauthorized} and agg.buckets == ()
    assert asyncio.run(adapter.health()).status is HealthStatus.unauthorized
    ev = asyncio.run(adapter.evidence_lookup(EventRef(source_id="src-1", raw_locator="row:1"), _req()))
    assert ev.status is EvidenceStatus.unauthorized
    assert asyncio.run(adapter.account(_req())).failure == "unauthorized"
    p.chmod(0o600)


def test_staged_copy_unreadable_mid_run_is_unauthorized(tmp_path):
    import os

    adapter = _adapter(tmp_path, GOOD_CSV)
    adapter.staged.path.chmod(0)
    if os.access(adapter.staged.path, os.R_OK):
        pytest.skip("running with privileges that bypass file permissions")
    [page] = _pages(adapter, _req())
    assert {c.state for c in page.coverage} == {CoverageState.unauthorized}


# --- declared covered period (04D) -----------------------------------------------------------------------------


def _covered(tmp_path, text=GOOD_CSV, **period):
    a = _adapter(tmp_path, text)
    return FileExportAdapter(a.staged, CSV, MAPPING, BOUNDS, settings=a.settings, **period)


def test_days_outside_declared_period_are_absent_never_zero(tmp_path):
    adapter = _covered(tmp_path, covered_from=T0 + timedelta(days=1), covered_to=T0 + timedelta(days=2))
    day = timedelta(days=1)
    before = _pages(adapter, _req(interval=Interval(start=T0, end=T0 + day)))
    assert len(before) == 1 and not before[0].events
    assert {(c.state, c.reason, c.processed_records) for c in before[0].coverage} == {
        (CoverageState.absent, "outside_export_period", None)}
    after = _pages(adapter, _req(interval=Interval(start=T0 + 2 * day, end=T0 + 3 * day)))
    assert {c.state for c in after[0].coverage} == {CoverageState.absent}
    inside = _pages(adapter, _req(interval=Interval(start=T0 + day, end=T0 + 2 * day), subject_refs=("subj-b",)))
    assert {c.state for c in inside[-1].coverage} == {CoverageState.examined}
    assert sum(len(p.events) for p in inside) == 1
    # a request straddling the boundary keeps its rows as observed but is not a complete count
    straddle = _pages(adapter, _req(subject_refs=("subj-b",)))
    assert sum(len(p.events) for p in straddle) == 1
    assert {(c.state, c.reason) for c in straddle[-1].coverage} == {(CoverageState.absent, "outside_export_period")}
    agg = asyncio.run(adapter.aggregate(AggregateRequest(**_req(subject_refs=("subj-a", "subj-b")).model_dump())))
    got = {(dict(b.key)["subject_ref"], b.interval.start.day): b.count for b in agg.buckets}
    assert got == {("subj-a", 1): None, ("subj-b", 1): None, ("subj-a", 2): 0, ("subj-b", 2): 1}
    assert {c.state for c in agg.coverage} == {CoverageState.absent}


def test_covered_period_must_be_ordered_and_utc(tmp_path):
    with pytest.raises(ValueError):
        _covered(tmp_path, covered_from=T0 + timedelta(days=1), covered_to=T0)
    with pytest.raises(ValueError):
        _covered(tmp_path / "b", covered_from=datetime(2026, 1, 1))


# --- per-day rejection accounting (09C) -----------------------------------------------------------------------


def test_rejections_are_attributed_to_their_day(tmp_path):
    text = ("ts,subj,res,act\n"
            "2026-01-01T10:00:00Z,subj-a,res-1,act-1\n"
            "2026-01-02T10:00:00Z,subj-a,,act-1\n"  # dated: missing_required on day 2 only
            "2026-01-02T11:00:00Z,subj-a,res-2,act-1\n")
    adapter = _adapter(tmp_path, text)
    day = timedelta(days=1)
    d1 = _pages(adapter, _req(interval=Interval(start=T0, end=T0 + day)))
    d2 = _pages(adapter, _req(interval=Interval(start=T0 + day, end=T0 + 2 * day)))
    assert d1[0].counts.rejected == 0 and d2[0].counts.rejected == 1
    assert asyncio.run(adapter.account(_req())).rejected_by_reason == {"missing_required": 1}
    undated = _adapter(tmp_path / "u", text + "not-a-time,subj-a,res-3,act-1\n")
    u1 = _pages(undated, _req(interval=Interval(start=T0, end=T0 + day)))
    u2 = _pages(undated, _req(interval=Interval(start=T0 + day, end=T0 + 2 * day)))
    assert (u1[0].counts.rejected, u2[0].counts.rejected) == (1, 2)  # unknown day: reported to every request
    m1 = asyncio.run(adapter.snapshot(_req(interval=Interval(start=T0, end=T0 + day))))
    assert ":rejected:0:" in m1


def test_indexed_aggregate_attributes_rejections_like_a_scan(tmp_path):
    text = ("ts,subj,res,act\n2026-01-01T10:00:00Z,subj-a,res-1,act-1\n2026-01-02T10:00:00Z,subj-a,,act-1\n"
            "bad,subj-a,res-3,act-1\n")
    a = _adapter(tmp_path, text)
    day = timedelta(days=1)
    for index_rows in (None, 100):
        ad = FileExportAdapter(a.staged, CSV, MAPPING, BOUNDS, settings=a.settings, aggregate_index_rows=index_rows)
        res = asyncio.run(ad.aggregate(AggregateRequest(**_req(interval=Interval(start=T0, end=T0 + day)).model_dump())))
        assert res.warnings[0].message.startswith("1 malformed rows rejected")
