"""Reconciliation (09C): multi-source coverage of one run, and aggregate-first versus detailed processing of the
same authorized windows (two runs, or the aggregate count and detailed scan of one window inside a run).

Everything is read from durable run state, never from a source: checkpoints and their counts, per-subject
coverage (`checkpoint_subjects`, 05C), the reasons windows were left uncommitted (`window_gaps`: budget or
source failure, written by the runners), the job's state and error code, budget usage and the current identity
directory. Counts and codes only.

Cells. One cell per source x subject x UTC day of the plan interval (D-003). A cell is `examined` (with its measured
event count) only when committed windows cover the whole day and every one of them examined the subject; else it
is omitted and carries a cause:

    budget            a per-source budget left the window (window_gaps), or the job stopped on its row budget
    source_failure    the source failed the window (window_gaps code, or committed state `failed`)
    unauthorized      the source denied the window
    missing_fields    the source or mapping rejected rows (missing mapped fields): reason source_rejected_rows
    attribution       rows without a subject or outside the approved subjects (invalid_missing_subject /
                      invalid_outside_scope / invalid_wrong_source), or the run failed resolving identities
    timezone_boundary rows outside their UTC day window (invalid_outside_window)
    truncation        a bound or budget cut the source's answer
    retention         before the source's retention floor, or outside a file export's declared covered period
                      (outside_export_period)
    run_stopped       the run was paused, cancelled or failed before the window (code: the job's error code)
    pending           the run has not reached the window yet
    unknown           not determinable from the record (never guessed)

Comparison of two runs (`compare`) needs the same case and an identical authorized scope: the same subjects,
sources and interval (budgets and analysis modes may differ: that is what is compared). Per cell: both examined
with equal counts match; different counts are `snapshot_change` when both days carry recorded source snapshot
markers that differ, else `unknown`; a cell omitted on one side takes that side's cause.

Unresolved identities are resolved now, against the current identity directory, for the plan's subjects, sources
and interval (argus.identity.scope_aliases). Sources with `subject_identity: direct` query the subject ids
themselves: not applicable. A directory source without a directory is `unknown`.
"""

import json
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from pydantic import Field

from argus.contracts import Contract, Interval, JobState, RunPlan, UtcDatetime
from argus.db import get_source
from argus.identity import Directory, scope_aliases
from argus.jobs.budgets import effective_budgets
from argus.pipeline.runner import BEFORE_RETENTION, OUTSIDE_EXPORT_PERIOD, day_windows

Cause = Literal["budget", "source_failure", "unauthorized", "missing_fields", "attribution", "timezone_boundary",
                "truncation", "retention", "snapshot_change", "run_stopped", "pending", "unknown"]
ATTRIBUTION_REASONS = frozenset({"invalid_missing_subject", "invalid_outside_scope", "invalid_wrong_source"})
# job error codes of a run that failed while resolving subject identities (argus.jobs.binding)
ATTRIBUTION_CODES = frozenset({"alias_coverage_partial", "alias_time_bounded", "directory_unavailable",
                               "identity_namespace_unset", "subject_identity_unset"})
_RANK = ["failed", "unauthorized", "truncated", "unknown", "absent", "sampled", "available", "examined"]
_ACTIVE = {JobState.draft, JobState.estimated, JobState.queued, JobState.running}
DirectoryProvider = Callable[[], Directory | None] | None


# Durable run state -------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class _Window:
    start: datetime
    end: datetime
    cursor: str | None
    meta: dict
    subjects: dict[str, tuple[str, int | None, str | None]]  # subject -> (state, events, reason)


@dataclass
class RunData:
    row: sqlite3.Row
    plan: RunPlan
    windows: dict[str, list[_Window]] = field(default_factory=dict)
    gaps: dict[str, list[tuple[datetime, datetime, str, str | None]]] = field(default_factory=dict)
    usage: dict[str, int] = field(default_factory=dict)
    expired: bool = False

    @property
    def subjects(self) -> tuple[str, ...]:
        if self.plan.subject_ids:
            return tuple(self.plan.subject_ids)
        return tuple(sorted({s for ws in self.windows.values() for w in ws for s in w.subjects}))


def _dt(text: str) -> datetime:
    return datetime.fromisoformat(text)


