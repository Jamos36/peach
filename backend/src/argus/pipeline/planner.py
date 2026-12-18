"""Aggregate-first planned runner (04B): plan source queries per UTC day, split dense days, throttle and budget
each source, resume from durable window boundaries and recompute windows whose source snapshot changed.

Per source, each attempt of a job:
1. Verify: every committed window with a recorded snapshot marker gets a fresh marker for the same scope. A
   different marker uncommits the window ("source changed"); it is planned and recomputed below and labeled
   `changed`. Windows without a marker stay committed and are labeled `unknown`.
2. Plan: the plan interval minus committed windows, cut at UTC day boundaries, gives gaps (a whole day unless
   a resume left part of it committed). Per gap: snapshot marker (if supported), then one aggregate call
   (bucket=day, by subject). With complete counts (every subject's bucket counted, every subject's aggregate
   coverage `examined`, not truncated):
     survey               -> one window examined by aggregate counts (no detailed scan);
     deep, custom         -> zero: examined by aggregate (events 0, measured, not assumed); else detailed;
     exhaustive           -> detailed whatever the count;
   a detailed gap whose count exceeds the binding's max_window_rows is split into ceil(count / max) equal
   sub-windows. Without complete counts (aggregate unsupported, failed or incomplete) the gap is one detailed
   window: a fallback scan with the reason recorded (plan_reason, checkpoint flag detailed_fallback).
3. Execute: aggregate windows are committed from their counts; detailed windows stream through the 04A scan.
   Every window records its snapshot marker (taken before its data was read) in the checkpoint cursor.

Budgets (plan.budgets, per source): every source call (snapshot, aggregate, page) is one query; transfer bytes
are the measured size of the normalized results received (adapters do not report wire bytes). Both are spent
durably (`source<i>_queries`, `source<i>_transfer_bytes`, i = index in plan.source_ids). A call is refused
once a budget is spent, and a detailed window whose measured aggregate count needs more pages than the
queries left is not started. Exhaustion stops that source only; the run ends `partial` and its note lists
the remaining windows. Nothing stops silently. Each window or gap left by a budget, and each failed detailed
window, is also recorded per window (`ctx.record_window_gap`, table window_gaps) for reconciliation (09C).

Retention (04D): before planning, one optional `retention_floor` call (budgeted like any source call; see
runner.SupportsRetentionFloor) bounds the source's history. Gap parts before the floor become `retention`
windows committed as `absent` (reason before_retention, events null, never zero) without further source calls;
the run ends `partial` and its note counts them.

Source status (04D): every source call outcome (aggregate, page stream, retention floor) updates the source's
last success or last failure code.

Throttle: binding.throttle spaces calls to the source and backs off on the source's own signals (HTTP 429/503,
capped Retry-After); aggregate and snapshot calls retry up to max_retries after a signal, a failed detailed
window is a gap that a resume retries.
"""

import asyncio
import itertools
import math
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol, TypeVar, runtime_checkable

import polars as pl

from argus import perf
from argus.contracts import (
    AggregateRequest,
    AggregateResult,
    AnalysisMode,
    CoverageState,
    Estimate,
    Interval,
    Page,
    SourceRequest,
)
from argus.settings import Settings
from argus.worker import (
    BudgetExhausted,
    JobContext,
    JobPaused,
    JobStop,
    Outcome,
    Runner,
    Window,
    register_runner,
)

from .features import ACTION_DAYS, SUBJECT_DAYS, commit_window, write_window
from .runner import (
    BEFORE_RETENTION,
    Binder,
    PageHooks,
    SourceBinding,
    bind,
    commit_before_retention,
    day_windows,
    error_code,
    retention_floor,
    row_budget,
    scan_window,
    unbound,
)
from .throttle import Throttle, is_backoff

KIND = "investigation.planned"
AGGREGATE, DETAILED, RETENTION = "aggregate", "detailed", "retention"
FALLBACK_REASONS = frozenset({"aggregate_unsupported", "aggregate_failed", "aggregate_incomplete"})
MARKER_PREFIX = "snapshot:"  # checkpoint cursor of a window whose snapshot marker was recorded
_LIST_CAP = 10
T = TypeVar("T")


