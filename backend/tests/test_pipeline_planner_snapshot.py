"""04B snapshot markers of the file export and SQL adapters, and a planned resume over a real file export whose
designated file changes between attempts. Structural fixtures only."""

import asyncio
import json
from datetime import timedelta

from _worker_support import T0, job, requeue, settings
from test_adapters_sql import _adapter as sql_adapter
from test_adapters_sql import _req as sql_req
from test_adapters_sql import _row as sql_row
from test_pipeline_planner import KIND, SUBJECTS, _plan, _setup

from argus.adapters.file_export import FieldMapping, FileExportAdapter, FileFormat, ImportBounds, stage_file
from argus.contracts import Interval, SourceRequest
from argus.pipeline import bind_file_export, read_features
from argus.pipeline.planner import run
from argus.worker import Runner

MAPPING = FieldMapping(id="map-1", version="1", approved=True, approved_by="reviewer-1", timestamp_field="ts",
                       subject_field="subj", fields={"resource": "res", "action": "act"},
                       timestamp_formats=("iso8601",), timestamps_carry_offset=True, precision="microsecond")
BOUNDS = ImportBounds(max_file_bytes=10_000, max_rows=100, max_record_bytes=200, max_field_chars=60, max_fields=10,
                      max_page_size=3)
CSV = FileFormat(kind="csv", encoding="utf-8", delimiter=",", quotechar='"')
FIELDS = ("resource", "action")


def _csv(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("ts,subj,res,act\n" + "".join(f"{t},{u},{r},act-1\n" for t, u, r in rows))


def _file_marker(tmp_path, s, rows, day=0, run_id="run-x"):
    original = tmp_path / "orig" / "export.csv"
    _csv(original, rows)
    staged = stage_file(original, settings=s, run_id=run_id, source_id="src-1", bounds=BOUNDS)
    try:
        req = SourceRequest(run_id=run_id, source_id="src-1", subject_refs=SUBJECTS, fields=FIELDS,
                            interval=Interval(start=T0 + timedelta(days=day), end=T0 + timedelta(days=day + 1)))
        return asyncio.run(FileExportAdapter(staged, CSV, MAPPING, BOUNDS, settings=s).snapshot(req))
    finally:
        staged.cleanup()


BASE = [("2026-01-01T10:00:00+00:00", "subj-a", "res-1"), ("2026-01-02T10:00:00+00:00", "subj-b", "res-1")]


def test_file_export_marker_tracks_only_the_scope(tmp_path):
    s = settings(tmp_path)
    m = _file_marker(tmp_path, s, BASE)
    assert m == _file_marker(tmp_path, s, BASE) and m.startswith("rows:1:rejected:0:sha256:")
    assert "res-1" not in m and "subj-a" not in m  # payload-free
    out_of_scope = [*BASE, ("2026-01-02T11:00:00+00:00", "subj-a", "res-2"), ("2026-01-01T11:00:00+00:00",
                                                                              "subj-z", "res-2")]
    assert _file_marker(tmp_path, s, out_of_scope) == m  # other day, other subject (appended after the rows)
    assert _file_marker(tmp_path, s, [("2026-01-01T10:00:00+00:00", "subj-a", "res-9"), BASE[1]]) != m
    assert _file_marker(tmp_path, s, [*BASE, ("bad", "subj-a", "res-1")]) != m  # file-wide rejections count


def test_sql_marker_changes_on_insert_and_delete_in_scope(tmp_path):
    rows = [sql_row(1, 10), sql_row(2, 20), sql_row(3, 30, "subj-b")]
    a, log = sql_adapter(tmp_path / "a", rows)
    m = asyncio.run(a.snapshot(sql_req()))
    assert m.startswith("sql:") and len(log) == 1 and "COUNT(*), MIN(" in log[0][0]
    assert asyncio.run(sql_adapter(tmp_path / "b", rows)[0].snapshot(sql_req())) == m
    assert asyncio.run(sql_adapter(tmp_path / "c", [*rows, sql_row(4, 40)])[0].snapshot(sql_req())) != m
    assert asyncio.run(sql_adapter(tmp_path / "d", rows[1:])[0].snapshot(sql_req())) != m
    out = [*rows, sql_row(5, 40, "subj-z"), sql_row(6, 60 * 24 * 3)]  # other subject, outside the interval
    assert asyncio.run(sql_adapter(tmp_path / "e", out)[0].snapshot(sql_req())) == m


class _Flaky:
    """Real file export adapter whose stream fails once for one window start (an interrupted window)."""

    def __init__(self, inner, fail_start):
        self.inner, self.fail_start = inner, fail_start

    def __getattr__(self, name):
        return getattr(self.inner, name)

    async def stream_pages(self, request):
        if request.interval.start == self.fail_start:
            self.fail_start = None
            raise ConnectionError("dropped")
        async for page in self.inner.stream_pages(request):
            yield page


def test_planned_resume_over_file_export_recomputes_changed_windows(tmp_path):
    s, db, job_id, w = _setup(tmp_path, _plan("deep", days=3))
    original = tmp_path / "orig" / "export.csv"
    _csv(original, [*BASE, ("2026-01-03T10:00:00+00:00", "subj-a", "res-1")])
    fail = [T0 + timedelta(days=2)]
    out = []

    def go(ctx):
        def binder(c, src):
            b = bind_file_export(s, c, src, original, CSV, MAPPING, BOUNDS, SUBJECTS, FIELDS)
            return type(b)(_Flaky(b.adapter, fail.pop() if fail else None), b.subject_refs, b.fields)
        outcome = run(ctx, s, binder, clock=lambda: 0.0, sleep=lambda x: None)
        out.append(read_features(ctx))
        return outcome

    w.runners = {KIND: Runner(run=go)}
    w.run_once()
    assert job(db, job_id)["state"] == "partial"
    _csv(original, [BASE[0], ("2026-01-02T10:00:00+00:00", "subj-b", "res-2"),
                    ("2026-01-03T10:00:00+00:00", "subj-a", "res-1")])  # day 2 row changed in the export
    requeue(db, job_id)
    w.run_once()
    row = job(db, job_id)
    assert row["state"] == "complete" and "source changed for src-1: 1 committed windows recomputed: 2026-01-02" \
        in row["reason"]
    with db.transaction() as conn:
        meta = {r[0][:10]: json.loads(r[1]) for r in conn.execute(
            "SELECT window_start, meta_json FROM checkpoints WHERE job_id = ?", (job_id,))}
    assert {d: (m["events"], m["recomputed_after_change"]) for d, m in meta.items()} == {
        "2026-01-01": (1, False), "2026-01-02": (1, True), "2026-01-03": (1, False)}
    assert sorted(set(out[1].subject_days["snapshot"])) == ["changed", "recorded"]