def load_run(conn: sqlite3.Connection, job_id: str) -> RunData:
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    plan = RunPlan.model_validate_json(row["plan_json"])
    run = RunData(row=row, plan=plan, windows={s: [] for s in plan.source_ids}, gaps={s: [] for s in plan.source_ids})
    subj: dict[tuple[str, str], dict] = defaultdict(dict)
    for r in conn.execute("SELECT source_id, window_start, subject_ref, state, events, reason FROM checkpoint_subjects "
                          "WHERE job_id = ?", (job_id,)):
        subj[(r["source_id"], r["window_start"])][r["subject_ref"]] = (r["state"], r["events"], r["reason"])
    for r in conn.execute("SELECT * FROM checkpoints WHERE job_id = ? ORDER BY source_id, window_start", (job_id,)):
        run.windows.setdefault(r["source_id"], []).append(_Window(
            _dt(r["window_start"]), _dt(r["window_end"]), r["cursor"], json.loads(r["meta_json"] or "{}"),
            subj.get((r["source_id"], r["window_start"]), {})))
    for r in conn.execute("SELECT * FROM window_gaps WHERE job_id = ?", (job_id,)):
        run.gaps.setdefault(r["source_id"], []).append((_dt(r["window_start"]), _dt(r["window_end"]), r["cause"],
                                                        r["code"]))
    run.usage = dict(conn.execute("SELECT name, amount FROM job_usage WHERE job_id = ?", (job_id,)).fetchall())
    run.expired = row["windows_committed"] > 0 and not any(run.windows.values())
    return run


# Cells -------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Cell:
    state: str  # "examined", a CoverageState value, or "not_committed"
    events: int | None = None
    examined_by: str | None = None  # aggregate / detailed / mixed (examined cells)
    cause: str | None = None  # None when examined
    code: str | None = None
    marker: str | None = None  # source snapshot marker of a single whole-day window (internal, never output)

    @property
    def examined(self) -> bool:
        return self.state == "examined"


def cause_of(state: str, reason: str | None) -> str:
    """Cause of a committed but not examined subject-day, from its coverage state and reason code."""
    if reason == "source_rejected_rows":
        return "missing_fields"
    if reason in ATTRIBUTION_REASONS:
        return "attribution"
    if reason == "invalid_outside_window":
        return "timezone_boundary"
    if state == "truncated" or reason == "source_truncated":
        return "truncation"
    if reason in (BEFORE_RETENTION, OUTSIDE_EXPORT_PERIOD):
        return "retention"
    if state == "unauthorized":
        return "unauthorized"
    if state == "failed":
        return "source_failure"
    return "unknown"


def _covers(spans: list[tuple[datetime, datetime]], lo: datetime, hi: datetime) -> bool:
    cur = lo
    for s, e in sorted(spans):
        if s > cur:
            return False
        cur = max(cur, e)
        if cur >= hi:
            return True
    return cur >= hi


def _not_committed(run: RunData, source_id: str, lo: datetime, hi: datetime) -> Cell:
    recorded = [(c, code) for s, e, c, code in run.gaps.get(source_id, []) if s < hi and lo < e]
    for want in ("budget", "failed"):
        for c, code in recorded:
            if c == want:
                cause = "budget" if c == "budget" else ("unauthorized" if code == "unauthorized" else "source_failure")
                return Cell("not_committed", cause=cause, code=code)
    state, code = JobState(run.row["state"]), run.row["error_code"]
    if code == "budget_exhausted":
        return Cell("not_committed", cause="budget", code="rows")
    if code in ATTRIBUTION_CODES:
        return Cell("not_committed", cause="attribution", code=code)
    if state in _ACTIVE:
        return Cell("not_committed", cause="pending", code=state.value)
    if state in (JobState.paused, JobState.cancelled, JobState.failed):
        return Cell("not_committed", cause="run_stopped", code=code or state.value)
    return Cell("not_committed", cause="unknown", code=None)


