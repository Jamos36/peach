"""Per-job measurement recorder (19A): stage timings, measured peaks and process RSS samples of one worker attempt.

The worker opens one `Recorder` per attempt (`measured_job`) and makes it current for the runner's thread through
a context variable, so code anywhere under the runner (pipeline, buffer, analytics, discovery, the inference
scheduler) records with the module functions `measure`, `observe` and `peak`. Outside a measured job (API
threads, tests calling helpers directly) they do nothing. Measurement never changes behaviour: a recorder or
flush failure is logged by type name and the job continues.

What is stored (counts, durations and fixed names only, never payloads):
- per (stage, source id): observation count, errors (the measured block raised), total and max duration, rows
  and bytes when the stage counts them, and the stored durations. Every duration is stored while the count is
  at most `reservoir`; past that a uniform reservoir sample (Algorithm R, seeded per job, attempt and stage) of
  `reservoir` values is kept and the stage is labeled sampled. p50/p95 are computed from stored values only.
- peaks (PEAKS): process RSS sampled from /proc/self/statm at the start, every `RSS_SAMPLE_SECONDS` and at the
  end; `ru_maxrss` (getrusage) at the end, which is the peak of the whole process since it started (the API and
  an in-process worker share it); the largest measured scratch use (job and total) and in-memory frame buffer.
  A peak that could not be read is absent (unknown), never zero.

The attempt's state is flushed to the database every `FLUSH_SECONDS` from the sampler thread and at the end, so
a process that dies mid-run leaves its latest periodic measurement.
"""

import contextlib
import json
import logging
import math
import os
import random
import re
import resource
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from fractions import Fraction

from argus.db import Database, ts

log = logging.getLogger("argus.worker")  # payload-safe filter (argus.worker.logs) applies to this logger

RESERVOIR = 2048
RSS_SAMPLE_SECONDS = 0.5
FLUSH_SECONDS = 10.0

# Measured peak names (bytes).
RSS_SAMPLED = "rss_sampled_bytes"  # process RSS, max of samples taken while this attempt ran
RSS_BASELINE = "rss_baseline_bytes"  # process RSS when the attempt started
PROCESS_MAXRSS = "process_maxrss_bytes"  # getrusage ru_maxrss at the end: process lifetime peak
SCRATCH_JOB = "scratch_job_bytes"  # largest measured scratch use of the job (JobContext.check_scratch)
SCRATCH_TOTAL = "scratch_total_bytes"  # largest measured scratch use of all jobs
FRAME_BUFFER = "frame_buffer_bytes"  # largest in-memory frame buffer of a window (Polars estimated size)
PEAKS = frozenset({RSS_SAMPLED, RSS_BASELINE, PROCESS_MAXRSS, SCRATCH_JOB, SCRATCH_TOTAL, FRAME_BUFFER})

STAGE_NAME = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*){0,3}$")
SOURCE_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


def percentile(values: list[int] | list[float], p: float) -> float | None:
    """Nearest-rank percentile of the given values (an observed value, no interpolation); None when empty.

    rank = ceil(p / 100 * n), 1-based, over the sorted values; p=50 of [1, 2, 3, 4] is 2, p=95 of 1..10 is 10.
    """
    if not 0 < p <= 100:
        raise ValueError("p must be in (0, 100]")
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(Fraction(str(p)) * len(ordered) / 100))  # exact: no float rounding of p/100*n
    return ordered[min(rank, len(ordered)) - 1]


def read_rss_bytes() -> int | None:
    """Current resident set size of this process from /proc/self/statm; None where unavailable."""
    try:
        with open("/proc/self/statm", encoding="ascii") as f:
            resident_pages = int(f.read().split()[1])
        return resident_pages * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError):
        return None


def read_process_maxrss_bytes() -> int | None:
    """Peak RSS of the whole process since it started (getrusage ru_maxrss: KiB on Linux, bytes on macOS)."""
    try:
        value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    except (OSError, ValueError):
        return None
    if value <= 0:
        return None
    return value if sys.platform == "darwin" else value * 1024


