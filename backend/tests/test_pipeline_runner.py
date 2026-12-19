"""04A runner: UTC day windows, reconciliation, gaps, memory/scratch pauses and resume. Structural fixtures only."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import polars as pl
from _worker_support import T0, Clock, job, make_db, queued_job, requeue, settings

from argus.adapters.file_export import FieldMapping, FileExportAdapter, FileFormat, ImportBounds, stage_file
from argus.contracts import (
    CoverageRecord,
    CoverageState,
    Interval,
    NormalizedEvent,
    Page,
    PageCounts,
    SourceRequest,
)
from argus.jobs import cancel_job
from argus.pipeline import KIND, SourceBinding, bind_file_export, day_windows, make_runner, read_features, run
from argus.worker import Runner, Worker

SUBJECTS = ("subj-a", "subj-b")
FIELDS = ("resource", "action")
PROV = {"adapter": "fake", "adapter_version": "0", "retrieved_at": T0.isoformat()}


def ev(at: str, subj: str | None = "subj-a", res: str | None = "res-1", **kw) -> NormalizedEvent:
    data = {"source_id": "src-1", "timestamp": at, "timestamp_precision": "microsecond", "subject_ref": subj,
            "resource": res, "action": "act-1", "mapping_version": "map-1:1", "provenance": PROV}
    return NormalizedEvent.model_validate(data | kw)


class FakeAdapter:
    """Returns in-scope events for each window request; per-day failures, truncation, rejections and rogue rows."""

    def __init__(self, events, *, fail=(), truncate=(), rejected=None, rogue=None, page_size=2):
        self.events, self.fail, self.truncate = list(events), set(fail), set(truncate)
        self.rejected, self.rogue, self.page_size = rejected or {}, rogue or {}, page_size
        self.requests: list[SourceRequest] = []
        self.cancelled = False

    async def stream_pages(self, request):
        self.requests.append(request)
        day = request.interval.start.date()
        if day in self.fail:
            raise ConnectionError("source unreachable")
        rows = [e for e in self.events if request.interval.contains(e.timestamp) and e.subject_ref in
                request.subject_refs] + self.rogue.get(day, [])
        size = min(self.page_size, request.page_size or self.page_size)
        chunks = [rows[i:i + size] for i in range(0, len(rows), size)] or [[]]
        state = CoverageState.truncated if day in self.truncate else CoverageState.examined
        for n, chunk in enumerate(chunks):
            last = n == len(chunks) - 1
            yield Page(events=tuple(chunk),
                       counts=PageCounts(returned=len(chunk), rejected=self.rejected.get(day, 0) if n == 0 else 0),
                       coverage=tuple(CoverageRecord(source_id="src-1", subject_ref=s, interval=request.interval,
                                                     stage="retrieval", state=state) for s in request.subject_refs)
                       if last else (),
                       truncated=last and day in self.truncate, resumable=True)

    async def cancel(self, run_id):
        self.cancelled = True


def _setup(tmp_path, **kw):
    s = settings(tmp_path, **({"scratch_quota_bytes": 10_000_000, "scratch_total_bytes": 20_000_000,
                               "pipeline_memory_bytes": 50_000_000, "pipeline_batch_rows": 2} | kw))
    db = make_db(s)
    return s, db, queued_job(db, kind=KIND)


def _run(s, db, binder, out=None, w=None):
    """Run once; `out` receives the features read inside the job (scratch is removed when the run ends)."""
    def go(ctx):
        outcome = run(ctx, s, binder)
        if out is not None:
            out.append(read_features(ctx))
        return outcome

    if w is None:
        w = Worker(s, db, runners={}, clock=Clock())
        assert w.startup()
    w.runners = {KIND: Runner(run=go)}
    w.run_once()
    return w


def _bind(adapter, subjects=SUBJECTS):
    return lambda ctx, src: SourceBinding(adapter, subjects, FIELDS)


def _meta(db, job_id):
    with db.transaction() as conn:
        rows = conn.execute("SELECT window_start, meta_json FROM checkpoints WHERE job_id = ? ORDER BY window_start",
                            (job_id,)).fetchall()
    return {r[0][:10]: json.loads(r[1]) for r in rows}


def _day(features, day: str, subj: str = "subj-a"):
    d = datetime.fromisoformat(day).replace(tzinfo=UTC)
    return features.subject_days.filter((pl.col("window_start") == d) & (pl.col("subject_ref") == subj)).to_dicts()[0]


def test_day_windows_are_half_open_and_clipped():
    iv = Interval(start=T0 + timedelta(hours=6), end=T0 + timedelta(days=2))
    ws = day_windows(iv, "src-1")
    assert [(w.start, w.end) for w in ws] == [(T0 + timedelta(hours=6), T0 + timedelta(days=1)),
                                             (T0 + timedelta(days=1), T0 + timedelta(days=2))]


# --- reconciliation at date boundaries (real file export adapter) ------------------------------------------

MAPPING = FieldMapping(id="map-1", version="2", approved=True, approved_by="reviewer-1", timestamp_field="ts",
                       subject_field="subj", fields={"resource": "res", "action": "act"},
                       timestamp_formats=("iso8601",), timestamps_carry_offset=True, precision="microsecond")
BOUNDS = ImportBounds(max_file_bytes=10_000, max_rows=100, max_record_bytes=200, max_field_chars=60, max_fields=10,
                      max_page_size=3)
CSV = FileFormat(kind="csv", encoding="utf-8", delimiter=",", quotechar='"')
ROWS = [
    ("2026-01-01T23:59:59.999999+00:00", "subj-a", "res-1"),  # last instant of day 1
    ("2026-01-02T00:00:00+00:00", "subj-a", "res-2"),  # exactly midnight: day 2
    ("2026-01-02T01:30:00+05:00", "subj-a", "res-3"),  # local date 01-02, UTC 01-01 20:30: day 1
    ("2026-01-01T22:00:00-05:00", "subj-b", "res-1"),  # local date 01-01, UTC 01-02 03:00: day 2
    ("2026-01-03T00:00:00.000001+00:00", "subj-b", "res-1"),
    ("2026-01-05T23:59:59.999999+00:00", "subj-a", "res-1"),  # last instant of the plan interval
    ("2026-01-06T00:00:00+00:00", "subj-a", "res-1"),  # plan end is exclusive: excluded
    ("2026-01-02T12:00:00+00:00", "subj-z", "res-1"),  # not in scope: excluded
]


def test_single_source_counts_reconcile_at_date_boundaries(tmp_path):
    s, db, job_id = _setup(tmp_path)
    original = tmp_path / "orig" / "export.csv"
    original.parent.mkdir()
    original.write_text("ts,subj,res,act\n" + "".join(f"{t},{u},{r},act-1\n" for t, u, r in ROWS))
    out = []
    _run(s, db, lambda ctx, src: bind_file_export(s, ctx, src, original, CSV, MAPPING, BOUNDS, SUBJECTS, FIELDS),
         out)
    row = job(db, job_id)
    assert (row["state"], row["windows_committed"], row["windows_total"]) == ("complete", 5, 5)
    meta = _meta(db, job_id)
    assert {d: m["events"] for d, m in meta.items()} == {
        "2026-01-01": 2, "2026-01-02": 2, "2026-01-03": 1, "2026-01-04": 0, "2026-01-05": 1}

    # Same scope over the whole interval, counted by the adapter's own reconciliation.
    staged = stage_file(original, settings=s, run_id="other", source_id="src-1", bounds=BOUNDS)
    counts = asyncio.run(FileExportAdapter(staged, CSV, MAPPING, BOUNDS, settings=s).account(SourceRequest(
        run_id="other", source_id="src-1", subject_refs=SUBJECTS, fields=FIELDS,
        interval=Interval(start=T0, end=T0 + timedelta(days=5)))))
    staged.cleanup()
    assert sum(m["events"] for m in meta.values()) == counts.accepted == 6 and counts.excluded == 2

    f = out[0]
    assert f.subject_days.height == 10 and f.expired_windows == ()
    assert set(f.subject_days["coverage_state"]) == {"examined"}
    day1, day2 = _day(f, "2026-01-01"), _day(f, "2026-01-02")
    assert (day1["events"], day1["unique_resources"], day1["mapping_versions"]) == (2, 2, ["map-1:2"])
    assert (day2["events"], _day(f, "2026-01-02", "subj-b")["events"]) == (1, 1)
    assert _day(f, "2026-01-04")["events"] == 0  # examined and empty: a real zero
    assert f.action_days.filter(pl.col("subject_ref") == "subj-a")["events"].sum() == 4
    assert not (s.scratch_dir / "run-1").exists()  # features and the staged copy expire with scratch


# --- gaps --------------------------------------------------------------------------------------------------

def test_invalid_rows_are_counted_and_make_a_gap(tmp_path):
    s, db, job_id = _setup(tmp_path)
    good = [ev("2026-01-01T10:00:00+00:00"), ev("2026-01-02T10:00:00+00:00", "subj-b")]
    rogue = {
        T0.date(): [ev("2026-01-03T10:00:00+00:00")],  # outside the requested window: subj-a only
        (T0 + timedelta(days=1)).date(): [ev("2026-01-02T11:00:00+00:00", subj=None)],  # unattributable
    }
    out = []
    _run(s, db, _bind(FakeAdapter(good, rogue=rogue)), out)
    row, meta, f = job(db, job_id), _meta(db, job_id), out[0]
    assert row["state"] == "partial" and row["windows_committed"] == 5
    assert row["reason"].startswith("0 windows failed and not committed; 3 subject-days incomplete")
    assert (meta["2026-01-01"]["invalid_rows"], meta["2026-01-01"]["events"]) == (1, 1)
    assert (meta["2026-01-02"]["invalid_rows"], meta["2026-01-02"]["subjects_incomplete"]) == (1, 2)
    a1 = _day(f, "2026-01-01")
    assert (a1["coverage_state"], a1["coverage_reason"], a1["events"], a1["events_observed"]) == (
        "unknown", "invalid_outside_window", None, 1)
    assert _day(f, "2026-01-01", "subj-b")["coverage_state"] == "examined"
    assert {_day(f, "2026-01-02", x)["coverage_reason"] for x in SUBJECTS} == {"invalid_missing_subject"}
    assert _day(f, "2026-01-02", "subj-b")["events"] is None  # a gap is never zero or a count
    assert _day(f, "2026-01-03")["events"] == 0


def test_failed_window_is_a_gap_not_zero_and_resume_retries_only_it(tmp_path):
    s, db, job_id = _setup(tmp_path)
    events = [ev(f"2026-01-0{d}T10:00:00+00:00") for d in range(1, 6)]
    adapter = FakeAdapter(events, fail={(T0 + timedelta(days=2)).date()})
    out = []
    w = _run(s, db, _bind(adapter), out)
    row = job(db, job_id)
    assert row["state"] == "partial" and row["windows_committed"] == 4
    assert row["reason"].startswith("1 windows failed and not committed; 0 subject-days incomplete")
    assert "2026-01-03" not in _meta(db, job_id)
    gap = _day(out[0], "2026-01-03")
    assert (gap["coverage_state"], gap["coverage_reason"], gap["events"], gap["unique_resources"]) == (
        "failed", "source_error", None, None)

    adapter.fail.clear()
    adapter.requests.clear()
    requeue(db, job_id)
    out.clear()
    _run(s, db, _bind(adapter), out, w)
    row = job(db, job_id)
    assert (row["state"], row["windows_committed"]) == ("complete", 5)
    assert [r.interval.start.date().isoformat() for r in adapter.requests] == ["2026-01-03"]  # committed skipped
    assert _meta(db, job_id)["2026-01-03"]["events"] == 1
    # 21A-D1: the earlier attempt's committed windows keep their features (durable for the job, not the attempt)
    assert out[0].expired_windows == ()
    assert out[0].subject_days["window_start"].unique().sort().to_list() == [T0 + timedelta(days=d) for d in range(5)]
    again = _day(out[0], "2026-01-03")
    assert (again["coverage_state"], again["events"]) == ("examined", 1)


def test_truncated_and_rejected_windows_are_partial_coverage(tmp_path):
    s, db, job_id = _setup(tmp_path)
    events = [ev("2026-01-01T10:00:00+00:00"), ev("2026-01-02T10:00:00+00:00")]
    out = []
    _run(s, db, _bind(FakeAdapter(events, truncate={T0.date()}, rejected={(T0 + timedelta(days=1)).date(): 2})),
         out)
    meta, f = _meta(db, job_id), out[0]
    assert job(db, job_id)["state"] == "partial"
    assert (meta["2026-01-01"]["truncated"], meta["2026-01-02"]["source_rejected"]) == (True, 2)
    t, r = _day(f, "2026-01-01"), _day(f, "2026-01-02")
    assert (t["coverage_state"], t["events"], t["events_observed"]) == ("truncated", None, 1)
    assert (r["coverage_state"], r["coverage_reason"], r["events"]) == ("unknown", "source_rejected_rows", None)
    assert [c.state for c in f.coverage() if c.subject_ref == "subj-a"][:3] == [
        CoverageState.truncated, CoverageState.unknown, CoverageState.examined]


# --- limits ------------------------------------------------------------------------------------------------

def test_unset_limits_pause_before_any_query(tmp_path):
    s, db, job_id = _setup(tmp_path, pipeline_memory_bytes=None)
    adapter = FakeAdapter([])
    _run(s, db, _bind(adapter))
    assert (job(db, job_id)["state"], job(db, job_id)["error_code"]) == ("paused", "pipeline_limits_unset")
    assert adapter.requests == []


def test_memory_over_limit_pauses_with_checkpoint(tmp_path):
    s, db, job_id = _setup(tmp_path, pipeline_memory_bytes=100)  # one 2-row batch is larger than this
    _run(s, db, _bind(FakeAdapter([ev("2026-01-01T10:00:00+00:00"), ev("2026-01-01T11:00:00+00:00")])))
    row = job(db, job_id)
    assert (row["state"], row["error_code"], row["windows_committed"]) == ("paused", "memory_limit", 0)
    assert not (s.scratch_dir / "run-1").exists()


def test_spill_in_a_run_gives_the_in_memory_counts(tmp_path):
    events = [ev(f"2026-01-01T10:00:{i:02d}+00:00", res=f"res-{i % 3}") for i in range(40)]
    results = {}
    for name, memory in (("memory", 50_000_000), ("spill", 8_000_000)):
        s, db, job_id = _setup(tmp_path / name, pipeline_memory_bytes=memory, pipeline_batch_rows=6000)
        out = []
        big = FakeAdapter(events * 3000, page_size=6000)  # ~10 MB of frames on day 1
        _run(s, db, _bind(big), out)
        assert job(db, job_id)["state"] == "complete"
        results[name] = (_meta(db, job_id), out[0].subject_days, out[0].action_days)
    (m1, s1, a1), (m2, s2, a2) = results["memory"], results["spill"]
    assert (m1["2026-01-01"]["spilled"], m2["2026-01-01"]["spilled"]) == (False, True)
    assert m1["2026-01-01"]["events"] == m2["2026-01-01"]["events"] == 120000
    assert s1.equals(s2) and a1.equals(a2)


def test_scratch_quota_exhausted_by_spill_pauses(tmp_path):
    s, db, job_id = _setup(tmp_path, pipeline_memory_bytes=5_000_000, pipeline_batch_rows=6000,
                           scratch_quota_bytes=1000)
    events = [ev(f"2026-01-01T10:00:{i:02d}+00:00") for i in range(40)]
    _run(s, db, _bind(FakeAdapter(events * 3000, page_size=6000)))
    row = job(db, job_id)
    assert (row["state"], row["error_code"], row["windows_committed"]) == ("paused", "scratch_quota_exceeded", 0)


def test_cancel_during_stream_cancels_the_adapter(tmp_path):
    s, db, job_id = _setup(tmp_path)

    class Cancelling(FakeAdapter):
        async def stream_pages(self, request):
            with db.transaction() as conn:
                cancel_job(conn, job_id)
            async for p in super().stream_pages(request):
                yield p

    adapter = Cancelling([ev("2026-01-01T10:00:00+00:00")])
    _run(s, db, _bind(adapter))
    assert job(db, job_id)["state"] == "cancelled" and adapter.cancelled


def test_default_binder_fails_with_adapter_unavailable(tmp_path):
    s, db, job_id = _setup(tmp_path)
    w = Worker(s, db, runners={KIND: make_runner(s)}, clock=Clock())
    w.startup()
    w.run_once()
    assert (job(db, job_id)["state"], job(db, job_id)["error_code"]) == ("failed", "adapter_unavailable")