def cell(run: RunData, source_id: str, subject: str, lo: datetime, hi: datetime,
         ws: list[_Window] | None = None) -> Cell:
    """`ws`: the source's committed windows overlapping the day, when the caller already selected them."""
    if ws is None:
        ws = [w for w in run.windows.get(source_id, []) if w.start < hi and lo < w.end]
    if not _covers([(w.start, w.end) for w in ws], lo, hi):
        return _not_committed(run, source_id, lo, hi)
    rows = [w.subjects.get(subject) for w in ws]
    if any(r is None for r in rows):
        return Cell("unknown", cause="unknown", code="no_subject_detail")
    bad = [r for r in rows if r[0] != "examined"]
    if bad:
        state, _, reason = min(bad, key=lambda r: _RANK.index(r[0]) if r[0] in _RANK else 0)
        return Cell(state, cause=cause_of(state, reason), code=reason)
    by = {"aggregate" if w.meta.get("examined_by_aggregate") else "detailed" for w in ws}
    whole = len(ws) == 1 and ws[0].start <= lo and ws[0].end >= hi
    return Cell("examined", events=sum(r[1] or 0 for r in rows), examined_by=by.pop() if len(by) == 1 else "mixed",
                marker=ws[0].cursor if whole else None)


def days(plan: RunPlan) -> list[tuple[datetime, datetime]]:
    return [(w.start, w.end) for w in day_windows(plan.interval, "")]


# Contracts ---------------------------------------------------------------------------------------------------

class SourceSummary(Contract):
    source_id: str
    subject_days: int
    examined: int
    omitted: int
    omitted_by_cause: dict[str, int]
    events_examined: int  # measured events of the examined subject-days only
    examined_by_aggregate: int  # examined subject-days measured by aggregate counts only
    rows_rejected: int | None  # rows the source rejected in committed windows; None when not reported
    invalid_rows: int  # rows refused by the pipeline (outside window, subject or source)
    queries_spent: int | None
    queries_limit: int | None
    transfer_bytes_spent: int | None
    transfer_bytes_limit: int | None


class OmittedPeriod(Contract):
    source_id: str | None  # None: omitted by every source of the run (a complete gap)
    start: UtcDatetime
    end: UtcDatetime
    cause: str  # complete gaps: the sources' common cause, or "mixed" (see causes_by_source)
    code: str | None = None
    causes_by_source: dict[str, str] = Field(default_factory=dict)
    subject_refs: tuple[str, ...]


class Overlaps(Contract):
    subject_days_multi_source: int  # subject-days examined by two or more sources
    by_sources: dict[str, int]  # "src-a+src-b" -> subject-days examined by exactly those sources


class IdentitySource(Contract):
    source_id: str
    resolution: Literal["direct", "directory", "unknown"]
    state: Literal["not_applicable", "available", "unknown"]
    reason: str | None = None
    excluded_aliases: dict[str, int] = Field(default_factory=dict)  # reason -> aliases excluded for a subject (shared, ambiguous, ...)
    subject_shortages: dict[str, int] = Field(default_factory=dict)  # reason -> subject periods with no usable alias
    subjects_affected: int | None = None


class UnresolvedIdentities(Contract):
    state: Literal["not_applicable", "available", "unknown"]
    total: int | None  # excluded aliases + subject shortages; None when any source is unknown
    by_reason: dict[str, int]
    subjects_affected: int | None
    sources: tuple[IdentitySource, ...]
    row_attribution: dict[str, int]  # subject-days marked by unattributable or out-of-scope rows, by reason


class WindowDifference(Contract):
    """Inside one run: a window's aggregate count against its detailed scan."""

    source_id: str
    start: UtcDatetime
    end: UtcDatetime
    aggregate_rows: int
    detailed_events: int | None  # accepted rows of the detailed scan (a lower bound when incomplete)
    detailed_complete: bool
    cause: str
    code: str | None = None


class RunReconciliation(Contract):
    job_id: str
    case_id: str
    state: str
    analysis_mode: str
    interval: Interval
    source_ids: tuple[str, ...]
    subject_ids: tuple[str, ...]
    coverage_state: Literal["available", "expired"]
    subject_days: int  # subjects x sources x UTC days
    omitted_subject_days: int | None  # None: expired
    complete_gap_subject_days: int | None  # subject-days no source examined
    sources: tuple[SourceSummary, ...]
    omitted_periods: tuple[OmittedPeriod, ...]
    overlaps: Overlaps
    unresolved_identities: UnresolvedIdentities
    aggregate_vs_detailed_compared: int
    aggregate_vs_detailed: tuple[WindowDifference, ...]
    needs_acknowledgement: bool  # omitted periods, unresolved or unknown identities, or expired coverage


# Single run --------------------------------------------------------------------------------------------------