@runtime_checkable
class SupportsSnapshot(Protocol):
    """Optional adapter method (04B).

    `snapshot(request)` returns an opaque, payload-free marker (hash and counts only, never record values) of
    the source's result set for exactly the request scope (source, subjects, tenant, fields, interval). Equal
    markers mean the adapter believes that result set unchanged; None means it cannot tell ("unknown
    snapshot"). It must not widen scope, should cost about one aggregate query, and raises on source errors
    (treated as unknown). Implemented: file_export, sql. Others: absent (unknown).
    """

    async def snapshot(self, request: SourceRequest) -> str | None: ...


class SourceBudgetExhausted(BudgetExhausted):
    def __init__(self, source_id: str, budget: str):
        super().__init__()
        self.source_id, self.budget = source_id, budget


@dataclass(frozen=True)
class PlannedWindow:
    window: Window
    method: str  # AGGREGATE, DETAILED or RETENTION (before the source's retention floor: absent, no call)
    reason: str  # aggregate_counts, aggregate_zero, nonzero_count, exhaustive (+ "_split"), a fallback or
    # before_retention
    expected_rows: int | None  # measured aggregate count of this window; None when unknown
    subject_counts: tuple[tuple[str, int], ...] | None = None  # aggregate windows only
    parts: int = 1  # sub-windows its gap was split into
    gap_rows: int | None = None  # measured aggregate count of the whole gap (shared by its parts)
    marker: str | None = None
    marker_taken: bool = False  # a marker (or None = unknown) was taken before the aggregate read


def uncovered(interval: Interval, committed: list[Window]) -> list[Interval]:
    """The interval minus committed windows, cut at UTC day boundaries, in time order."""
    out = []
    for day in day_windows(interval, ""):
        pieces = [(day.start, day.end)]
        for w in committed:
            nxt = []
            for a, b in pieces:
                if w.end <= a or b <= w.start:
                    nxt.append((a, b))
                    continue
                if a < w.start:
                    nxt.append((a, w.start))
                if w.end < b:
                    nxt.append((w.end, b))
            pieces = nxt
        out += [Interval(start=a, end=b) for a, b in pieces]
    return out


