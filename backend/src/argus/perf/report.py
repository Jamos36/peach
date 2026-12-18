"""Run performance report (19A): configured limits against measured actuals, stage timings and checkpoint status.

Every value is measured or null. A limit nobody configured is `unset` (no implied policy, P-007); an actual the
run did not measure is `not_measured`. Stage percentiles are nearest-rank over the stored durations (exact while
each stage's count fits its reservoir, else labeled `reservoir`). Remaining scope of a stopped run is the plan
interval minus its committed checkpoints, per source, as merged half-open UTC ranges.
"""

import json
import sqlite3
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Literal

from argus.contracts import Contract, JobState, RunPlan, UtcDatetime
from argus.inference.scheduler import read_spend
from argus.jobs.budgets import effective_budgets
from argus.settings import Settings

from .recorder import (
    FRAME_BUFFER,
    PROCESS_MAXRSS,
    RSS_BASELINE,
    RSS_SAMPLED,
    SCRATCH_JOB,
    SCRATCH_TOTAL,
    percentile,
)

Unit = Literal["bytes", "rows", "queries", "requests", "tokens", "seconds"]
LimitSource = Literal["plan_budget", "settings", "container_cgroup"]
REMAINING_CAP = 200
CGROUP_FILES = (Path("/sys/fs/cgroup/memory.max"), Path("/sys/fs/cgroup/memory/memory.limit_in_bytes"))
_CGROUP_UNLIMITED = 1 << 60  # cgroup v1 reports "no limit" as a huge page-aligned number


class Metric(Contract):
    name: str
    scope: str  # "job", "source:<id>", "process" or "scratch_dir"
    unit: Unit
    limit: int | float | None
    limit_state: Literal["set", "unset"]
    limit_source: LimitSource | None
    actual: int | float | None
    actual_kind: Literal["total", "peak"]
    actual_state: Literal["measured", "not_measured"]
    within_limit: bool | None  # None when either side is unknown
    note: str | None = None


class StageRow(Contract):
    stage: str
    source_id: str | None
    count: int
    errors: int
    samples_stored: int
    sampling: Literal["exact", "reservoir"]
    p50_ms: float | None
    p95_ms: float | None
    max_ms: float
    total_seconds: float
    rows: int | None
    bytes: int | None
    rows_per_second: float | None  # rows / total stage time; None when the stage does not count rows
    per_hour: float | None  # observations per hour of stage time (windows/h for window stages)


class Attempt(Contract):
    attempt: int
    started_at: UtcDatetime
    ended_at: UtcDatetime | None  # None: still running, or the process stopped before the final flush
    elapsed_seconds: float
    rss_samples: int
    peaks: dict[str, int]


class RemainingRange(Contract):
    source_id: str
    start: UtcDatetime
    end: UtcDatetime


class CheckpointStatus(Contract):
    state: JobState
    stopped: bool  # paused, partial, failed or cancelled
    error_code: str | None
    reason: str | None  # the worker's progress note (fixed text, counts, interval bounds)
    windows_committed: int
    windows_total: int | None  # None: not measured
    windows_remaining: int | None  # total - committed; None when the total is unknown
    checkpoints_expired: bool  # committed checkpoints were purged by retention: remaining scope unknown
    remaining: tuple[RemainingRange, ...] | None  # None when unknown (expired)
    remaining_ranges_total: int | None
    remaining_basis: str = "plan interval minus committed checkpoints, per source"


class RunThroughput(Contract):
    elapsed_seconds: float | None  # sum of measured attempts
    windows_measured: int  # windows processed under measurement (window observations that did not raise)
    windows_per_hour: float | None  # windows_measured / elapsed hours
    rows_retrieved: int | None  # job_usage rows (measured)
    rows_per_second: float | None


class PerformanceReport(Contract):
    job_id: str
    run_id: str
    kind: str
    measured: bool  # at least one attempt ran under measurement
    interval_start: UtcDatetime
    interval_end: UtcDatetime
    interval_days: float
    source_ids: tuple[str, ...]
    analysis_mode: str
    budgets_revision: int
    metrics: tuple[Metric, ...]
    stages: tuple[StageRow, ...]
    attempts: tuple[Attempt, ...]
    throughput: RunThroughput
    checkpoint: CheckpointStatus
    labels: str = "measured values only; null = not measured or unset"


# Limits ------------------------------------------------------------------------------------------------------

