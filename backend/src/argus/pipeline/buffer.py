"""Per-window row buffer: Polars in memory up to the configured bytes, then DuckDB over spilled parquet parts.

Memory accounting is `DataFrame.estimated_size()` of buffered frames (Arrow buffers, not Python overhead). A batch
is never added if it would take the buffer over the limit: the buffer is spilled first, so the in-memory frame
bytes stay within `memory_bytes`. A single batch larger than the limit pauses the job (`memory_limit`; lower the
batch rows). DuckDB runs with `memory_limit` set to the same bytes, one thread and its temp directory inside the
spill directory, capped (`max_temp_directory_size`) at the scratch the job may still use: with `headroom`
(JobContext.scratch_headroom) the smaller of its remaining per-job quota and what is left of the total scratch quota
across all jobs, else the job's remaining scratch quota when one is given; if it
cannot aggregate within the memory limit the job pauses (`memory_limit`), past the temp cap it stops with
ScratchQuotaExceeded. Every spill write is
followed by the worker's scratch quota check (ScratchQuotaExceeded pauses the job).

Process RSS is not used as a guard: `resource.getrusage` reports the peak, which never decreases, so it cannot
tell whether memory is back under the limit.
"""

from collections.abc import Callable
from pathlib import Path

import duckdb
import polars as pl

from argus import perf
from argus.worker import JobPaused, ScratchQuotaExceeded

from .schema import EVENT_SCHEMA

SUBJECT_COUNTS = {"subject_ref": pl.String(), "events": pl.UInt32(), "unique_resources": pl.UInt32(),
                  "mapping_versions": pl.List(pl.String())}
ACTION_COUNTS = {"subject_ref": pl.String(), "action": pl.String(), "events": pl.UInt32()}


class WindowBuffer:
    def __init__(self, spill_dir: Path, memory_bytes: int, check_scratch: Callable[[], object],
                 quota_bytes: int | None = None, headroom: Callable[[], tuple[int, int, str]] | None = None):
        """`check_scratch` returns the job's measured scratch bytes; `quota_bytes` is the per-job scratch quota;
        `headroom` returns (bytes left, binding quota, scope) across the job and total quotas and takes precedence."""
        self.spill_dir, self.memory_bytes, self.check_scratch = spill_dir, memory_bytes, check_scratch
        self.quota_bytes, self.headroom = quota_bytes, headroom
        self.frames: list[pl.DataFrame] = []
        self.buffered = 0
        self.parts: list[Path] = []

    @property
    def spilled(self) -> bool:
        return bool(self.parts)

    def add(self, frame: pl.DataFrame) -> None:
        size = frame.estimated_size()
        if size > self.memory_bytes:
            raise JobPaused("memory_limit")
        if self.buffered + size > self.memory_bytes:
            self.spill()
        self.frames.append(frame)
        self.buffered += size
        perf.peak(perf.FRAME_BUFFER, self.buffered)  # 19A: measured in-memory peak of a window

    def spill(self) -> None:
        if not self.frames:
            return
        self.spill_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self.spill_dir / f"part-{len(self.parts):06d}.parquet"
        with perf.measure("spill", rows=sum(f.height for f in self.frames)) as m:  # 19A: spill time and bytes
            pl.concat(self.frames).write_parquet(path)
            m.bytes = path.stat().st_size
        self.parts.append(path)
        self.frames, self.buffered = [], 0
        self.check_scratch()

    def summarize(self) -> tuple[pl.DataFrame, pl.DataFrame]:
        """(per-subject events and distinct non-null resources, per-subject-action events) over all rows."""
        if self.spilled:
            return self._duckdb()
        df = pl.concat(self.frames) if self.frames else pl.DataFrame(schema=EVENT_SCHEMA)
        subjects = df.group_by("subject_ref").agg(
            pl.len().alias("events"), pl.col("resource").drop_nulls().n_unique().alias("unique_resources"),
            pl.col("mapping_version").drop_nulls().unique().sort().alias("mapping_versions"))
        actions = df.group_by("subject_ref", "action").agg(pl.len().alias("events"))
        return _sorted(subjects, SUBJECT_COUNTS), _sorted(actions, ACTION_COUNTS)

    def _duckdb(self) -> tuple[pl.DataFrame, pl.DataFrame]:
        self.spill()
        # DuckDB's temp files must fit in what is left of the scratch quotas, not only be measured afterwards.
        if self.headroom is not None:
            remaining, limit, scope = self.headroom()
        else:
            remaining = None if self.quota_bytes is None else max(0, self.quota_bytes - int(self.check_scratch() or 0))
            limit, scope = self.quota_bytes, "job"
        with perf.measure("spill.aggregate"):  # 19A: DuckDB aggregation over the spilled parts
            return self._duckdb_aggregate(remaining, limit, scope)

    def _duckdb_aggregate(self, remaining: int | None, limit: int | None = None,
                          scope: str = "job") -> tuple[pl.DataFrame, pl.DataFrame]:
        db = self.spill_dir / "spill.duckdb"
        con = duckdb.connect(str(db))
        try:
            con.execute(f"SET memory_limit = '{int(self.memory_bytes)}B'")
            if remaining is not None:
                con.execute(f"SET max_temp_directory_size = '{remaining}B'")
            con.execute("SET threads = 1")
            con.execute("SET temp_directory = ?", [str(self.spill_dir / "duckdb_tmp")])
            parts = [[str(p) for p in self.parts]]
            subjects = con.execute("SELECT subject_ref, count(*), count(DISTINCT resource), "
                                   "list_sort(list(DISTINCT mapping_version)) FROM read_parquet(?) GROUP BY 1", parts).fetchall()
            actions = con.execute("SELECT subject_ref, action, count(*) FROM read_parquet(?) GROUP BY 1, 2",
                                  parts).fetchall()
        except duckdb.OutOfMemoryException as e:
            if "max_temp_directory_size" in str(e) and limit is not None:
                raise ScratchQuotaExceeded(limit, limit, scope) from e
            raise JobPaused("memory_limit") from e
        finally:
            con.close()
            self.check_scratch()
        return (_sorted(pl.DataFrame(subjects, schema=list(SUBJECT_COUNTS), orient="row"), SUBJECT_COUNTS),
                _sorted(pl.DataFrame(actions, schema=list(ACTION_COUNTS), orient="row"), ACTION_COUNTS))


def _sorted(df: pl.DataFrame, schema: dict[str, pl.DataType]) -> pl.DataFrame:
    keys = [c for c in schema if c in ("subject_ref", "action")]
    return df.select([pl.col(c).cast(t) for c, t in schema.items()]).sort(keys, nulls_last=True)