def _periods(entries: list[tuple[str, datetime, datetime, str, str | None]]) -> list[tuple]:
    """(subject, lo, hi, cause, code) per omitted cell -> contiguous periods per (subject, cause, code)."""
    out: list[list] = []
    for subject, lo, hi, cause, code in sorted(entries, key=lambda x: (x[0], x[1])):
        last = out[-1] if out else None
        if last and last[0] == subject and last[2] == lo and last[3] == cause and last[4] == code:
            last[2] = hi
        else:
            out.append([subject, lo, hi, cause, code])
    return [tuple(x) for x in out]


def _grouped(periods: list[tuple], source_id: str | None, causes: dict | None = None) -> list[OmittedPeriod]:
    groups: dict[tuple, list[str]] = defaultdict(list)
    for subject, lo, hi, cause, code in periods:
        key = (lo, hi, cause, code, tuple(sorted((causes or {}).get((subject, lo, cause), {}).items())))
        groups[key].append(subject)
    return [OmittedPeriod(source_id=source_id, start=lo, end=hi, cause=cause, code=code, causes_by_source=dict(by),
                          subject_refs=tuple(sorted(subs)))
            for (lo, hi, cause, code, by), subs in sorted(groups.items(), key=lambda kv: (kv[0][0], kv[0][2]))]


def _source_spend(conn: sqlite3.Connection, run: RunData, i: int) -> dict:
    b = effective_budgets(conn, run.row["id"], run.plan)
    return {"queries_spent": run.usage.get(f"source{i}_queries"), "queries_limit": b.max_queries_per_source,
            "transfer_bytes_spent": run.usage.get(f"source{i}_transfer_bytes"),
            "transfer_bytes_limit": b.max_transfer_bytes_per_source}


def _aggregate_vs_detailed(run: RunData) -> tuple[int, list[WindowDifference]]:
    compared, out = 0, []
    for src, ws in run.windows.items():
        for w in ws:
            m = w.meta
            if m.get("examined_by_aggregate") or m.get("aggregate_rows") is None:
                continue
            compared += 1
            complete = not m.get("subjects_incomplete") and not m.get("truncated")
            events = m.get("events")
            if complete and events == m["aggregate_rows"]:
                continue
            if not complete:
                bad = [r for r in w.subjects.values() if r[0] != "examined"]
                state, _, reason = min(bad, key=lambda r: _RANK.index(r[0]) if r[0] in _RANK else 0) if bad else \
                    ("truncated" if m.get("truncated") else "unknown", None, None)
                cause, code = cause_of(state, reason), reason
            else:
                cause, code = ("snapshot_change", None) if m.get("recomputed_after_change") else ("unknown", None)
            out.append(WindowDifference(source_id=src, start=w.start, end=w.end, aggregate_rows=m["aggregate_rows"],
                                        detailed_events=events, detailed_complete=complete, cause=cause, code=code))
    return compared, out


def unresolved_identities(conn: sqlite3.Connection, plan: RunPlan, directory: DirectoryProvider,
                          cells: dict[tuple, Cell] | None = None) -> UnresolvedIdentities:
    sources = []
    for src in plan.source_ids:
        cfg = get_source(conn, src)
        mode = cfg.options.get("subject_identity") if cfg else None
        if cfg is None or mode not in ("direct", "directory"):
            sources.append(IdentitySource(source_id=src, resolution="unknown", state="unknown",
                                          reason="source_not_configured" if cfg is None else "subject_identity_unset"))
            continue
        if mode == "direct":
            sources.append(IdentitySource(source_id=src, resolution="direct", state="not_applicable"))
            continue
        ns = cfg.options.get("identity_namespace")
        d = directory() if directory else None
        if not isinstance(ns, str) or not ns or d is None:
            sources.append(IdentitySource(source_id=src, resolution="directory", state="unknown",
                                          reason="identity_namespace_unset" if not ns else "directory_unavailable"))
            continue
        scope = scope_aliases(d, plan.subject_ids, plan.interval, {src: ns})
        excluded = Counter(str(x.reason) for x in {(x.alias, x.subject_id, str(x.reason)): x
                                                   for x in scope.excluded}.values())
        shortages = Counter(r.reason or "unknown" for r in scope.shortages)
        affected = {x.subject_id for x in scope.excluded} | {r.subject_ref for r in scope.shortages}
        sources.append(IdentitySource(source_id=src, resolution="directory", state="available",
                                      excluded_aliases=dict(sorted(excluded.items())),
                                      subject_shortages=dict(sorted(shortages.items())),
                                      subjects_affected=len(affected)))
    row_attr = Counter(c.code for c in (cells or {}).values() if c.cause == "attribution" and c.code)
    states = {s.state for s in sources}
    state = "unknown" if "unknown" in states else ("available" if "available" in states else "not_applicable")
    by_reason: Counter[str] = Counter()
    for s in sources:
        by_reason.update(s.excluded_aliases)
        by_reason.update(s.subject_shortages)
    known = state != "unknown"
    return UnresolvedIdentities(
        state=state, total=sum(by_reason.values()) if known else None, by_reason=dict(sorted(by_reason.items())),
        subjects_affected=sum(s.subjects_affected or 0 for s in sources) if known else None,
        sources=tuple(sources), row_attribution=dict(sorted(row_attr.items())))


