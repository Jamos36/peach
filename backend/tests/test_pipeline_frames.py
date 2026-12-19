"""04A frames: fixed schema round trip and the window buffer's spill and memory bounds. Structural fixtures only."""

import contextlib
from datetime import UTC, datetime, timedelta

import duckdb
import polars as pl
import pytest

from argus.contracts import NormalizedEvent
from argus.pipeline import EVENT_SCHEMA, WindowBuffer, to_frame
from argus.pipeline import buffer as buffer_mod
from argus.worker import JobPaused, ScratchQuotaExceeded

T0 = datetime(2026, 1, 1, tzinfo=UTC)
PROV = {"adapter": "file_export", "adapter_version": "0.1.0", "retrieved_at": T0.isoformat()}


def ev(i: int = 0, subj: str | None = "subj-a", res: str | None = "res-1", **kw) -> NormalizedEvent:
    data = {"source_id": "src-1", "timestamp": (T0 + timedelta(seconds=i)).isoformat(), "timestamp_precision": "second",
            "subject_ref": subj, "resource": res, "action": "act-1", "mapping_version": "map-1:3",
            "provenance": PROV, "raw_locator": f"row:{i + 1}"}
    return NormalizedEvent.model_validate(data | kw)


def test_round_trip_keeps_utc_offset_nulls_and_mapping_version():
    a = ev(0, timestamp="2026-01-02T01:30:00.000001+05:00", original_offset_minutes=300, tenant="ten-1",
           process={"name": "proc-1", "pid": 0, "command_line": "cmd-1", "command_line_truncated": True},
           provenance=PROV | {"snapshot_ref": "sha256:abc"})
    b = ev(1, subj=None, res=None, action=None)
    df = to_frame([a, b])
    assert df.schema == pl.Schema(EVENT_SCHEMA)
    assert "process_command_line" not in df.columns  # inert text stays out of frames and spill files
    r0, r1 = df.to_dicts()
    assert r0["ts_utc"] == datetime(2026, 1, 1, 20, 30, 0, 1, tzinfo=UTC)
    assert (r0["original_offset_minutes"], r0["precision"], r0["mapping_version"]) == (300, "second", "map-1:3")
    assert (r0["process_name"], r0["process_pid"], r0["process_command_line_truncated"]) == ("proc-1", 0, True)
    assert (r0["tenant"], r0["provenance_snapshot_ref"], r0["schema_version"]) == ("ten-1", "sha256:abc", 1)
    # nulls stay null, never coerced
    assert r1["subject_ref"] is r1["resource"] is r1["action"] is r1["original_offset_minutes"] is None
    assert r1["process_pid"] is r1["process_command_line_truncated"] is r1["tenant"] is None
    assert r1["source_id"] == "src-1" and r1["raw_locator"] == "row:2"


def test_empty_batch_has_the_fixed_schema():
    assert to_frame([]).schema == pl.Schema(EVENT_SCHEMA)