@dataclass
class StageStats:
    reservoir: int
    seed: str
    count: int = 0
    errors: int = 0
    total_ns: int = 0
    max_ns: int = 0
    rows: int | None = None
    bytes: int | None = None
    samples: list[int] = field(default_factory=list)
    _rng: random.Random | None = None

    @property
    def sampled(self) -> bool:
        return self.count > len(self.samples)

    def add(self, ns: int, rows: int | None, nbytes: int | None, error: bool) -> None:
        ns = max(0, int(ns))
        self.count += 1
        self.errors += error
        self.total_ns += ns
        self.max_ns = max(self.max_ns, ns)
        if rows is not None:
            self.rows = (self.rows or 0) + max(0, int(rows))
        if nbytes is not None:
            self.bytes = (self.bytes or 0) + max(0, int(nbytes))
        if len(self.samples) < self.reservoir:
            self.samples.append(ns)
            return
        if self._rng is None:
            self._rng = random.Random(self.seed)
        j = self._rng.randrange(self.count)  # Algorithm R: keep with probability reservoir / count
        if j < self.reservoir:
            self.samples[j] = ns


@dataclass
class Measurement:
    """Handle yielded by `measure`: set `rows` / `bytes` inside the block when they are known only at the end."""

    rows: int | None = None
    bytes: int | None = None


class Recorder:
    def __init__(self, job_id: str, attempt: int, *, now: Callable[[], datetime],
                 reservoir: int = RESERVOIR, rss: Callable[[], int | None] = read_rss_bytes,
                 maxrss: Callable[[], int | None] = read_process_maxrss_bytes,
                 clock_ns: Callable[[], int] = time.perf_counter_ns):
        if reservoir <= 0:
            raise ValueError("reservoir must be positive")
        self.job_id, self.attempt, self.reservoir = job_id, attempt, reservoir
        self._now, self._rss, self._maxrss, self._clock = now, rss, maxrss, clock_ns
        self._lock = threading.Lock()
        self._flush_lock = threading.Lock()  # the sampler's periodic flush never interleaves with the final one
        self.stages: dict[tuple[str, str], StageStats] = {}
        self.peaks: dict[str, int] = {}
        self.rss_samples = 0
        self.started_at = now()
        self.ended_at: datetime | None = None
        self._start_ns = clock_ns()
        self._end_ns: int | None = None
        baseline = self.sample_rss()
        if baseline is not None:
            self.peaks[RSS_BASELINE] = baseline

    # Recording -----------------------------------------------------------------------------------------------

    def observe(self, stage: str, ns: int, source_id: str | None = None, *, rows: int | None = None,
                nbytes: int | None = None, error: bool = False) -> None:
        if not STAGE_NAME.match(stage):
            raise ValueError("stage names are fixed dotted identifiers")
        if source_id is not None and not SOURCE_ID.match(source_id):
            source_id = "invalid"  # never store an unexpected value
        key = (stage, source_id or "")
        with self._lock:
            stats = self.stages.get(key)
            if stats is None:
                stats = self.stages[key] = StageStats(self.reservoir, f"{self.job_id}|{self.attempt}|{key}")
            stats.add(ns, rows, nbytes, error)

    @contextlib.contextmanager
    def measure(self, stage: str, source_id: str | None = None, *, rows: int | None = None,
                nbytes: int | None = None) -> Iterator[Measurement]:
        m = Measurement(rows, nbytes)
        start = self._clock()
        error = False
        try:
            yield m
        except BaseException:
            error = True
            raise
        finally:
            self.observe(stage, self._clock() - start, source_id, rows=m.rows, nbytes=m.bytes, error=error)

    def peak(self, name: str, value: int | None) -> None:
        if name not in PEAKS:
            raise ValueError("unknown peak name")
        if value is None or value < 0:
            return
        with self._lock:
            if value > self.peaks.get(name, -1):
                self.peaks[name] = int(value)

    def sample_rss(self) -> int | None:
        value = self._rss()
        if value is not None:
            with self._lock:
                self.rss_samples += 1
            self.peak(RSS_SAMPLED, value)
        return value

    def finish(self) -> None:
        self.sample_rss()
        self.peak(PROCESS_MAXRSS, self._maxrss())
        self._end_ns = self._clock()
        self.ended_at = self._now()

    @property
    def elapsed_seconds(self) -> float:
        end = self._end_ns if self._end_ns is not None else self._clock()
        return max(0, end - self._start_ns) / 1e9

    # Persistence ---------------------------------------------------------------------------------------------

    def flush(self, db: Database) -> None:
        """Write this attempt's full measured state (replacing what an earlier flush wrote)."""
        with self._lock:
            peaks = dict(self.peaks)
            stages = [(k, s.count, s.errors, s.total_ns, s.max_ns, s.rows, s.bytes, s.reservoir, list(s.samples))
                      for k, s in self.stages.items()]
            samples = self.rss_samples
        ended = None if self.ended_at is None else ts(self.ended_at)
        with self._flush_lock, db.transaction() as conn:
            conn.execute("INSERT INTO job_perf_attempts (job_id, attempt, started_at, ended_at, elapsed_seconds, "
                         "rss_samples) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (job_id, attempt) DO UPDATE SET "
                         "ended_at = excluded.ended_at, elapsed_seconds = excluded.elapsed_seconds, "
                         "rss_samples = excluded.rss_samples",
                         (self.job_id, self.attempt, ts(self.started_at), ended, self.elapsed_seconds, samples))
            conn.execute("DELETE FROM job_perf_peaks WHERE job_id = ? AND attempt = ?", (self.job_id, self.attempt))
            conn.executemany("INSERT INTO job_perf_peaks (job_id, attempt, name, value) VALUES (?, ?, ?, ?)",
                             [(self.job_id, self.attempt, n, v) for n, v in sorted(peaks.items())])
            conn.execute("DELETE FROM job_perf_stages WHERE job_id = ? AND attempt = ?", (self.job_id, self.attempt))
            conn.executemany(
                "INSERT INTO job_perf_stages (job_id, attempt, stage, source_id, count, errors, total_ns, max_ns, "
                "rows, bytes, reservoir, samples_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(self.job_id, self.attempt, stage, src, *rest[:7], json.dumps(rest[7]))
                 for (stage, src), *rest in stages])