def cgroup_memory_limit(files: tuple[Path, ...] = CGROUP_FILES) -> int | None:
    """The container memory limit (cgroup v2, then v1) in bytes; None when unlimited or unreadable."""
    for f in files:
        try:
            raw = f.read_text(encoding="ascii").strip()
        except OSError:
            continue
        if raw == "max":
            return None
        try:
            value = int(raw)
        except ValueError:
            return None
        return None if value >= _CGROUP_UNLIMITED else value
    return None


def _metric(name: str, scope: str, unit: Unit, limit, limit_source: LimitSource | None, actual,
            kind: Literal["total", "peak"], note: str | None = None) -> Metric:
    return Metric(name=name, scope=scope, unit=unit, limit=limit, limit_state="unset" if limit is None else "set",
                  limit_source=None if limit is None else limit_source, actual=actual, actual_kind=kind,
                  actual_state="not_measured" if actual is None else "measured",
                  within_limit=None if limit is None or actual is None else actual <= limit, note=note)


# Report ------------------------------------------------------------------------------------------------------

def _attempts(conn: sqlite3.Connection, job_id: str) -> list[Attempt]:
    peaks: dict[int, dict[str, int]] = defaultdict(dict)
    for r in conn.execute("SELECT attempt, name, value FROM job_perf_peaks WHERE job_id = ?", (job_id,)):
        peaks[r["attempt"]][r["name"]] = r["value"]
    return [Attempt(attempt=r["attempt"], started_at=r["started_at"], ended_at=r["ended_at"],
                    elapsed_seconds=r["elapsed_seconds"], rss_samples=r["rss_samples"], peaks=peaks[r["attempt"]])
            for r in conn.execute("SELECT * FROM job_perf_attempts WHERE job_id = ? ORDER BY attempt", (job_id,))]


def _stages(conn: sqlite3.Connection, job_id: str) -> list[StageRow]:
    merged: dict[tuple[str, str], dict] = {}
    for r in conn.execute("SELECT * FROM job_perf_stages WHERE job_id = ? ORDER BY attempt", (job_id,)):
        m = merged.setdefault((r["stage"], r["source_id"]), {"count": 0, "errors": 0, "total_ns": 0, "max_ns": 0,
                                                              "rows": None, "bytes": None, "samples": [],
                                                              "sampled": False})
        samples = json.loads(r["samples_json"])
        m["count"] += r["count"]
        m["errors"] += r["errors"]
        m["total_ns"] += r["total_ns"]
        m["max_ns"] = max(m["max_ns"], r["max_ns"])
        for k in ("rows", "bytes"):
            if r[k] is not None:
                m[k] = (m[k] or 0) + r[k]
        m["samples"] += samples
        m["sampled"] |= r["count"] > len(samples)
    out = []
    for (stage, src), m in sorted(merged.items()):
        seconds = m["total_ns"] / 1e9
        p50, p95 = percentile(m["samples"], 50), percentile(m["samples"], 95)
        out.append(StageRow(
            stage=stage, source_id=src or None, count=m["count"], errors=m["errors"], samples_stored=len(m["samples"]),
            sampling="reservoir" if m["sampled"] else "exact", p50_ms=None if p50 is None else p50 / 1e6,
            p95_ms=None if p95 is None else p95 / 1e6, max_ms=m["max_ns"] / 1e6, total_seconds=seconds,
            rows=m["rows"], bytes=m["bytes"],
            rows_per_second=m["rows"] / seconds if m["rows"] is not None and seconds > 0 else None,
            per_hour=m["count"] / seconds * 3600 if seconds > 0 else None))
    return out


def _remaining(conn: sqlite3.Connection, job_id: str, plan: RunPlan) -> list[RemainingRange]:
    committed: dict[str, list[tuple[datetime, datetime]]] = defaultdict(list)
    for r in conn.execute("SELECT source_id, window_start, window_end FROM checkpoints WHERE job_id = ?", (job_id,)):
        committed[r["source_id"]].append((datetime.fromisoformat(r["window_start"]),
                                          datetime.fromisoformat(r["window_end"])))
    out = []
    for src in plan.source_ids:
        at = plan.interval.start
        for start, end in sorted(committed[src]):
            if start > at:
                out.append(RemainingRange(source_id=src, start=at, end=min(start, plan.interval.end)))
            at = max(at, end)
        if at < plan.interval.end:
            out.append(RemainingRange(source_id=src, start=at, end=plan.interval.end))
    return [r for r in out if r.start < r.end]


