"""Per-window row buffer: Polars in memory up to the configured bytes, then DuckDB over spilled parquet parts.

Memory accounting is `DataFrame.estimated_size()` of buffered frames (Arrow buffers, not Python overhead). A batch
is never added if it would take the buffer over the limit: the buffer is spilled first, so the in-memory frame
bytes stay within `memory_bytes`. A single batch larger than the limit pauses the job (`memory_limit`; lower the
batch rows). DuckDB runs with `memory_limit` set to the same bytes, one thread and its temp directory inside the
spill directory; if it cannot aggregate within that limit the job pauses (`memory_limit`). Every spill write is
followed by the worker's scratch quota check (ScratchQuotaExceeded pauses the job).

Process RSS is not used as a guard: `resource.getrusage` reports the peak, which never decreases, so it cannot
tell whether memory is back under the limit.
"""

from collections.abc import Callable
from pathlib import Path

import duckdb
import polars as pl

from argus.worker import JobPaused

from .schema import EVENT_SCHEMA

SUBJECT_COUNTS = {"subject_ref": pl.String(), "events": pl.UInt32(), "unique_resources": pl.UInt32(),
                  "mapping_versions": pl.List(pl.String())}
ACTION_COUNTS = {"subject_ref": pl.String(), "action": pl.String(), "events": pl.UInt32()}


class WindowBuffer:
    def __init__(self, spill_dir: Path, memory_bytes: int, check_scratch: Callable[[], object]):
        self.spill_dir, self.memory_bytes, self.check_scratch = spill_dir, memory_bytes, check_scratch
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

    def spill(self) -> None:
        if not self.frames:
            return
        self.spill_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self.spill_dir / f"part-{len(self.parts):06d}.parquet"
        pl.concat(self.frames).write_parquet(path)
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
        db = self.spill_dir / "spill.duckdb"
        con = duckdb.connect(str(db))
        try:
            con.execute(f"SET memory_limit = '{int(self.memory_bytes)}B'")
            con.execute("SET threads = 1")
            con.execute("SET temp_directory = ?", [str(self.spill_dir / "duckdb_tmp")])
            parts = [[str(p) for p in self.parts]]
            subjects = con.execute("SELECT subject_ref, count(*), count(DISTINCT resource), "
                                   "list_sort(list(DISTINCT mapping_version)) FROM read_parquet(?) GROUP BY 1", parts).fetchall()
            actions = con.execute("SELECT subject_ref, action, count(*) FROM read_parquet(?) GROUP BY 1, 2",
                                  parts).fetchall()
        except duckdb.OutOfMemoryException as e:
            raise JobPaused("memory_limit") from e
        finally:
            con.close()
            self.check_scratch()
        return (_sorted(pl.DataFrame(subjects, schema=list(SUBJECT_COUNTS), orient="row"), SUBJECT_COUNTS),
                _sorted(pl.DataFrame(actions, schema=list(ACTION_COUNTS), orient="row"), ACTION_COUNTS))


def _sorted(df: pl.DataFrame, schema: dict[str, pl.DataType]) -> pl.DataFrame:
    keys = [c for c in schema if c in ("subject_ref", "action")]
    return df.select([pl.col(c).cast(t) for c, t in schema.items()]).sort(keys, nulls_last=True)
