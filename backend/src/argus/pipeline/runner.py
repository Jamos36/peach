"""Worker runner: stream one source per UTC day window through Polars, commit counts, keep features in scratch.

Windows are UTC days [d, d+1) clipped to the plan interval (D-003); an event at exactly 00:00:00 belongs to the
new day and the original offset never moves an event to another day. Each window is one scoped SourceRequest, so
resume re-requests only uncommitted windows.

Per window, per requested subject, the coverage state is the worst of what the source reported and what the
pipeline found:
- invalid rows (outside the window, missing or out-of-scope subject, wrong source) are counted by reason, never
  processed, and make the window `unknown` for their subject (or for every subject when unattributable);
- rows the source rejected (`PageCounts.rejected > 0`) cannot be placed in a window: every subject is `unknown`;
- a truncated page or truncated source coverage makes the window `truncated`;
- no coverage reported for a subject: `unknown`.
Counts are null in features unless the state is `examined`. Windows the source failed (`failed`,
`unauthorized` or an adapter exception) are recorded as gaps in features and are not committed, so a resume
retries them; the run then ends `partial`. Checkpoint metadata holds counts and flags only.

Retention (04D): when the adapter reports a retention floor (optional `retention_floor(request)`, else
`capabilities().retention_start`), the part of the plan before it is committed as `absent` with reason
`before_retention` (events null, never zero) and is not requested from the source; the run ends `partial`.
Every window outcome also updates the source's contact status (last success, or last failure code).
"""

import asyncio
import contextlib
import re
import shutil
import time as clock
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Protocol, runtime_checkable

import polars as pl

from argus import perf
from argus.adapters.file_export import FieldMapping, FileExportAdapter, FileFormat, ImportBounds, stage_file
from argus.contracts import (
    Budgets,
    CoverageRecord,
    CoverageState,
    Interval,
    Page,
    SourceAdapter,
    SourceRequest,
)
from argus.settings import Settings
from argus.worker import (
    BudgetExhausted,
    Cancelled,
    JobContext,
    JobFailed,
    JobPaused,
    JobStop,
    Outcome,
    Runner,
    Window,
    register_runner,
)

from .buffer import WindowBuffer
from .features import ACTION_DAYS, PROCESS_COUNTS, PROCESS_DAYS, SUBJECT_DAYS, commit_window, write_window
from .schema import to_frame
from .throttle import ThrottlePolicy

KIND = "investigation.single_source"

_S = CoverageState
# worst first; a window's state per subject is the worst one observed
_RANK = [_S.failed, _S.unauthorized, _S.truncated, _S.unknown, _S.absent, _S.sampled, _S.available, _S.examined]
_FAILED = {_S.failed, _S.unauthorized}
BEFORE_RETENTION = "before_retention"
OUTSIDE_EXPORT_PERIOD = "outside_export_period"  # file export: outside the declared covered period (absent)
_CODE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


@runtime_checkable
class SupportsRetentionFloor(Protocol):
    """Optional adapter method (04D).

    `retention_floor(request)` returns the timestamp of the earliest record the source still holds (UTC), for
    the request's source and tenant but regardless of its subjects and interval, or None when unknown (e.g. an
    empty source). It reads one aggregate value (a MIN), never record values, and raises on source errors
    (treated as unknown). Days before the floor are `absent` (`before_retention`), never zero.
    Implemented: sql (MIN over the approved view), elastic (min aggregation over the configured indices).
    Declared instead (`capabilities().retention_start`, no source call): splunk and rest from `retention_days`
    in the approved definition (unset: unknown). file_export never infers a floor from its first row (a
    subject-scoped export starts at the subject's first activity); it reports requests outside the declared
    covered period itself as `absent` / `outside_export_period`.
    """

    async def retention_floor(self, request: SourceRequest) -> datetime | None: ...


def error_code(e: BaseException) -> str:
    """Payload-free code of a source failure: the adapter's own code when it has a safe one, else the class name."""
    code = getattr(e, "code", None)
    return code if isinstance(code, str) and _CODE.match(code) else type(e).__name__


