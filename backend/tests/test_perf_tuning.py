"""19B tuning equivalence: every optimization against the code path it replaced, on the same tiny scope.

- file_export paging with read-ahead versus the per-page rescan it replaced (copied below as the reference);
- file_export aggregate index versus the full scan (the scan path is kept and is the reference);
- the vectorized invalid-row tally versus the row loop it replaced (copied below);
- whole planned runs through the worker, untuned versus tuned settings, compared with the 09C reconciliation
  (`evaluation.reconcile.compare`) plus the committed checkpoint and per-subject coverage rows.
Timings are not asserted: these fixtures say nothing about speed at scale (docs/perf/tuning.md). Scan counts are.
Structural fixtures only: opaque tokens and a handful of inline rows.
"""

import asyncio
import json
from collections import Counter
from datetime import UTC, datetime, timedelta

import polars as pl
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from argus.adapters.file_export import FieldMapping, FileExportAdapter, FileFormat, ImportBounds, stage_file
from argus.adapters.file_export import adapter as fe
from argus.app import create_app
from argus.auth import create_session, create_user
from argus.contracts import (
    AggregateRequest,
    CoverageState,
    Interval,
    NormalizedEvent,
    Page,
    PageCounts,
    SourceRequest,
)
from argus.db import SourceConfig, save_source
from argus.evaluation.reconcile import compare
from argus.jobs.binding import default_factory, make_binder
from argus.jobs.runners import build_runners
from argus.pipeline import runner as pipeline_runner
from argus.pipeline.schema import to_frame
from argus.settings import Settings
from argus.worker import Window, Worker

T0 = datetime(2026, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)
CSV = FileFormat(kind="csv", encoding="utf-8", delimiter=",", quotechar='"')
MAPPING = FieldMapping(id="map-1", version="1", approved=True, approved_by="reviewer-1", timestamp_field="ts",
                       subject_field="subj", fields={"resource": "res", "action": "act", "process.pid": "pid"},
                       timestamp_formats=("iso8601",), timestamps_carry_offset=True, precision="second")


def bounds(max_rows=100, page=3):
    return ImportBounds(max_file_bytes=20_000, max_rows=max_rows, max_record_bytes=200, max_field_chars=60,
                        max_fields=10, max_page_size=page)


def export_rows(malformed: bool = True) -> str:
    """Rows over three days and three subjects with timestamp ties, out-of-scope subjects, rows outside the
    interval and (unless malformed=False) malformed rows (bad timestamp, non-numeric pid)."""
    rows = []
    for i in range(24):
        subj = ("subj-a", "subj-b", "subj-c")[i % 3]
        ts = T0 + (i % 3) * DAY + timedelta(hours=(i * 5) % 24, minutes=0 if i % 4 else 30)
        rows.append(f"{ts.isoformat()},{subj},res-{i % 5},act-{i % 2},{i}")
    rows[5] = rows[9] = f"{(T0 + DAY).isoformat()},subj-a,res-1,act-1,5"  # equal timestamps: row number decides
    rows += [f"{(T0 - DAY).isoformat()},subj-a,res-1,act-1,3", f"{(T0 + 5 * DAY).isoformat()},subj-b,res-1,act-1,4"]
    if malformed:
        rows += ["not-a-time,subj-a,res-1,act-1,1", f"{T0.isoformat()},subj-b,res-1,act-1,pid-x"]
    return "ts,subj,res,act,pid\n" + "".join(r + "\n" for r in rows)


def make_adapter(tmp_path, b=None, **kw):
    d = tmp_path / "orig"
    d.mkdir(parents=True, exist_ok=True)
    (d / "export.csv").write_text(export_rows(), encoding="utf-8")
    b = b or bounds()
    staged = stage_file(d / "export.csv", settings=Settings(scratch_dir=tmp_path / "scratch"), run_id="run-1",
                        source_id="src-1", bounds=b)
    return FileExportAdapter(staged, CSV, MAPPING, b, settings=Settings(state_dir=tmp_path / "state"), **kw)