def _frames(n_frames: int, rows: int) -> list[pl.DataFrame]:
    base = to_frame([ev(0, "subj-a", "res-1"), ev(1, "subj-a", "res-2"), ev(2, "subj-b", None),
                     ev(3, "subj-b", "res-1", action=None), ev(4, "subj-a", "res-1", mapping_version="map-1:4")])
    one = pl.concat([base] * (rows // base.height))
    return [one] * n_frames


def _buffer(tmp_path, limit, checks=None):
    return WindowBuffer(tmp_path / "spill", limit, (lambda: checks.append(1)) if checks is not None else lambda: 0)


def test_spill_above_threshold_matches_in_memory_result(tmp_path):
    frames = _frames(6, 30000)  # ~2.8 MB each; DuckDB needs a few MB to aggregate within its limit
    size = frames[0].estimated_size()
    checks = []
    spilling = _buffer(tmp_path / "a", 4 * size + 1, checks)
    in_memory = _buffer(tmp_path / "b", 100 * size)
    for f in frames:
        spilling.add(f)
        in_memory.add(f)
        assert spilling.buffered <= spilling.memory_bytes  # in-memory frame bytes stay within the limit
    assert spilling.spilled and not in_memory.spilled and checks  # scratch quota checked after spill writes
    assert len(list((tmp_path / "a" / "spill").glob("part-*.parquet"))) == 1
    got, want = spilling.summarize(), in_memory.summarize()
    assert len(spilling.parts) == 2 and (tmp_path / "a" / "spill" / "spill.duckdb").exists()
    for g, w in zip(got, want, strict=True):
        assert g.equals(w)
    subjects = want[0].to_dicts()
    assert subjects == [
        {"subject_ref": "subj-a", "events": 108000, "unique_resources": 2, "mapping_versions": ["map-1:3", "map-1:4"]},
        {"subject_ref": "subj-b", "events": 72000, "unique_resources": 1, "mapping_versions": ["map-1:3"]},
    ]
    assert want[1].filter(pl.col("action").is_null()).to_dicts() == [
        {"subject_ref": "subj-b", "action": None, "events": 36000}]


def test_batch_larger_than_limit_pauses(tmp_path):
    f = _frames(1, 50)[0]
    buf = _buffer(tmp_path, f.estimated_size() - 1)
    with pytest.raises(JobPaused) as e:
        buf.add(f)
    assert e.value.code == "memory_limit"


def test_duckdb_over_memory_limit_pauses(tmp_path):
    frames = _frames(3, 5000)
    buf = _buffer(tmp_path, frames[0].estimated_size() + 1)  # far below what DuckDB needs to aggregate
    for f in frames:
        buf.add(f)
    with pytest.raises(JobPaused) as e:
        buf.summarize()
    assert e.value.code == "memory_limit"


def test_scratch_quota_during_spill_stops(tmp_path):
    def full():
        raise ScratchQuotaExceeded(2, 1, "job")

    frames = _frames(2, 50)
    buf = WindowBuffer(tmp_path / "spill", frames[0].estimated_size() + 1, full)
    buf.add(frames[0])
    with pytest.raises(ScratchQuotaExceeded):
        buf.add(frames[1])


class _RecordingDuckDB:
    """Wraps duckdb.connect: records statements; optionally fails the first query like a full temp directory."""

    def __init__(self, real, fail: bool = False):
        self.real, self.fail, self.sql = real, fail, []

    def __call__(self, *a, **kw):
        con, outer = self.real(*a, **kw), self

        class Con:
            def execute(self, sql, params=None):
                outer.sql.append(sql)
                if outer.fail and sql.startswith("SELECT"):
                    raise duckdb.OutOfMemoryException("failed to offload data block; This limit was set by the "
                                                      "'max_temp_directory_size' setting.")
                return con.execute(sql, params) if params is not None else con.execute(sql)

            def close(self):
                con.close()

        return Con()


def _spilled(tmp_path, quota, used):
    frames = _frames(2, 50)
    buf = WindowBuffer(tmp_path / "spill", frames[0].estimated_size() + 1, lambda: used, quota_bytes=quota)
    for f in frames:
        buf.add(f)
    return buf


def test_duckdb_temp_directory_is_capped_at_remaining_scratch_quota(tmp_path, monkeypatch):
    rec = _RecordingDuckDB(buffer_mod.duckdb.connect)
    monkeypatch.setattr(buffer_mod.duckdb, "connect", rec)
    with contextlib.suppress(JobPaused):  # the tiny memory limit may stop the aggregate; only the SET matters
        _spilled(tmp_path, quota=10_000_000, used=4_000_000).summarize()
    assert "SET max_temp_directory_size = '6000000B'" in rec.sql


def test_duckdb_temp_over_quota_is_a_scratch_quota_stop(tmp_path, monkeypatch):
    monkeypatch.setattr(buffer_mod.duckdb, "connect", _RecordingDuckDB(buffer_mod.duckdb.connect, fail=True))
    with pytest.raises(ScratchQuotaExceeded) as e:
        _spilled(tmp_path, quota=10_000_000, used=4_000_000).summarize()
    assert (e.value.limit, e.value.scope) == (10_000_000, "job")


def test_duckdb_temp_cap_is_the_smaller_of_job_and_total_headroom(tmp_path, monkeypatch):
    """Security review: the cap also honours what other jobs left of the total scratch quota."""
    rec = _RecordingDuckDB(buffer_mod.duckdb.connect)
    monkeypatch.setattr(buffer_mod.duckdb, "connect", rec)
    frames = _frames(2, 50)
    buf = WindowBuffer(tmp_path / "spill", frames[0].estimated_size() + 1, lambda: 4_000_000, quota_bytes=10_000_000,
                       headroom=lambda: (1_500_000, 20_000_000, "total"))
    for f in frames:
        buf.add(f)
    with contextlib.suppress(JobPaused):
        buf.summarize()
    assert "SET max_temp_directory_size = '1500000B'" in rec.sql
    monkeypatch.setattr(buffer_mod.duckdb, "connect", _RecordingDuckDB(buffer_mod.duckdb.connect, fail=True))
    over = WindowBuffer(tmp_path / "spill2", frames[0].estimated_size() + 1, lambda: 0, quota_bytes=10_000_000,
                        headroom=lambda: (1_500_000, 20_000_000, "total"))
    for f in frames:
        over.add(f)
    with pytest.raises(ScratchQuotaExceeded) as e:
        over.summarize()
    assert (e.value.limit, e.value.scope) == (20_000_000, "total")