def cells_of(run: RunData) -> dict[tuple[str, str, datetime], tuple[datetime, Cell]]:
    """(source, subject, day start) -> (day end, cell) for every cell of the run."""
    out = {}
    for src in run.plan.source_ids:
        for lo, hi in days(run.plan):
            ws = [w for w in run.windows.get(src, []) if w.start < hi and lo < w.end]
            for subject in run.subjects:
                out[(src, subject, lo)] = (hi, cell(run, src, subject, lo, hi, ws))
    return out


def reconcile_run(conn: sqlite3.Connection, job_id: str, directory: DirectoryProvider = None) -> RunReconciliation:
    """Multi-source coverage reconciliation of one run. The caller checked case membership."""
    run = load_run(conn, job_id)
    plan = run.plan
    cells = cells_of(run)
    unresolved = unresolved_identities(conn, plan, directory, {k: c for k, (_, c) in cells.items()})
    base = {"job_id": job_id, "case_id": run.row["case_id"], "state": run.row["state"],
            "analysis_mode": plan.analysis_mode.value, "interval": plan.interval, "source_ids": plan.source_ids,
            "subject_ids": run.subjects, "subject_days": len(cells), "unresolved_identities": unresolved}
    if run.expired:
        return RunReconciliation(**base, coverage_state="expired", omitted_subject_days=None,
                                 complete_gap_subject_days=None, sources=(), omitted_periods=(),
                                 overlaps=Overlaps(subject_days_multi_source=0, by_sources={}),
                                 aggregate_vs_detailed_compared=0, aggregate_vs_detailed=(), needs_acknowledgement=True)
    summaries, periods = [], []
    for i, src in enumerate(plan.source_ids):
        mine = [(k, hi, c) for k, (hi, c) in cells.items() if k[0] == src]
        omitted = [(k[1], k[2], hi, c.cause, c.code) for k, hi, c in mine if not c.examined]
        periods += _grouped(_periods(omitted), src)
        metas = [w.meta for w in run.windows.get(src, [])]
        rejected = [m.get("source_rejected", 0) for m in metas]
        summaries.append(SourceSummary(
            source_id=src, subject_days=len(mine), examined=len(mine) - len(omitted), omitted=len(omitted),
            omitted_by_cause=dict(sorted(Counter(o[3] for o in omitted).items())),
            events_examined=sum(c.events or 0 for _, _, c in mine if c.examined),
            examined_by_aggregate=sum(1 for _, _, c in mine if c.examined and c.examined_by == "aggregate"),
            rows_rejected=None if any(r is None for r in rejected) else sum(rejected),
            invalid_rows=sum(m.get("invalid_rows") or 0 for m in metas), **_source_spend(conn, run, i)))
    complete, causes, overlap = [], {}, Counter()
    for subject in run.subjects:
        for lo, hi in days(plan):
            per = {src: cells[(src, subject, lo)][1] for src in plan.source_ids}
            seen = sorted(s for s, c in per.items() if c.examined)
            if len(seen) > 1:
                overlap["+".join(seen)] += 1
            if not seen:
                by = {s: c.cause for s, c in per.items()}
                common = set(by.values())
                cause = common.pop() if len(common) == 1 else "mixed"
                causes[(subject, lo, cause)] = by if len(plan.source_ids) > 1 else {}
                complete.append((subject, lo, hi, cause, None))
    if len(plan.source_ids) > 1:  # with one source its omitted periods are the complete gaps
        periods += _grouped(_merge_complete(complete, causes), None, causes)
    compared, diffs = _aggregate_vs_detailed(run)
    omitted_total = sum(s.omitted for s in summaries)
    return RunReconciliation(
        **base, coverage_state="available", omitted_subject_days=omitted_total,
        complete_gap_subject_days=len(complete), sources=tuple(summaries), omitted_periods=tuple(periods),
        overlaps=Overlaps(subject_days_multi_source=sum(overlap.values()), by_sources=dict(sorted(overlap.items()))),
        aggregate_vs_detailed_compared=compared, aggregate_vs_detailed=tuple(diffs),
        needs_acknowledgement=bool(omitted_total) or unresolved.state == "unknown" or bool(unresolved.total))