@dataclass(frozen=True)
class SourceBinding:
    """What a run needs for one source: the adapter and the frozen, already resolved scope."""

    adapter: SourceAdapter
    subject_refs: tuple[str, ...]
    fields: tuple[str, ...]
    tenant: str | None = None
    # Planner (04B) settings from the source configuration; None: not throttled / days are never split.
    throttle: ThrottlePolicy | None = None
    max_window_rows: int | None = None  # split a day whose aggregate count exceeds this into equal sub-windows


Binder = Callable[[JobContext, str], SourceBinding]


def unbound(ctx: JobContext, source_id: str) -> SourceBinding:
    """Default binder: the plan carries a scope reference, not resolved subjects or adapter inputs (05A)."""
    raise JobFailed("adapter_unavailable")


def bind(ctx: JobContext, binder: Binder, source_id: str) -> SourceBinding:
    """binder(ctx, source_id); a binding failure caused by the source (e.g. its export cannot be staged) is
    recorded as a contact failure before it propagates. JobStop (budget, quota, pause) is not a source failure."""
    try:
        return binder(ctx, source_id)
    except JobStop:
        raise
    except Exception as e:
        ctx.record_source_contact(source_id, error_code(e))
        raise


def day_windows(interval: Interval, source_id: str) -> list[Window]:
    d = datetime.combine(interval.start.date(), time(), UTC)
    out = []
    while d < interval.end:
        out.append(Window(source_id, max(d, interval.start), min(d + timedelta(days=1), interval.end)))
        d += timedelta(days=1)
    return out


@dataclass
class _Tally:
    subjects: tuple[str, ...]
    state: dict[str | None, tuple[CoverageState, str | None]] = field(default_factory=dict)
    invalid: Counter[str] = field(default_factory=Counter)
    source_rejected: int | None = 0
    truncated: bool = False

    def mark(self, subject: str | None, state: CoverageState, reason: str | None) -> None:
        """Lower a subject's state (None: every subject)."""
        for s in self.subjects if subject is None else (subject,):
            cur = self.state.get(s)
            if cur is None or _RANK.index(state) < _RANK.index(cur[0]):
                self.state[s] = (state, reason)

    def source_coverage(self, records: tuple[CoverageRecord, ...], window: Window) -> None:
        for r in records:
            if r.interval.start < window.end and window.start < r.interval.end and (
                    r.subject_ref is None or r.subject_ref in self.subjects):
                self.mark(r.subject_ref, r.state, r.reason)


class _Processes:
    """Per-subject process-name counts of accepted rows (06A applications), summed per batch: memory follows the
    distinct (subject, process name) pairs of the window, not its rows."""

    _COMPACT = 64

    def __init__(self) -> None:
        self.parts: list[pl.DataFrame] = []

    def add(self, good: pl.DataFrame) -> None:
        self.parts.append(good.filter(pl.col("process_name").is_not_null())
                          .group_by("subject_ref", "process_name").agg(pl.len().alias("events")))
        if len(self.parts) > self._COMPACT:
            self.parts = [self.total()]

    def total(self) -> pl.DataFrame:
        if not self.parts:
            return pl.DataFrame(schema=PROCESS_COUNTS)
        return (pl.concat([p.select([pl.col(c).cast(t) for c, t in PROCESS_COUNTS.items()]) for p in self.parts])
                .group_by("subject_ref", "process_name").agg(pl.col("events").sum().cast(pl.UInt32()))
                .sort("subject_ref", "process_name"))


def _invalid_reason(source_id: str, subjects: tuple[str, ...], window: Window) -> pl.Expr:
    c = pl.col
    return (pl.when(c("source_id") != source_id).then(pl.lit("wrong_source"))
            .when(c("subject_ref").is_null()).then(pl.lit("missing_subject"))
            .when(~c("subject_ref").is_in(list(subjects))).then(pl.lit("outside_scope"))
            .when((c("ts_utc") < window.start) | (c("ts_utc") >= window.end)).then(pl.lit("outside_window"))
            .otherwise(None))


async def _stream(ctx: JobContext, b: SourceBinding, request: SourceRequest, window: Window, buf: WindowBuffer,
                  tally: _Tally, batch_rows: int, hooks: "PageHooks", procs: _Processes) -> None:
    reason = _invalid_reason(window.source_id, b.subject_refs, window)
    pages = b.adapter.stream_pages(request)
    try:
        while True:
            if hooks.before_page is not None:
                hooks.before_page()
            started = clock.perf_counter_ns()
            try:
                page = await anext(pages)
            except StopAsyncIteration:
                break
            finally:  # 19A: source latency per page fetch (the closing fetch included)
                perf.observe("retrieval.page", clock.perf_counter_ns() - started, window.source_id)
            ctx.raise_if_cancelled()
            if hooks.after_page is not None:
                hooks.after_page(page)
            _take_page(ctx, b, page, window, buf, tally, batch_rows, reason, procs)
    finally:
        if (aclose := getattr(pages, "aclose", None)) is not None:
            await aclose()