def split(gap: Interval, parts: int) -> list[tuple[datetime, datetime]]:
    """Equal half-open sub-intervals (microsecond edges, last ends at gap.end)."""
    span = gap.end - gap.start
    edges = sorted({gap.start + span * i // parts for i in range(parts)} | {gap.end})
    return list(itertools.pairwise(edges))


def plan_gap(source_id: str, gap: Interval, mode: AnalysisMode, counts: dict[str, int] | None,
             unknown_reason: str, max_window_rows: int | None, marker: str | None = None,
             marker_taken: bool = False) -> list[PlannedWindow]:
    """Windows for one gap from its measured per-subject counts (None: unknown -> detailed fallback)."""
    def whole(method: str, why: str, rows: int | None, sc=None) -> list[PlannedWindow]:
        return [PlannedWindow(Window(source_id, gap.start, gap.end), method, why, rows, sc, 1, rows, marker,
                              marker_taken)]

    if counts is None:
        return whole(DETAILED, unknown_reason, None)
    total = sum(counts.values())
    sc = tuple(sorted(counts.items()))
    if mode is AnalysisMode.survey:
        return whole(AGGREGATE, "aggregate_counts", total, sc)
    if total == 0 and mode is not AnalysisMode.exhaustive:
        return whole(AGGREGATE, "aggregate_zero", 0, sc)
    why = "exhaustive" if mode is AnalysisMode.exhaustive else "nonzero_count"
    parts = max(1, math.ceil(total / max_window_rows)) if max_window_rows else 1
    if parts == 1:
        return whole(DETAILED, why, total)
    return [PlannedWindow(Window(source_id, a, b), DETAILED, f"{why}_split", None, None, parts, total)
            for a, b in split(gap, parts)]


def complete_counts(result: AggregateResult, subjects: tuple[str, ...]) -> dict[str, int] | None:
    """Per-subject counts when the aggregate is complete for every subject, else None (unknown)."""
    if result.truncated:
        return None
    for s in subjects:
        states = {r.state for r in result.coverage if r.subject_ref in (s, None)}
        if states != {CoverageState.examined}:
            return None
    counts: dict[str, int] = {}
    seen = set()
    for b in result.buckets:
        key = dict(b.key)
        s = key.get("subject_ref")
        if s not in subjects:
            continue
        if b.count is None:
            return None
        counts[s] = counts.get(s, 0) + b.count
        seen.add(s)
    return counts if seen == set(subjects) else None


def estimate(source_id: str, planned: list[PlannedWindow], page_rows: int, snapshots: bool) -> Estimate:
    """Upper bound of the detailed work left, from measured aggregate counts; unknown stays None."""
    rows = queries = 0
    known = True
    gaps: dict[tuple, PlannedWindow] = {}
    for pw in planned:
        if pw.method == DETAILED:
            gaps.setdefault((pw.window.start.date(), pw.parts, pw.gap_rows), pw)
            queries += int(snapshots and not pw.marker_taken)
    for pw in gaps.values():
        if pw.gap_rows is None:
            known = False
            continue
        rows += pw.gap_rows
        # sum of ceil(r_i / p) over parts <= ceil(sum / p) + parts - 1; an empty scan still reads one page
        queries += max(1, math.ceil(pw.gap_rows / page_rows)) + pw.parts - 1
    return Estimate(source_id=source_id, rows=rows if known else None, queries=queries if known else None,
                    basis="upper bound from measured aggregate counts" if known
                    else "unknown: some windows have no aggregate count")


def _fmt(start: datetime, end: datetime) -> str:
    return f"{start.isoformat(timespec='seconds')}/{end.isoformat(timespec='seconds')}"


def _listed(items: list[str]) -> str:
    more = len(items) - _LIST_CAP
    return ", ".join(items[:_LIST_CAP]) + (f" (+{more} more)" if more > 0 else "")


def _overlaps(a: Window, b: Window) -> bool:
    return a.start < b.end and b.start < a.end


@dataclass
class _Source:
    ctx: JobContext
    index: int
    source_id: str
    binding: SourceBinding
    throttle: Throttle
    batch_rows: int
    memory_bytes: int
    planned: list[PlannedWindow] = field(default_factory=list)
    remaining: list[str] = field(default_factory=list)  # windows or gaps left by budget exhaustion
    changed: list[Window] = field(default_factory=list)
    stats: Counter[str] = field(default_factory=Counter)
    exhausted: str | None = None
    plan_estimate: Estimate | None = None
    failed: int = 0
    incomplete: int = 0
    _more_pages: bool = True
    quota_bytes: int | None = None  # per-job scratch quota (caps DuckDB temp files)
    page_rows: int | None = None  # rows requested per page (19B); None: batch_rows
    floor: datetime | None = None  # retention floor reported by the source (04D)

    def __post_init__(self) -> None:
        self.caps = self.binding.adapter.capabilities()
        snap = getattr(self.binding.adapter, "snapshot", None)
        self.snap: Callable[[SourceRequest], Awaitable[str | None]] | None = snap if callable(snap) else None
        self.q_name, self.b_name = f"source{self.index}_queries", f"source{self.index}_transfer_bytes"

    # --- budget, throttle and calls ---------------------------------------------------------------------

    def _page_rows(self) -> int:
        """Rows per page fetch: the requested page size capped by the source's maximum."""
        rows = self.page_rows or self.batch_rows
        return min(rows, self.caps.max_page_size or rows)

    def _left(self) -> int | None:
        cap = self.ctx.plan.budgets.max_queries_per_source
        return None if cap is None else cap - self.ctx.spent(self.q_name)

    def _query(self) -> None:
        """Admit one source call: refuse it when a budget is spent, wait for the throttle, spend one query."""
        b = self.ctx.plan.budgets
        if (left := self._left()) is not None and left <= 0:
            raise SourceBudgetExhausted(self.source_id, "queries")
        if b.max_transfer_bytes_per_source is not None and \
                self.ctx.spent(self.b_name) >= b.max_transfer_bytes_per_source:
            raise SourceBudgetExhausted(self.source_id, "transfer_bytes")
        self.throttle.wait()
        self.ctx.spend(self.q_name, 1)

    def _call(self, make: Callable[[], Awaitable[T]], size: Callable[[T], int],
              stage: str = "retrieval.call") -> T:
        retries = self.binding.throttle.max_retries if self.binding.throttle else 0
        for attempt in itertools.count():
            self.ctx.raise_if_cancelled()
            self._query()
            try:
                with perf.measure(stage, self.source_id):  # 19A: source latency of one call
                    result = asyncio.run(make())
            except JobStop:
                raise
            except Exception as e:
                if is_backoff(e) and self.throttle.signal() and attempt < retries:
                    continue
                raise
            self.throttle.succeeded()
            self.ctx.spend(self.b_name, size(result))
            return result
        raise AssertionError("unreachable")

    def _request(self, iv: Interval) -> SourceRequest:
        b = self.binding
        return SourceRequest(run_id=self.ctx.run_id, source_id=self.source_id, subject_refs=b.subject_refs,
                             tenant=b.tenant, fields=b.fields, interval=iv)

    def _marker(self, iv: Interval) -> str | None:
        """Fresh snapshot marker for a scope; None when unsupported, unknown or the call failed."""
        if self.snap is None:
            return None
        snap = self.snap
        try:
            return self._call(lambda: snap(self._request(iv)), lambda m: len(m or ""), "retrieval.snapshot")
        except JobStop:
            raise
        except Exception as e:  # noqa: BLE001 - an unreadable marker is an unknown snapshot
            self.ctx.log("pipeline.snapshot_failed", error_type=type(e).__name__)
            return None

    # --- phases -------------------------------------------------------------------------------------------

    def prepare(self) -> None:
        """Verify committed snapshots, then plan the gaps. Budget exhaustion leaves the rest unplanned."""
        try:
            self._verify()
        except SourceBudgetExhausted as e:
            self.exhausted = e.budget
        committed = [cp.window for cp in self.ctx.checkpoints(self.source_id)]
        gaps = uncovered(self.ctx.plan.interval, committed)
        if gaps and not self.exhausted:
            try:
                self.floor = retention_floor(self.ctx, self.binding, self.source_id,
                                             lambda make: self._call(make, lambda v: 0,
                                                                     "retrieval.retention_floor"))
            except SourceBudgetExhausted as e:
                self.exhausted = e.budget
        for i, gap in enumerate(gaps):
            if self.exhausted:
                self._left_by_budget(gaps[i:])
                return
            if self.floor is not None and gap.start < self.floor:
                cut = min(gap.end, self.floor)
                self.planned.append(PlannedWindow(Window(self.source_id, gap.start, cut), RETENTION,
                                                  BEFORE_RETENTION, None))
                if gap.end <= self.floor:
                    continue
                gap = Interval(start=cut, end=gap.end)
            try:
                self.planned += self._plan(gap)
            except SourceBudgetExhausted as e:
                self.exhausted = e.budget
                self._left_by_budget(gaps[i:])
                return
        self.plan_estimate = estimate(self.source_id, self.planned, self._page_rows(), self.snap is not None)
        self.ctx.log("pipeline.plan_estimate", count=self.plan_estimate.rows, windows=len(self.planned))

    def _verify(self) -> None:
        for cp in self.ctx.checkpoints(self.source_id):
            stored = cp.cursor if cp.cursor and cp.cursor.startswith(MARKER_PREFIX) else None
            if stored is None:
                self.stats["snapshot_unknown"] += 1
                continue
            now = self._marker(Interval(start=cp.window.start, end=cp.window.end))
            if now is None:
                self.stats["snapshot_unverified"] += 1
            elif MARKER_PREFIX + now != stored:
                self.ctx.uncommit_window(cp.window)
                self.changed.append(cp.window)
                self.ctx.log("pipeline.source_changed", windows=1)

    def _plan(self, gap: Interval) -> list[PlannedWindow]:
        b = self.binding
        mode = self.ctx.plan.analysis_mode
        if not self.caps.aggregate:
            return plan_gap(self.source_id, gap, mode, None, "aggregate_unsupported", b.max_window_rows)
        taken = self.snap is not None
        marker = self._marker(gap) if taken else None  # before the aggregate read
        request = AggregateRequest(**self._request(gap).model_dump(), group_by=("subject_ref",), bucket="day")
        try:
            result = self._call(lambda: b.adapter.aggregate(request), lambda r: len(r.model_dump_json()),
                                "retrieval.aggregate")
        except JobStop:
            raise
        except Exception as e:  # noqa: BLE001 - fall back to a detailed scan, reason recorded
            self.ctx.log("pipeline.aggregate_failed", error_type=type(e).__name__)
            self.ctx.record_source_contact(self.source_id, error_code(e))
            return plan_gap(self.source_id, gap, mode, None, "aggregate_failed", b.max_window_rows, marker, taken)
        failed = next((r for r in result.coverage if r.state in (CoverageState.failed, CoverageState.unauthorized)),
                      None)
        self.ctx.record_source_contact(self.source_id, None if failed is None else (failed.reason or failed.state))
        counts = complete_counts(result, b.subject_refs)
        return plan_gap(self.source_id, gap, mode, counts, "aggregate_incomplete", b.max_window_rows, marker,
                        taken)

    def execute(self) -> None:
        """Run planned windows. Once a budget is exhausted, windows examined by aggregate counts (no further
        source calls) are still committed; every other window is listed as remaining."""
        left_over = []
        for n, pw in enumerate(self.planned):
            self.ctx.raise_if_cancelled()
            if self.ctx.is_committed(pw.window):
                continue
            if self.exhausted and pw.method == DETAILED:
                left_over.append(pw)
                continue
            try:
                with perf.measure(f"window.{pw.method}", self.source_id):  # 19A: one window, end to end
                    self._execute(n, pw)
            except SourceBudgetExhausted as e:
                self.exhausted = e.budget
                left_over.append(pw)
        for p in left_over:
            self.ctx.record_window_gap(p.window, "budget", self.exhausted)
        self.remaining = [_fmt(p.window.start, p.window.end) for p in left_over] + self.remaining

    def _left_by_budget(self, gaps: list[Interval]) -> None:
        """Unplanned gaps left by an exhausted budget: listed in the note and recorded for reconciliation."""
        self.remaining += [_fmt(g.start, g.end) for g in gaps]
        for g in gaps:
            self.ctx.record_window_gap(Window(self.source_id, g.start, g.end), "budget", self.exhausted)

    def _execute(self, n: int, pw: PlannedWindow) -> None:
        w, b = pw.window, self.binding
        if pw.method == RETENTION:
            self.stats["before_retention"] += 1
            self.incomplete += commit_before_retention(self.ctx, w, b.subject_refs, pw.reason,
                                                       {"examined_by_aggregate": False})
            return
        changed = any(_overlaps(w, c) for c in self.changed)
        if pw.method == DETAILED and pw.expected_rows is not None and (left := self._left()) is not None:
            need = max(1, math.ceil(pw.expected_rows / self._page_rows())) + int(self.snap is not None and
                                                                         not pw.marker_taken)
            if need > left:
                raise SourceBudgetExhausted(self.source_id, "queries")
        marker = pw.marker if pw.marker_taken else self._marker(Interval(start=w.start, end=w.end))
        label = "changed" if changed else ("recorded" if marker is not None else "unknown")
        cursor = None if marker is None else MARKER_PREFIX + marker
        flags = {"examined_by_aggregate": pw.method == AGGREGATE, "detailed_fallback": pw.reason in FALLBACK_REASONS,
                 "split_parts": pw.parts, "aggregate_rows": pw.expected_rows, "recomputed_after_change": changed,
                 "snapshot_known": marker is not None}
        self.stats["recomputed"] += changed
        self.stats["snapshot_unknown"] += marker is None
        if pw.method == AGGREGATE:
            self.stats["aggregate"] += 1
            counts = dict(pw.subject_counts or ())
            days = pl.DataFrame([(w.source_id, w.start, w.end, s, counts[s], None, None, [],
                                  CoverageState.examined.value, None, AGGREGATE, pw.reason, label)
                                 for s in b.subject_refs], schema=SUBJECT_DAYS, orient="row")
            write_window(self.ctx, w, days, pl.DataFrame(schema=ACTION_DAYS))
            commit_window(self.ctx, w, {"events": sum(counts.values()), "subjects": len(b.subject_refs),
                                        "subjects_incomplete": 0, **flags}, days, pl.DataFrame(schema=ACTION_DAYS),
                          cursor=cursor)
            return
        self.stats["detailed"] += 1
        self.stats["fallback"] += pw.reason in FALLBACK_REASONS
        self.stats["split"] += pw.parts > 1
        budget = row_budget(self.ctx)
        self.ctx.spend("source_requests", 1)
        self._more_pages = True
        hooks = PageHooks(before_page=self._before_page, after_page=self._after_page,
                          on_error=lambda e: is_backoff(e) and self.throttle.signal())
        scan = scan_window(self.ctx, b, w, f"s{self.index}w{n}", self.batch_rows, self.memory_bytes, budget,
                           hooks, snapshot=label, plan_reason=pw.reason, quota_bytes=self.quota_bytes,
                           page_rows=self.page_rows)
        write_window(self.ctx, w, scan.subject_days, scan.action_days, scan.process_days)
        self.ctx.record_source_contact(self.source_id, scan.error_code if scan.failed else None)
        if scan.failed:
            self.failed += 1
            self.ctx.record_window_gap(w, "failed", scan.error_code)
            return
        self.incomplete += scan.gaps
        commit_window(self.ctx, w, {**scan.meta, **flags}, scan.subject_days, scan.action_days, scan.process_days,
                      cursor=cursor)

    def _before_page(self) -> None:
        # a page without next_cursor was the last one: the closing fetch makes no source call
        if self._more_pages:
            self._query()

    def _after_page(self, page: Page) -> None:
        self._more_pages = page.next_cursor is not None
        self.throttle.succeeded()
        self.ctx.spend(self.b_name, len(page.model_dump_json()))


def _cancellable_sleep(ctx: JobContext) -> Callable[[float], None]:
    def sleep(seconds: float) -> None:
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            ctx.raise_if_cancelled()
            time.sleep(min(left, 1.0))
    return sleep


def _note(sources: list[_Source]) -> str | None:
    parts = []
    failed, incomplete = sum(s.failed for s in sources), sum(s.incomplete for s in sources)
    if failed or incomplete:
        parts.append(f"{failed} windows failed and not committed; {incomplete} subject-days incomplete")
    for s in sources:
        if s.exhausted:
            parts.append(f"budget exhausted for {s.source_id} ({s.exhausted}); {len(s.remaining)} windows or "
                         f"periods remain: {_listed(s.remaining)}")
        if s.changed:
            parts.append(f"source changed for {s.source_id}: {len(s.changed)} committed windows recomputed: "
                         f"{_listed([_fmt(w.start, w.end) for w in s.changed])}")
        st = s.stats
        if st["aggregate"] or st["detailed"]:
            parts.append(f"{s.source_id}: {st['aggregate']} windows examined by aggregate counts, "
                         f"{st['detailed']} by detailed scan ({st['fallback']} without usable aggregate counts, "
                         f"{st['split']} split from dense days)")
        if st["before_retention"]:
            parts.append(f"{s.source_id}: {st['before_retention']} periods before the source's retention floor "
                         f"({s.floor.isoformat(timespec='seconds') if s.floor else 'unknown'}) recorded as absent")
        if unknown := st["snapshot_unknown"] + st["snapshot_unverified"]:
            parts.append(f"{s.source_id}: snapshot unknown for {unknown} windows")
    return "; ".join(parts) or None


def run(ctx: JobContext, settings: Settings, binder: Binder = unbound, *,
        clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] | None = None) -> Outcome:
    memory_bytes, batch_rows = settings.pipeline_memory_bytes, settings.pipeline_batch_rows
    if memory_bytes is None or batch_rows is None:
        raise JobPaused("pipeline_limits_unset")
    sleep = sleep or _cancellable_sleep(ctx)
    sources = []
    for i, src in enumerate(ctx.plan.source_ids):
        binding = bind(ctx, binder, src)
        s = _Source(ctx, i, src, binding, Throttle(binding.throttle, clock, sleep), batch_rows, memory_bytes,
                    quota_bytes=settings.scratch_quota_bytes, page_rows=settings.pipeline_page_rows)
        s.prepare()
        sources.append(s)
    if not any(s.exhausted for s in sources):  # every window is planned: the total is measured
        ctx.set_windows_total(sum(len(ctx.checkpoints(s.source_id)) + len(s.planned) for s in sources))
    for s in sources:
        s.execute()
    note = _note(sources)
    if any(s.exhausted or s.failed or s.incomplete for s in sources):
        return Outcome.partial(note or "partial")
    return Outcome.complete(note)


def make_runner(settings: Settings, binder: Binder = unbound) -> Runner:
    return Runner(run=lambda ctx: run(ctx, settings, binder), needs_scratch=True)


def register(settings: Settings, binder: Binder = unbound) -> Runner:
    """Register the runner for KIND (wired by 05A, like the single-source runner)."""
    runner = make_runner(settings, binder)
    register_runner(KIND, runner)
    return runner