_STOPPED = (JobState.paused, JobState.partial, JobState.failed, JobState.cancelled)


def _checkpoint(conn: sqlite3.Connection, row: sqlite3.Row, plan: RunPlan) -> CheckpointStatus:
    state = JobState(row["state"])
    committed, total = row["windows_committed"], row["windows_total"]
    kept = conn.execute("SELECT count(*) FROM checkpoints WHERE job_id = ?", (row["id"],)).fetchone()[0]
    expired = committed > 0 and kept == 0
    remaining = None if expired else _remaining(conn, row["id"], plan)
    return CheckpointStatus(
        state=state, stopped=state in _STOPPED, error_code=row["error_code"], reason=row["reason"],
        windows_committed=committed, windows_total=total,
        windows_remaining=None if total is None else max(total - committed, 0), checkpoints_expired=expired,
        remaining=None if remaining is None else tuple(remaining[:REMAINING_CAP]),
        remaining_ranges_total=None if remaining is None else len(remaining))


def build_report(conn: sqlite3.Connection, row: sqlite3.Row, settings: Settings,
                 memory_limit: int | None = None) -> PerformanceReport:
    """The performance report of one job row (access is checked by the caller)."""
    plan = RunPlan.model_validate_json(row["plan_json"])
    job_id = row["id"]
    budgets = effective_budgets(conn, job_id, plan)
    revision = conn.execute("SELECT max(revision) FROM budget_revisions WHERE job_id = ?", (job_id,)).fetchone()[0]
    usage = dict(conn.execute("SELECT name, amount FROM job_usage WHERE job_id = ?", (job_id,)).fetchall())
    inference = read_spend(conn, job_id)[0]
    attempts = _attempts(conn, job_id)
    stages = _stages(conn, job_id)

    def peak(name: str) -> int | None:
        values = [a.peaks[name] for a in attempts if name in a.peaks]
        return max(values) if values else None

    elapsed = sum(a.elapsed_seconds for a in attempts) if attempts else None
    spill = [s for s in stages if s.stage == "spill"]
    metrics = [
        _metric("rows", "job", "rows", budgets.max_rows, "plan_budget", usage.get("rows"), "total"),
        _metric("source_requests", "job", "requests", None, None, usage.get("source_requests"), "total",
                "detailed scans started (window requests)"),
    ]
    for i, src in enumerate(plan.source_ids):
        metrics += [
            _metric("queries", f"source:{src}", "queries", budgets.max_queries_per_source, "plan_budget",
                    usage.get(f"source{i}_queries"), "total",
                    None if f"source{i}_queries" in usage else "not counted per source by this run kind"),
            _metric("transfer_bytes", f"source:{src}", "bytes", budgets.max_transfer_bytes_per_source,
                    "plan_budget", usage.get(f"source{i}_transfer_bytes"), "total",
                    "size of normalized results received (adapters do not report wire bytes)"
                    if f"source{i}_transfer_bytes" in usage else "not counted per source by this run kind"),
        ]
    metrics += [
        _metric("tokens", "job", "tokens", budgets.max_tokens, "plan_budget", inference.tokens, "total",
                f"{inference.unmeasured_requests} model responses without token counts"
                if inference.unmeasured_requests else None),
        _metric("model_requests", "job", "requests", budgets.max_model_requests, "plan_budget", inference.requests,
                "total"),
        _metric("elapsed_seconds", "job", "seconds", budgets.max_elapsed_seconds, "plan_budget", elapsed, "total",
                "sum of measured worker attempts"),
        _metric("scratch_bytes", "job", "bytes", settings.scratch_quota_bytes, "settings", peak(SCRATCH_JOB),
                "peak", "largest measured scratch use at a quota check"),
        _metric("scratch_bytes", "scratch_dir", "bytes", settings.scratch_total_bytes, "settings",
                peak(SCRATCH_TOTAL), "peak", "all jobs' scratch, largest measured at this job's quota checks"),
        _metric("frame_buffer_bytes", "job", "bytes", settings.pipeline_memory_bytes, "settings",
                peak(FRAME_BUFFER), "peak", "in-memory Polars frames of one window (estimated_size)"),
        _metric("spill_bytes", "job", "bytes", None, None,
                sum(s.bytes or 0 for s in spill) if spill else (0 if attempts else None), "total",
                "parquet parts written to scratch; bounded by the scratch quota"),
        _metric("rss_bytes", "process", "bytes", memory_limit, "container_cgroup", peak(RSS_SAMPLED), "peak",
                f"process RSS sampled while this job ran (baseline {peak(RSS_BASELINE)}); includes the API when "
                "the worker runs in-process"),
        _metric("maxrss_bytes", "process", "bytes", memory_limit, "container_cgroup", peak(PROCESS_MAXRSS), "peak",
                "getrusage ru_maxrss: peak of the whole process since it started, not of this job alone"),
    ]
    windows = sum(s.count - s.errors for s in stages if s.stage.startswith("window."))
    rows = usage.get("rows")
    throughput = RunThroughput(
        elapsed_seconds=elapsed, windows_measured=windows,
        windows_per_hour=windows / elapsed * 3600 if elapsed else None, rows_retrieved=rows,
        rows_per_second=rows / elapsed if rows is not None and elapsed else None)
    return PerformanceReport(
        job_id=job_id, run_id=row["run_id"], kind=row["kind"], measured=bool(attempts),
        interval_start=plan.interval.start, interval_end=plan.interval.end,
        interval_days=(plan.interval.end - plan.interval.start).total_seconds() / 86400,
        source_ids=plan.source_ids, analysis_mode=plan.analysis_mode.value, budgets_revision=revision or 0,
        metrics=tuple(metrics), stages=tuple(stages), attempts=tuple(attempts), throughput=throughput,
        checkpoint=_checkpoint(conn, row, plan))