def _take_page(ctx: JobContext, b: SourceBinding, page: Page, window: Window, buf: WindowBuffer, tally: _Tally,
               batch_rows: int, reason: pl.Expr, procs: _Processes) -> None:
    ctx.spend("rows", page.counts.returned)
    if page.counts.rejected is None:
        tally.source_rejected = None
    elif page.counts.rejected:
        tally.source_rejected = None if tally.source_rejected is None else \
            tally.source_rejected + page.counts.rejected
        tally.mark(None, _S.unknown, "source_rejected_rows")
    if page.truncated:
        tally.truncated = True
        tally.mark(None, _S.truncated, "source_truncated")
    tally.source_coverage(page.coverage, window)
    with perf.measure("normalize", window.source_id, rows=len(page.events)):  # 19A: frame build and validation
        _take_events(b, page, window, buf, tally, batch_rows, reason, procs)


def _take_events(b: SourceBinding, page: Page, window: Window, buf: WindowBuffer, tally: _Tally, batch_rows: int,
                 reason: pl.Expr, procs: _Processes) -> None:
    for i in range(0, len(page.events), batch_rows):
        df = to_frame(page.events[i:i + batch_rows]).with_columns(reason.alias("_invalid"))
        # one entry per (subject, reason) in order of first occurrence: the same marks as row by row (19B)
        bad = (df.filter(pl.col("_invalid").is_not_null())
               .group_by("subject_ref", "_invalid", maintain_order=True).len())
        for subject, why, n in bad.iter_rows():
            tally.invalid[why] += n
            tally.mark(subject if subject in b.subject_refs else None, _S.unknown, f"invalid_{why}")
        good = df.filter(pl.col("_invalid").is_null()).drop("_invalid")
        if good.height:
            buf.add(good)
            procs.add(good)


def _subject_days(window: Window, subjects: tuple[str, ...], counts: pl.DataFrame, tally: _Tally,
                  snapshot: str | None = None, plan_reason: str | None = None) -> pl.DataFrame:
    by = {r["subject_ref"]: r for r in counts.iter_rows(named=True)}
    rows = []
    for s in subjects:
        state, why = tally.state.get(s, (_S.unknown, "no_source_coverage"))
        seen = by.get(s, {"events": 0, "unique_resources": 0, "mapping_versions": []})
        ok = state is _S.examined
        rows.append((window.source_id, window.start, window.end, s, seen["events"] if ok else None,
                     seen["events"], seen["unique_resources"] if ok else None, seen["mapping_versions"],
                     state.value, why, "detailed", plan_reason, snapshot))
    return pl.DataFrame(rows, schema=SUBJECT_DAYS, orient="row")


@dataclass(frozen=True)
class PageHooks:
    """Called around every page fetch of a detailed scan (the planner's throttle, budgets and backoff)."""

    before_page: Callable[[], None] | None = None  # may raise a JobStop (e.g. a source budget is exhausted)
    after_page: Callable[[Page], None] | None = None
    on_error: Callable[[Exception], None] | None = None  # a source failure (the window becomes a gap)


@dataclass(frozen=True)
class WindowScan:
    subject_days: pl.DataFrame
    action_days: pl.DataFrame
    process_days: pl.DataFrame  # per subject x process name (06A); join subject_days for coverage
    failed: bool  # the source failed: a gap, never committed
    gaps: int  # subject-days not examined
    meta: dict[str, int | float | bool | None]  # checkpoint counts
    error_code: str | None = None  # payload-free failure code when failed (source status)


class SourceBudgetExhausted(BudgetExhausted):
    def __init__(self, source_id: str, budget: str):
        super().__init__()
        self.source_id, self.budget = source_id, budget