def req(**kw) -> SourceRequest:
    data = {"run_id": "run-1", "source_id": "src-1", "subject_refs": ("subj-a", "subj-b"),
            "fields": ("resource", "action"), "interval": Interval(start=T0, end=T0 + 3 * DAY)}
    return SourceRequest(**(data | kw))


@pytest.fixture
def scans(monkeypatch):
    """Counts full scans of the staged copy (RowReader iterations)."""
    n = Counter()

    class Counting(fe.RowReader):
        def __iter__(self):
            n["scans"] += 1
            return super().__iter__()

    monkeypatch.setattr(fe, "RowReader", Counting)
    return n


# --- reference: file_export paging before 19B (one scan per page) ----------------------------------------------

async def legacy_stream_pages(self: FileExportAdapter, request: SourceRequest):
    self._check(request)
    after, emitted = self._decode_cursor(request)
    limit = request.budget.max_rows
    size = min(request.page_size or self.bounds.max_page_size, self.bounds.max_page_size)
    first = request.cursor is None
    while not self._cancelled:
        take = size if limit is None else max(0, min(size, limit - emitted))
        tally = fe._Tally()
        top = await asyncio.to_thread(self._next_rows, request, tally, after, take)
        more = len(top) > take
        rows = top[:take]
        emitted += len(rows)
        if rows:
            after = (rows[-1][0], rows[-1][1])
        budget_hit = more and limit is not None and emitted >= limit
        done = not more or budget_hit
        yield Page(
            events=tuple(e for _, _, e in rows),
            counts=PageCounts(returned=len(rows), matched_total=None if tally.truncated else tally.per_subject.total(),
                              rejected=tally.rejected_here if first else 0),
            coverage=self._coverage(request, tally, budget_hit=budget_hit) if done else (),
            truncated=tally.truncated or budget_hit,
            warnings=self._notices(tally) if first else (),
            next_cursor=self._encode_cursor(request, after, emitted) if more else None,
            resumable=True,
        )
        first = False
        if done:
            return


def collect(gen) -> list[dict]:
    async def go():
        return [p.model_dump(mode="json") async for p in gen]

    return asyncio.run(go())


CASES = [  # (bounds kwargs, request kwargs)
    ({}, {}),
    ({}, {"page_size": 1}),
    ({}, {"page_size": 2, "budget": {"max_rows": 5}}),
    ({}, {"budget": {"max_rows": 3}}),  # budget exactly one page
    ({"max_rows": 12}, {"page_size": 2}),  # read bound truncates the scan
    ({}, {"subject_refs": ("subj-c",), "fields": ("resource",)}),
    ({}, {"interval": Interval(start=T0 + timedelta(hours=7), end=T0 + DAY + timedelta(hours=3))}),
]


@pytest.mark.parametrize(("bkw", "rkw"), CASES)
@pytest.mark.parametrize("ahead", [1, 2, 3, 50])
def test_read_ahead_pages_equal_the_per_page_rescan(tmp_path, bkw, rkw, ahead):
    adapter = make_adapter(tmp_path, bounds(**bkw), read_ahead_pages=ahead)
    before = collect(legacy_stream_pages(adapter, req(**rkw)))
    after = collect(adapter.stream_pages(req(**rkw)))
    assert after == before  # events (evidence locators), counts, coverage, warnings and cursors
    assert sum(len(p["events"]) for p in before) > 0 or rkw.get("subject_refs") == ("subj-c",)
    # resuming from every cursor of the old path gives the same remaining pages
    for p in before:
        if p["next_cursor"]:
            r = req(**rkw, cursor=p["next_cursor"])
            assert collect(adapter.stream_pages(r)) == collect(legacy_stream_pages(adapter, r))