# Current recorder (per thread / task context) ---------------------------------------------------------------

_CURRENT: ContextVar[Recorder | None] = ContextVar("argus_perf_recorder", default=None)


def current() -> Recorder | None:
    return _CURRENT.get()


@contextlib.contextmanager
def measure(stage: str, source_id: str | None = None, *, rows: int | None = None,
            nbytes: int | None = None) -> Iterator[Measurement]:
    """Time the block as one observation of `stage` in the current measured job; a no-op handle otherwise."""
    rec = _CURRENT.get()
    if rec is None:
        yield Measurement(rows, nbytes)
        return
    with rec.measure(stage, source_id, rows=rows, nbytes=nbytes) as m:
        yield m


def observe(stage: str, ns: int, source_id: str | None = None, *, rows: int | None = None,
            nbytes: int | None = None, error: bool = False) -> None:
    rec = _CURRENT.get()
    if rec is not None:
        rec.observe(stage, ns, source_id, rows=rows, nbytes=nbytes, error=error)


def peak(name: str, value: int | None) -> None:
    rec = _CURRENT.get()
    if rec is not None:
        rec.peak(name, value)


@contextlib.contextmanager
def measured_job(db: Database, job_id: str, attempt: int, now: Callable[[], datetime], *,
                 sample_seconds: float = RSS_SAMPLE_SECONDS, flush_seconds: float = FLUSH_SECONDS
                 ) -> Iterator[Recorder | None]:
    """Measure one worker attempt: current recorder, RSS sampler thread, periodic and final flush.

    Exceptions from the block propagate unchanged. Measurement failures never do: they are logged by type name
    and the block runs unmeasured (or keeps what was measured)."""
    try:
        rec = Recorder(job_id, attempt, now=now)
        token = _CURRENT.set(rec)
    except Exception as e:  # noqa: BLE001 - measurement never changes the job's outcome
        log.warning("perf.unavailable", extra={"job_id": job_id, "error_type": type(e).__name__})
        yield None
        return
    stop = threading.Event()

    def sampler() -> None:
        last_flush = time.monotonic()
        while not stop.wait(sample_seconds):
            rec.sample_rss()
            if time.monotonic() - last_flush >= flush_seconds and not stop.is_set():
                last_flush = time.monotonic()
                _safe_flush(rec, db)

    thread = threading.Thread(target=sampler, name="argus-perf-sampler", daemon=True)
    thread.start()
    try:
        yield rec
    finally:
        _CURRENT.reset(token)
        stop.set()
        thread.join(timeout=max(1.0, sample_seconds * 4))
        try:
            rec.finish()
        except Exception as e:  # noqa: BLE001
            log.warning("perf.finish_failed", extra={"job_id": job_id, "error_type": type(e).__name__})
        _safe_flush(rec, db)


def _safe_flush(rec: Recorder, db: Database) -> None:
    try:
        rec.flush(db)
    except Exception as e:  # noqa: BLE001 - e.g. database locked; the next flush writes the full state again
        log.warning("perf.flush_failed", extra={"job_id": rec.job_id, "error_type": type(e).__name__})