class SourceSpend:
    """Per-source spend of one run, the single record both runners write and reconciliation, the budgets tab,
    the budget stop and performance read: `source<i>_queries` (one per source call; for a detailed scan one per
    page fetch that contacts the source) and `source<i>_transfer_bytes` (measured result bytes), i = index in
    plan.source_ids. A call is refused (SourceBudgetExhausted) once max_queries_per_source or
    max_transfer_bytes_per_source is spent."""

    def __init__(self, ctx: JobContext, source_id: str, index: int):
        self.ctx, self.source_id = ctx, source_id
        self.queries, self.transfer = f"source{index}_queries", f"source{index}_transfer_bytes"

    def queries_left(self) -> int | None:
        cap = self.ctx.plan.budgets.max_queries_per_source
        return None if cap is None else cap - self.ctx.spent(self.queries)

    def check(self) -> None:
        """Refuse the next call when a per-source budget is spent."""
        if (left := self.queries_left()) is not None and left <= 0:
            raise SourceBudgetExhausted(self.source_id, "queries")
        cap = self.ctx.plan.budgets.max_transfer_bytes_per_source
        if cap is not None and self.ctx.spent(self.transfer) >= cap:
            raise SourceBudgetExhausted(self.source_id, "transfer_bytes")

    def query(self) -> None:
        self.ctx.spend(self.queries, 1)

    def transferred(self, n: int) -> None:
        self.ctx.spend(self.transfer, n)

    def page_hooks(self, before: Callable[[], None] | None = None, after: Callable[[Page], None] | None = None,
                   on_error: Callable[[Exception], None] | None = None) -> "PageHooks":
        """Hooks for one detailed scan: a fetch after a page without next_cursor makes no source call and is
        neither checked nor counted. `before` runs between the budget check and the count (the planner's
        throttle), `after` after the page is counted."""
        more = [True]

        def before_page() -> None:
            if more[0]:
                self.check()
                if before is not None:
                    before()
                self.query()

        def after_page(page: Page) -> None:
            more[0] = page.next_cursor is not None
            self.transferred(len(page.model_dump_json()))
            if after is not None:
                after(page)

        return PageHooks(before_page=before_page, after_page=after_page, on_error=on_error)


def row_budget(ctx: JobContext) -> Budgets:
    """Request budget carrying the job's remaining max_rows; BudgetExhausted when none is left."""
    max_rows = ctx.plan.budgets.max_rows
    if max_rows is None:
        return Budgets()
    left = max_rows - ctx.spent("rows")
    if left <= 0:
        raise BudgetExhausted
    return Budgets(max_rows=left)


def scan_window(ctx: JobContext, binding: SourceBinding, w: Window, spill_name: str, batch_rows: int,
                memory_bytes: int, budget: Budgets, hooks: PageHooks = PageHooks(), *,
                snapshot: str | None = None, plan_reason: str | None = None,
                quota_bytes: int | None = None, page_rows: int | None = None) -> WindowScan:
    """Stream one window of one source through the buffer and summarize it. Does not commit. Pages of
    `page_rows` (default batch_rows) are converted in frames of at most batch_rows."""
    request = SourceRequest(run_id=ctx.run_id, source_id=w.source_id, subject_refs=binding.subject_refs,
                            tenant=binding.tenant, fields=binding.fields,
                            interval=Interval(start=w.start, end=w.end), budget=budget,
                            page_size=page_rows or batch_rows)
    s = getattr(ctx, "settings", None)
    headroom = ctx.scratch_headroom if s is not None and s.scratch_quota_bytes is not None \
        and s.scratch_total_bytes is not None and hasattr(ctx, "scratch_headroom") else None
    buf = WindowBuffer(ctx.scratch_dir / "pipeline" / "spill" / spill_name, memory_bytes, ctx.check_scratch,
                       quota_bytes, headroom)
    tally = _Tally(binding.subject_refs)
    procs = _Processes()
    raised: str | None = None
    try:
        try:
            asyncio.run(_stream(ctx, binding, request, w, buf, tally, batch_rows, hooks, procs))
        except Cancelled:
            with contextlib.suppress(Exception):
                asyncio.run(binding.adapter.cancel(ctx.run_id))
            raise
        except JobStop:
            raise
        except Exception as e:  # noqa: BLE001 - a source failure is a gap; only the type name is logged
            ctx.log("pipeline.window_failed", error_type=type(e).__name__)
            raised = error_code(e)
            tally.mark(None, _S.failed, "source_error")
            if hooks.on_error is not None:
                hooks.on_error(e)
        counts, actions = buf.summarize()
    finally:
        shutil.rmtree(buf.spill_dir, ignore_errors=True)  # spill parts never outlive their window
    subject_days = _subject_days(w, binding.subject_refs, counts, tally, snapshot, plan_reason)
    action_days = actions.with_columns(pl.lit(w.source_id).alias("source_id"),
                                       pl.lit(w.start).cast(ACTION_DAYS["window_start"]).alias("window_start"))
    process_days = procs.total().with_columns(
        pl.lit(w.source_id).alias("source_id"),
        pl.lit(w.start).cast(PROCESS_DAYS["window_start"]).alias("window_start")).select(list(PROCESS_DAYS))
    gaps = subject_days.filter(pl.col("coverage_state") != _S.examined.value).height
    meta = {"events": int(counts["events"].sum()), "invalid_rows": tally.invalid.total(),
            "source_rejected": tally.source_rejected, "subjects": len(binding.subject_refs),
            "subjects_incomplete": gaps, "truncated": tally.truncated, "spilled": buf.spilled}
    if any(why == OUTSIDE_EXPORT_PERIOD for _, why in tally.state.values()):
        meta["outside_export_period"] = True  # the export's declared covered period ends inside the window
    failures = [(st, why) for st, why in tally.state.values() if st in _FAILED]
    code = raised or next((why if why and _CODE.match(why) else st.value for st, why in failures), None)
    return WindowScan(subject_days, action_days, process_days, bool(failures), gaps, meta,
                      code if failures else None)