# Comparison --------------------------------------------------------------------------------------------------

class MetricDelta(Contract):
    name: str
    scope: str
    unit: Unit
    a: int | float | None
    b: int | float | None
    delta: int | float | None  # b - a when both are measured
    ratio: float | None  # b / a when both are measured and a > 0


class StageDelta(Contract):
    stage: str
    source_id: str | None
    a_count: int | None
    b_count: int | None
    a_p50_ms: float | None
    b_p50_ms: float | None
    a_p95_ms: float | None
    b_p95_ms: float | None
    a_rows_per_second: float | None
    b_rows_per_second: float | None
    a_per_hour: float | None
    b_per_hour: float | None


class Comparability(Contract):
    same_budgets: bool
    same_sources: bool
    same_analysis_mode: bool
    interval_days_a: float
    interval_days_b: float


class PerformanceComparison(Contract):
    a: PerformanceReport
    b: PerformanceReport
    comparability: Comparability
    metrics: tuple[MetricDelta, ...]
    stages: tuple[StageDelta, ...]
    labels: str = "deltas only where both runs measured the value; b minus a"


def _budgets_of(r: PerformanceReport) -> dict:
    return {(m.name, m.scope.split(":")[0]): m.limit for m in r.metrics if m.limit_source == "plan_budget"}


def compare(a: PerformanceReport, b: PerformanceReport) -> PerformanceComparison:
    bm = {(m.name, m.scope): m for m in b.metrics}
    deltas = []
    for m in a.metrics:
        o = bm.get((m.name, m.scope))
        if o is None:
            continue
        both = m.actual is not None and o.actual is not None
        deltas.append(MetricDelta(name=m.name, scope=m.scope, unit=m.unit, a=m.actual, b=o.actual,
                                  delta=o.actual - m.actual if both else None,
                                  ratio=o.actual / m.actual if both and m.actual else None))
    sa = {(s.stage, s.source_id): s for s in a.stages}
    sb = {(s.stage, s.source_id): s for s in b.stages}
    stages = []
    for key in sorted(set(sa) | set(sb), key=lambda k: (k[0], k[1] or "")):
        x, y = sa.get(key), sb.get(key)
        stages.append(StageDelta(
            stage=key[0], source_id=key[1], a_count=x and x.count, b_count=y and y.count,
            a_p50_ms=x and x.p50_ms, b_p50_ms=y and y.p50_ms, a_p95_ms=x and x.p95_ms, b_p95_ms=y and y.p95_ms,
            a_rows_per_second=x and x.rows_per_second, b_rows_per_second=y and y.rows_per_second,
            a_per_hour=x and x.per_hour, b_per_hour=y and y.per_hour))
    return PerformanceComparison(
        a=a, b=b, metrics=tuple(deltas), stages=tuple(stages),
        comparability=Comparability(same_budgets=_budgets_of(a) == _budgets_of(b),
                                    same_sources=a.source_ids == b.source_ids,
                                    same_analysis_mode=a.analysis_mode == b.analysis_mode,
                                    interval_days_a=a.interval_days, interval_days_b=b.interval_days))