def _merge_complete(entries: list[tuple], causes: dict) -> list[tuple]:
    """Complete-gap cells -> contiguous periods; adjacent days merge only when every source's cause matches."""
    out: list[list] = []
    for subject, lo, hi, cause, code in sorted(entries, key=lambda x: (x[0], x[1])):
        last = out[-1] if out else None
        if last and last[0] == subject and last[2] == lo and last[3] == cause and \
                causes.get((subject, last[1], cause)) == causes.get((subject, lo, cause)):
            last[2] = hi
        else:
            out.append([subject, lo, hi, cause, code])
    return [tuple(x) for x in out]


# Two runs ----------------------------------------------------------------------------------------------------

class ScopeMismatch(Exception):
    def __init__(self, code: str, differences: list[dict]):
        super().__init__(code)
        self.code, self.differences = code, differences


class RunRef(Contract):
    job_id: str
    state: str
    analysis_mode: str
    budgets: dict
    windows_committed: int


class CellView(Contract):
    state: str
    events: int | None = None
    examined_by: str | None = None
    cause: str | None = None
    code: str | None = None


class Difference(Contract):
    source_id: str
    subject_ref: str
    start: UtcDatetime
    end: UtcDatetime
    kind: Literal["count_mismatch", "omitted_in_a", "omitted_in_b", "omitted_in_both"]
    cause: str
    delta: int | None = None  # b - a events, both examined
    a: CellView
    b: CellView


class SourceComparison(Contract):
    source_id: str
    compared: int
    matched: int
    differences: int
    by_cause: dict[str, int]
    events_a: int  # over subject-days examined in both runs
    events_b: int


class Comparison(Contract):
    case_id: str
    interval: Interval
    source_ids: tuple[str, ...]
    subject_ids: tuple[str, ...]
    a: RunRef
    b: RunRef
    compared: int  # subject-days
    matched: int
    by_cause: dict[str, int]
    by_kind: dict[str, int]
    sources: tuple[SourceComparison, ...]
    differences: tuple[Difference, ...]  # first `limit`, ordered by source, subject and day
    differences_total: int
    truncated: bool
    omitted_periods_a: tuple[OmittedPeriod, ...]
    omitted_periods_b: tuple[OmittedPeriod, ...]
    unresolved_identities: UnresolvedIdentities


def scope_differences(a: RunPlan, b: RunPlan) -> list[dict]:
    out = []
    sa, sb = set(a.subject_ids), set(b.subject_ids)
    if sa != sb:
        out.append({"field": "subject_ids", "only_in_a": len(sa - sb), "only_in_b": len(sb - sa)})
    if set(a.source_ids) != set(b.source_ids):
        out.append({"field": "source_ids", "a": sorted(a.source_ids), "b": sorted(b.source_ids)})
    if a.interval != b.interval:
        out.append({"field": "interval", "a": a.interval.model_dump(mode="json"),
                    "b": b.interval.model_dump(mode="json")})
    return out


def _view(c: Cell) -> CellView:
    return CellView(state=c.state, events=c.events, examined_by=c.examined_by, cause=c.cause, code=c.code)


def _ref(run: RunData) -> RunRef:
    return RunRef(job_id=run.row["id"], state=run.row["state"], analysis_mode=run.plan.analysis_mode.value,
                  budgets=run.plan.budgets.model_dump(mode="json", exclude_none=True),
                  windows_committed=run.row["windows_committed"])