def retention_floor(ctx: JobContext, binding: SourceBinding, source_id: str,
                    call: Callable[[Callable[[], Awaitable[datetime | None]]], datetime | None] | None = None
                    ) -> datetime | None:
    """The source's retention floor for this run's scope, or None (unsupported, unknown or failed: logged and
    recorded as a contact failure). `call` runs the adapter call (the planner passes its budgeted, throttled
    caller); by default it runs directly."""
    floor = getattr(binding.adapter, "retention_floor", None)
    if not callable(floor):
        caps = getattr(binding.adapter, "capabilities", None)
        return caps().retention_start if callable(caps) else None
    request = SourceRequest(run_id=ctx.run_id, source_id=source_id, subject_refs=binding.subject_refs,
                            tenant=binding.tenant, fields=binding.fields, interval=ctx.plan.interval)
    try:
        if call is None:
            ctx.spend("source_requests", 1)
        if call is not None:
            value = call(lambda: floor(request))
        else:
            with perf.measure("retrieval.retention_floor", source_id):
                value = asyncio.run(floor(request))
    except JobStop:
        raise
    except Exception as e:  # noqa: BLE001 - an unreadable floor is unknown retention
        ctx.log("pipeline.retention_floor_failed", error_type=type(e).__name__)
        ctx.record_source_contact(source_id, error_code(e))
        return None
    ctx.record_source_contact(source_id)
    return value


def split_at(windows: list[Window], floor: datetime | None) -> list[Window]:
    """Windows with the one straddling `floor` cut in two at it."""
    if floor is None:
        return windows
    out = []
    for w in windows:
        if w.start < floor < w.end:
            out += [Window(w.source_id, w.start, floor), Window(w.source_id, floor, w.end)]
        else:
            out.append(w)
    return out


def commit_before_retention(ctx: JobContext, w: Window, subjects: tuple[str, ...], plan_reason: str | None = None,
                            extra: dict | None = None) -> int:
    """Write and commit a window before the source's retention floor: every subject `absent`, events null.
    Returns the subject-days recorded as not examined."""
    days = pl.DataFrame([(w.source_id, w.start, w.end, s, None, None, None, [], _S.absent.value, BEFORE_RETENTION,
                          None, plan_reason, None) for s in subjects], schema=SUBJECT_DAYS, orient="row")
    write_window(ctx, w, days, pl.DataFrame(schema=ACTION_DAYS))
    commit_window(ctx, w, {"events": None, "subjects": len(subjects), "subjects_incomplete": len(subjects),
                           "before_retention": True, **(extra or {})}, days, pl.DataFrame(schema=ACTION_DAYS))
    return len(subjects)