def test_read_ahead_reduces_scans_per_window(tmp_path, scans):
    adapter = make_adapter(tmp_path, read_ahead_pages=1)
    pages = collect(adapter.stream_pages(req(page_size=1)))
    one = scans["scans"]
    scans.clear()
    adapter.read_ahead_pages = 4
    assert collect(adapter.stream_pages(req(page_size=1))) == pages
    assert len(pages) > 4 and one == len(pages) and scans["scans"] == -(-len(pages) // 4)


def test_read_ahead_stops_on_cancel_between_pages(tmp_path):
    adapter = make_adapter(tmp_path, read_ahead_pages=10)

    async def go():
        got = []
        async for p in adapter.stream_pages(req(page_size=1)):
            got.append(p)
            await adapter.cancel("run-1")
        return got

    assert len(asyncio.run(go())) == 1


# --- aggregate index versus scan --------------------------------------------------------------------------------

AGG = [
    {},
    {"bucket": "hour"},
    {"interval": Interval(start=T0 + timedelta(hours=7), end=T0 + DAY + timedelta(hours=3))},
    {"interval": Interval(start=T0 - DAY, end=T0 + 6 * DAY)},
    {"subject_refs": ("subj-c", "subj-x")},
    {"fields": ("resource",)},
]


def agg(adapter, **kw):
    r = AggregateRequest(**req(**{k: v for k, v in kw.items() if k != "bucket"}).model_dump(),
                         group_by=("subject_ref",), bucket=kw.get("bucket", "day"))
    return asyncio.run(adapter.aggregate(r)).model_dump(mode="json")


@pytest.mark.parametrize("bkw", [{}, {"max_rows": 12}])
def test_aggregate_index_equals_the_scan(tmp_path, scans, bkw):
    scan = make_adapter(tmp_path / "a", bounds(**bkw))
    indexed = make_adapter(tmp_path / "b", bounds(**bkw), aggregate_index_rows=1000)
    for kw in AGG:
        assert agg(indexed, **kw) == agg(scan, **kw), kw
    # one scan per subject and field set instead of one per call
    scans.clear()
    for kw in AGG:
        agg(indexed, **kw)
        agg(scan, **kw)
    assert scans["scans"] == len(AGG)  # the scan adapter only: the index is already built


def test_aggregate_index_over_its_row_cap_falls_back_to_the_scan(tmp_path, scans):
    scan = make_adapter(tmp_path / "a")
    small = make_adapter(tmp_path / "b", aggregate_index_rows=2)
    assert agg(small) == agg(scan)
    scans.clear()
    agg(small)
    agg(small)
    assert scans["scans"] == 2


def test_aggregate_index_reports_removed_copy_and_cancel_like_the_scan(tmp_path):
    scan = make_adapter(tmp_path / "a")
    indexed = make_adapter(tmp_path / "b", aggregate_index_rows=1000)
    assert agg(indexed) == agg(scan)  # index built
    for a in (scan, indexed):
        asyncio.run(a.cancel("run-1"))
    assert agg(indexed) == agg(scan)
    assert {c["state"] for c in agg(indexed)["coverage"]} == {CoverageState.failed.value}


def test_tunables_are_validated(tmp_path):
    for kw in ({"read_ahead_pages": 0}, {"aggregate_index_rows": 0}):
        with pytest.raises(ValueError):
            make_adapter(tmp_path, **kw)
    for name in ("pipeline_page_rows", "file_export_read_ahead_pages", "file_export_aggregate_index_rows"):
        assert getattr(Settings(), name) is None  # no production default
        with pytest.raises(ValidationError):
            Settings(**{name: 0})


# --- vectorized invalid-row tally versus the row loop ------------------------------------------------------------

def legacy_invalid(df: pl.DataFrame, subjects, tally) -> None:
    bad = df.filter(pl.col("_invalid").is_not_null())
    for subject, why in bad.select("subject_ref", "_invalid").iter_rows():
        tally.invalid[why] += 1
        tally.mark(subject if subject in subjects else None, CoverageState.unknown, f"invalid_{why}")


def test_vectorized_invalid_tally_equals_the_row_loop(tmp_path):
    adapter = make_adapter(tmp_path)
    events = [e for p in collect(legacy_stream_pages(adapter, req(subject_refs=("subj-a", "subj-b", "subj-c"))))
              for e in p["events"]]
    assert events
    subjects = ("subj-a", "subj-b", "subj-x")
    window = Window("src-1", T0 + timedelta(hours=1), T0 + DAY)
    evs = [NormalizedEvent.model_validate(e) for e in events]
    evs.append(evs[0].model_copy(update={"source_id": "src-9"}))
    evs.insert(1, evs[2].model_copy(update={"subject_ref": "subj-z"}))
    reason = pipeline_runner._invalid_reason("src-1", subjects, window)
    df = to_frame(evs).with_columns(reason.alias("_invalid"))

    class Buf:
        def add(self, frame):
            pass

    binding = pipeline_runner.SourceBinding(adapter=adapter, subject_refs=subjects, fields=())
    page = Page(events=tuple(evs), counts=PageCounts(returned=len(evs)), coverage=(), truncated=False,
                resumable=True)
    for batch in (2, 100):
        new = pipeline_runner._Tally(subjects)
        old = pipeline_runner._Tally(subjects)
        for i in range(0, len(evs), batch):
            legacy_invalid(df.slice(i, batch), subjects, old)
        pipeline_runner._take_events(binding, page, window, Buf(), new, batch, reason, pipeline_runner._Processes())
        assert old.invalid and (new.invalid, new.state) == (old.invalid, old.state)


# --- whole runs: untuned versus tuned, compared with the 09C reconciliation -------------------------------------

DEFINITION = {
    "format": {"kind": "csv", "encoding": "utf-8", "delimiter": ",", "quotechar": '"'},
    "mapping": MAPPING.model_dump(mode="json"),
    "bounds": bounds(page=4).model_dump(mode="json"),
}
SOURCES = ["src-1", "src-2"]
BASE = {"pipeline_memory_bytes": 50_000_000, "pipeline_batch_rows": 4}
TUNED = {"pipeline_memory_bytes": 50_000_000, "pipeline_batch_rows": 2, "pipeline_page_rows": 3,
         "file_export_read_ahead_pages": 3, "file_export_aggregate_index_rows": 1000}


@pytest.fixture
def env(tmp_path):
    imp, cfg = tmp_path / "imports", tmp_path / "config"
    imp.mkdir()
    (cfg / "sources").mkdir(parents=True)
    (cfg / "sources" / "def-1.json").write_text(json.dumps(DEFINITION))
    (imp / "src-1.csv").write_text(export_rows(malformed=False))
    (imp / "src-2.csv").write_text(export_rows())  # rejected rows: every window is a gap, in both runs

    def settings(**kw):
        return Settings(state_dir=tmp_path / "state", scratch_dir=tmp_path / "scratch", config_dir=cfg,
                        import_dir=imp, worker_in_process=False, enabled_modules=frozenset({"file_export"}),
                        scratch_quota_bytes=1_000_000, scratch_total_bytes=10_000_000, **kw)

    app = create_app(settings(**BASE))
    with app.state.db.transaction() as conn:
        create_user(conn, "admin-1", "testpass0001", {"admin"})
        h = {}
        for name, roles in (("user-a", {"analyst"}), ("approver-1", {"approver"})):
            uid = create_user(conn, name, "testpass0001", roles)
            h[name] = {"Authorization": f"Bearer {create_session(conn, uid, timedelta(hours=1))}"}
        for src in SOURCES:
            save_source(conn, SourceConfig(id=src, kind="file_export", name=f"source-{src}", read_only=True,
                                           options={"path": str(imp / f"{src}.csv"), "definition": "def-1",
                                                    "subject_identity": "direct"}))
    c = TestClient(app)
    case = c.post("/api/v1/cases", json={"title": "case-1"}, headers=h["user-a"]).json()["case_id"]
    body = {"subject_ids": ["subj-a", "subj-b"], "source_ids": SOURCES,
            "interval": {"start": T0.isoformat(), "end": (T0 + 3 * DAY).isoformat()}, "purpose": "purpose-a",
            "valid_until": (datetime.now(UTC) + DAY).isoformat()}
    scope = c.post(f"/api/v1/cases/{case}/scopes", json=body, headers=h["user-a"]).json()["scope_id"]
    assert c.post(f"/api/v1/cases/{case}/scopes/{scope}/approve", headers=h["approver-1"]).status_code == 200
    keys = Counter()

    def run(mode: str, tuning: dict) -> str:
        keys["n"] += 1
        sel = c.post(f"/api/v1/cases/{case}/selections", json={"method": "pasted", "text": "subj-a subj-b"},
                     headers=h["user-a"]).json()
        launch = {"scope_id": scope, "source_ids": SOURCES, "interval": body["interval"], "reason": "reason-a",
                  "analysis_mode": mode, "budgets": {}}
        r = c.post(f"/api/v1/selections/{sel['selection_id']}/launch", json=launch,
                   headers={**h["user-a"], "Idempotency-Key": f"k-{keys['n']}"})
        assert r.status_code == 201, r.json()
        s = settings(**tuning)
        runners = build_runners(s, app.state.db, make_binder(s, app.state.db, factory=default_factory))
        w = Worker(s, app.state.db, runners)
        assert w.startup() and w.run_once() == r.json()["job_id"]
        w.release()
        return r.json()["job_id"]

    return app, run


def committed(app, job: str) -> tuple[list, list]:
    with app.state.db.transaction() as conn:
        conn.row_factory = None
        cols = [r[1] for r in conn.execute("PRAGMA table_info(checkpoints)")]
        keep = [c for c in cols if c not in ("job_id", "committed_at", "expires_at")]
        cps = conn.execute(f"SELECT {', '.join(keep)} FROM checkpoints WHERE job_id = ? ORDER BY 1, 2",
                           (job,)).fetchall()
        subs = conn.execute("SELECT source_id, window_start, subject_ref, state, events, reason FROM "
                            "checkpoint_subjects WHERE job_id = ? ORDER BY 1, 2, 3", (job,)).fetchall()
    return [tuple(r) for r in cps], [tuple(r) for r in subs]


@pytest.mark.parametrize("mode", ["survey", "exhaustive"])
def test_tuned_run_reconciles_with_untuned_run(env, scans, mode):
    app, run = env
    a = run(mode, BASE)
    untuned_scans, _ = scans["scans"], scans.clear()
    b = run(mode, TUNED)
    print(f"19B {mode}: staged-copy scans untuned={untuned_scans} tuned={scans['scans']}")
    assert scans["scans"] < untuned_scans  # the tuned settings reached the adapter
    with app.state.db.transaction() as conn:
        c = compare(conn, a, b)
    src1, src2 = c.sources
    assert (c.compared, src1.compared, src1.matched, src1.differences) == (12, 6, 6, 0)
    assert src1.events_a == src1.events_b > 0
    # src-2 rejects rows: survey examines by aggregate (6 matched), exhaustive leaves every day a gap; the
    # gaps are identical in both runs
    assert src2.matched == (6 if mode == "survey" else 0) and src2.events_a == src2.events_b
    assert all(d.kind == "omitted_in_both" and d.a == d.b for d in c.differences)
    assert c.omitted_periods_a == c.omitted_periods_b
    assert committed(app, a) == committed(app, b)  # checkpoint counts, markers and per-subject coverage


# --- backpressure ---------------------------------------------------------------------------------------------

def test_pages_are_pulled_one_at_a_time(tmp_path):
    """The runner advances the source's page stream only after the previous page was buffered: at most one page
    is in flight, so source speed never grows memory beyond one page plus the bounded window buffer."""
    adapter = make_adapter(tmp_path)
    produced, seen = Counter(), []

    class Paced:
        async def stream_pages(self, request):
            async for p in adapter.stream_pages(request):
                produced["pages"] += 1
                yield p

    class Ctx:
        def raise_if_cancelled(self):
            pass

        def spend(self, *_):
            pass

    class Buf:
        def add(self, frame):
            pass

    subjects = ("subj-a", "subj-b")
    window = Window("src-1", T0, T0 + 3 * DAY)
    binding = pipeline_runner.SourceBinding(adapter=Paced(), subject_refs=subjects, fields=("resource",))
    hooks = pipeline_runner.PageHooks(after_page=lambda p: seen.append(produced["pages"]))
    asyncio.run(pipeline_runner._stream(Ctx(), binding, req(page_size=1), window, Buf(),
                                        pipeline_runner._Tally(subjects), 1, hooks, pipeline_runner._Processes()))
    assert len(seen) > 3 and seen == list(range(1, len(seen) + 1))