def compare(conn: sqlite3.Connection, job_a: str, job_b: str, directory: DirectoryProvider = None,
            limit: int = 500) -> Comparison:
    """Compare two runs of the same case over an identical authorized scope. Raises ScopeMismatch."""
    a, b = load_run(conn, job_a), load_run(conn, job_b)
    if a.row["case_id"] != b.row["case_id"]:
        raise ScopeMismatch("different_cases", [{"field": "case_id"}])
    if diffs := scope_differences(a.plan, b.plan):
        raise ScopeMismatch("scope_mismatch", diffs)
    if a.expired or b.expired:
        raise ScopeMismatch("run_data_expired", [{"field": "coverage", "a_expired": a.expired,
                                                  "b_expired": b.expired}])
    ca, cb = cells_of(a), cells_of(b)
    out: list[Difference] = []
    per: dict[str, Counter] = defaultdict(Counter)
    events: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for key in sorted(ca):
        src, subject, lo = key
        hi, x = ca[key]
        y = cb[key][1]
        per[src]["compared"] += 1
        if x.examined and y.examined:
            events[src][0] += x.events or 0
            events[src][1] += y.events or 0
            if x.events == y.events:
                per[src]["matched"] += 1
                continue
            cause = "snapshot_change" if x.marker and y.marker and x.marker != y.marker else "unknown"
            d = Difference(source_id=src, subject_ref=subject, start=lo, end=hi, kind="count_mismatch", cause=cause,
                           delta=(y.events or 0) - (x.events or 0), a=_view(x), b=_view(y))
        elif x.examined or y.examined:
            gone = y if x.examined else x
            d = Difference(source_id=src, subject_ref=subject, start=lo, end=hi,
                           kind="omitted_in_b" if x.examined else "omitted_in_a", cause=gone.cause or "unknown",
                           a=_view(x), b=_view(y))
        else:
            d = Difference(source_id=src, subject_ref=subject, start=lo, end=hi, kind="omitted_in_both",
                           cause=x.cause if x.cause == y.cause else "unknown", a=_view(x), b=_view(y))
        per[src][f"cause:{d.cause}"] += 1
        out.append(d)
    plan = a.plan
    sources = tuple(SourceComparison(
        source_id=src, compared=per[src]["compared"], matched=per[src]["matched"],
        differences=per[src]["compared"] - per[src]["matched"],
        by_cause={k[6:]: v for k, v in sorted(per[src].items()) if k.startswith("cause:")},
        events_a=events[src][0], events_b=events[src][1]) for src in plan.source_ids)
    ra = reconcile_run(conn, job_a, directory)
    rb = reconcile_run(conn, job_b, directory)
    return Comparison(
        case_id=a.row["case_id"], interval=plan.interval, source_ids=plan.source_ids, subject_ids=a.subjects,
        a=_ref(a), b=_ref(b), compared=len(ca), matched=sum(s.matched for s in sources),
        by_cause=dict(sorted(Counter(d.cause for d in out).items())),
        by_kind=dict(sorted(Counter(d.kind for d in out).items())), sources=sources,
        differences=tuple(out[:limit]), differences_total=len(out), truncated=len(out) > limit,
        omitted_periods_a=ra.omitted_periods, omitted_periods_b=rb.omitted_periods,
        unresolved_identities=ra.unresolved_identities)


# Report summary (17B report model, shown before sign-off) ----------------------------------------------------

def report_block(conn: sqlite3.Connection, job_id: str, directory: DirectoryProvider = None):
    """The run's reconciliation summary for the report model: counts and periods, no subject values."""
    from argus.reports import model as rm

    try:
        r = reconcile_run(conn, job_id, directory)
    except (ValueError, KeyError, TypeError):  # an unreadable stored plan or record: say so, never guess
        return rm.ReconciliationBlock(state="unavailable", reason="record_unreadable")
    u = r.unresolved_identities

    def counts(d: dict[str, int]) -> tuple:
        return tuple(rm.ExclusionCount(reason=k, count=v) for k, v in sorted(d.items()))

    return rm.ReconciliationBlock(
        state=r.coverage_state, subject_days=r.subject_days, omitted_subject_days=r.omitted_subject_days,
        complete_gap_subject_days=r.complete_gap_subject_days,
        omitted_periods=tuple(rm.OmittedPeriodBlock(source_id=p.source_id, start=p.start, end=p.end, cause=p.cause,
                                                    subjects=len(p.subject_refs)) for p in r.omitted_periods),
        unresolved_state=u.state, unresolved_identities=u.total, unresolved_by_reason=counts(u.by_reason),
        differences_by_cause=counts(dict(Counter(d.cause for d in r.aggregate_vs_detailed))),
        needs_acknowledgement=r.needs_acknowledgement)