def process_source(ctx: JobContext, binding: SourceBinding, source_id: str, windows: list[Window],
                   batch_rows: int, memory_bytes: int, quota_bytes: int | None = None,
                   floor: datetime | None = None, page_rows: int | None = None, index: int = 0) -> tuple[int, int]:
    """Process uncommitted windows of one source. Returns (failed windows, incomplete subject-days). Windows
    ending at or before `floor` (the source's retention floor) are committed as absent without a source call."""
    failed = incomplete = 0
    spend = SourceSpend(ctx, source_id, index)
    for n, w in enumerate(split_at(windows, floor)):
        ctx.raise_if_cancelled()
        if ctx.is_committed(w):
            continue
        if floor is not None and w.end <= floor:
            incomplete += commit_before_retention(ctx, w, binding.subject_refs)
            continue
        budget = row_budget(ctx)
        ctx.spend("source_requests", 1)
        with perf.measure("window.detailed", source_id) as m:  # 19A: scan, features and commit of one window
            scan = scan_window(ctx, binding, w, f"w{n}", batch_rows, memory_bytes, budget, spend.page_hooks(),
                               quota_bytes=quota_bytes, page_rows=page_rows)
            m.rows = scan.meta["events"]
            write_window(ctx, w, scan.subject_days, scan.action_days, scan.process_days)
            ctx.record_source_contact(source_id, scan.error_code if scan.failed else None)
            if not scan.failed:
                commit_window(ctx, w, scan.meta, scan.subject_days, scan.action_days, scan.process_days)
        if scan.failed:
            failed += 1
            ctx.record_window_gap(w, "failed", scan.error_code)
            continue
        incomplete += scan.gaps
    return failed, incomplete


def run(ctx: JobContext, settings: Settings, binder: Binder = unbound) -> Outcome:
    memory_bytes, batch_rows = settings.pipeline_memory_bytes, settings.pipeline_batch_rows
    if memory_bytes is None or batch_rows is None:
        raise JobPaused("pipeline_limits_unset")
    plan_windows = {src: day_windows(ctx.plan.interval, src) for src in ctx.plan.source_ids}
    ctx.set_windows_total(sum(len(w) for w in plan_windows.values()))
    failed = incomplete = 0
    total = sum(len(w) for w in plan_windows.values())
    for src, windows in plan_windows.items():
        binding = bind(ctx, binder, src)
        floor = retention_floor(ctx, binding, src)
        if len(split_at(windows, floor)) != len(windows):  # a day straddling the floor is two windows
            total += 1
            ctx.set_windows_total(total)
        f, g = process_source(ctx, binding, src, windows, batch_rows, memory_bytes,
                              settings.scratch_quota_bytes, floor, settings.pipeline_page_rows,
                              ctx.plan.source_ids.index(src))
        failed, incomplete = failed + f, incomplete + g
    if failed or incomplete:
        return Outcome.partial(f"{failed} windows failed and not committed; {incomplete} subject-days incomplete")
    return Outcome.complete()


def make_runner(settings: Settings, binder: Binder = unbound) -> Runner:
    return Runner(run=lambda ctx: run(ctx, settings, binder), needs_scratch=True)


def register(settings: Settings, binder: Binder = unbound) -> Runner:
    """Register the runner for KIND. Called by whoever wires the worker (05A); not done at import."""
    runner = make_runner(settings, binder)
    register_runner(KIND, runner)
    return runner


def bind_file_export(settings: Settings, ctx: JobContext, source_id: str, original: Path, fmt: FileFormat,
                     mapping: FieldMapping, bounds: ImportBounds, subject_refs: tuple[str, ...],
                     fields: tuple[str, ...]) -> SourceBinding:
    """Stage an authorized export into this run's scratch and bind it (the only adapter wired so far; 05A
    supplies the designated file, approved mapping and resolved subjects). Other kinds: `unbound`."""
    staged = stage_file(original, settings=settings, run_id=ctx.run_id, source_id=source_id, bounds=bounds,
                        quota_check=ctx.check_scratch)
    adapter = FileExportAdapter(staged, fmt, mapping, bounds, settings=settings,
                                read_ahead_pages=settings.file_export_read_ahead_pages or 1,
                                aggregate_index_rows=settings.file_export_aggregate_index_rows)
    return SourceBinding(adapter, subject_refs, fields)
