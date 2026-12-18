"""Change points, before/after windows and context (06B). Deterministic and explainable; nothing is a verdict.

Change points (method l1_binary_segmentation): each source x subject x feature x key series of covered-day values
(gap days and site-calendar days excluded, never filled) is split where the summed absolute distance to each
side's median is smallest; a split is kept only when it passes ChangeConfig (support, span, absolute change,
robust effect). The split with the largest cost reduction is taken first, up to max_change_points per series;
each kept point is then restated against its neighboring points and dropped if it no longer passes. Gap days
between or inside the windows are listed and labeled (spans_gap, coverage_hole, gaps_in_windows).

Context, shown beside results and never subtracted:
    access_change     directory membership changes (groups, roles, projects) and aigov grants, effective dates
                      and authority ("documented access change")
    telemetry_change  job_coverage: source first covered after the job's first day, coverage resumed after a
                      source-wide hole, mapping version (incl. schema) change, examination method change, source
                      snapshot changed, and source_wide_shift (the same-direction change point on the same day for
                      >= telemetry_share of the source's eligible subjects)
    workload          site workload / project calendar periods overlapping the day
Classification hint (one of Hint, with reasons): telemetry_change when telemetry context is near the day;
else access_change_context when an access change is; else activity_change when >= min_peer_subjects comparable
subjects of the source did not shift and no coverage hole separates the windows; else undetermined.
A deviation's hint uses only telemetry on or before its day (no look-ahead); only notable deviations (scored,
|robust z| >= min_effect) get a hint other than undetermined.
"""

import heapq
import statistics
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from itertools import pairwise

import polars as pl

from argus.aigov import GrantRecord
from argus.contracts import Interval
from argus.identity import Directory

from .baseline import Z_SCALE, Analysis, season
from .records import (
    BeforeAfter,
    ChangeConfig,
    ChangePoint,
    ContextEntry,
    ContextKind,
    Deviation,
    Feature,
    GapDay,
    Hint,
    Label,
    WindowStats,
    WorkloadRecord,
)

METHOD = "l1_binary_segmentation"
JOB = "job_coverage"
ONE = timedelta(days=1)
COMPARE_COMPARATOR = "covered days with a value; site-calendar days excluded"


@dataclass(frozen=True)
class ChangeInputs:
    """Site-supplied context for one job (all optional; job memory only). grants None = no grant source."""

    directory: Directory | None = None
    grants: Sequence[GrantRecord] | None = None
    workload: Sequence[WorkloadRecord] = ()


@dataclass(frozen=True)
class ChangeResult:
    change_points: tuple[ChangePoint, ...]
    context: tuple[ContextEntry, ...]  # every context entry of the job (stored for later comparisons)
    deviations: tuple[Deviation, ...]  # the analysis records with context and hints attached


def day_start(d: date) -> datetime:
    """UTC midnight of `d`."""
    return datetime.combine(d, time(), UTC)


# ---- statistics ----------------------------------------------------------------------------------------------

def _med_mad(xs: Sequence[float]) -> tuple[float | None, float | None]:
    if not xs:
        return None, None
    m = statistics.median(xs)
    return m, statistics.median([abs(x - m) for x in xs])


def effect(before: WindowStats, after: WindowStats) -> tuple[float | None, float | None]:
    """(after median - before median, robust effect 0.6745 * diff / sqrt((MAD_b^2 + MAD_a^2) / 2))."""
    if before.median is None or after.median is None:
        return None, None
    diff = after.median - before.median
    pooled = ((before.mad ** 2 + after.mad ** 2) / 2) ** 0.5
    return diff, (Z_SCALE * diff / pooled if pooled > 0 else None)


def window(start: date, end: date, values: Mapping[date, float], gaps: Mapping[date, str]) -> WindowStats:
    """Stats over the values of the UTC days [start, end); every other day is listed with its reason."""
    days = [start + i * ONE for i in range((end - start).days)]
    used = [d for d in days if d in values]
    xs = [values[d] for d in used]
    m, mad = _med_mad(xs)
    return WindowStats(period=Interval(start=day_start(start), end=day_start(end)), n=len(xs), median=m, mad=mad,
                       days=tuple(used), values=tuple(xs),
                       gaps=tuple(GapDay(day=d, reason=gaps.get(d, "no_record")) for d in days if d not in values),
                       covered_share=len(xs) / len(days) if days else 0.0)


def _l1_prefix(xs: Sequence[float]) -> list[float]:
    """cost[j] = sum |x - median| over xs[:j], by two heaps (lower half max-heap, upper half min-heap)."""
    lo: list[float] = []
    hi: list[float] = []
    slo = shi = 0.0
    out = [0.0]
    for x in xs:
        if not lo or x <= -lo[0]:
            heapq.heappush(lo, -x)
            slo += x
        else:
            heapq.heappush(hi, x)
            shi += x
        if len(lo) > len(hi) + 1:
            v = -heapq.heappop(lo)
            slo -= v
            heapq.heappush(hi, v)
            shi += v
        elif len(hi) > len(lo):
            v = heapq.heappop(hi)
            shi -= v
            heapq.heappush(lo, -v)
            slo += v
        out.append(shi - slo + -lo[0] * (len(lo) - len(hi)))
    return out


# ---- detection -----------------------------------------------------------------------------------------------

@dataclass
class _Series:
    source_id: str
    subject_ref: str
    feature: str
    key: str | None
    unit: str | None
    days: list[date]
    xs: list[float]
    excluded: dict[date, str] = field(default_factory=dict)  # calendar days and unavailable values


def _passes(cfg: ChangeConfig, d: list[date], xs: list[float], lo: int, k: int, hi: int) -> bool:
    if k - lo < cfg.min_support or hi - k < cfg.min_support:
        return False
    if (d[k - 1] - d[lo]).days + 1 < cfg.min_segment_days or (d[hi - 1] - d[k]).days + 1 < cfg.min_segment_days:
        return False
    (mb, ab), (ma, aa) = _med_mad(xs[lo:k]), _med_mad(xs[k:hi])
    diff = ma - mb
    if abs(diff) < cfg.min_abs_change:
        return False
    pooled = ((ab ** 2 + aa ** 2) / 2) ** 0.5
    return pooled == 0 or abs(Z_SCALE * diff / pooled) >= cfg.min_effect


def _best_split(cfg: ChangeConfig, d: list[date], xs: list[float], lo: int, hi: int) -> tuple[float, int] | None:
    seg = xs[lo:hi]
    pre, suf = _l1_prefix(seg), _l1_prefix(seg[::-1])
    n, whole = len(seg), pre[-1]
    best: tuple[float, int] | None = None
    for j in range(cfg.min_support, n - cfg.min_support + 1):
        cost = pre[j] + suf[n - j]
        if best is None or cost < best[0] - 1e-9:
            best = (cost, lo + j)
    if best is None or not _passes(cfg, d, xs, lo, best[1], hi):
        return None
    return whole - best[0], best[1]


def _splits(cfg: ChangeConfig, d: list[date], xs: list[float]) -> list[int]:
    """Indices where the after window starts. Largest cost reduction first, deterministic ties (earliest)."""
    heap: list[tuple[float, int, int, int]] = []

    def push(lo: int, hi: int) -> None:
        found = _best_split(cfg, d, xs, lo, hi)
        if found:
            heapq.heappush(heap, (-found[0], found[1], lo, hi))

    push(0, len(xs))
    chosen: list[int] = []
    while heap and len(chosen) < cfg.max_change_points:
        _, k, lo, hi = heapq.heappop(heap)
        chosen.append(k)
        push(lo, k)
        push(k, hi)
    chosen.sort()
    bounds = [0, *chosen, len(xs)]
    return [k for i, k in enumerate(chosen) if _passes(cfg, d, xs, bounds[i], k, bounds[i + 2])]


def _series(analysis: Analysis, cfg: ChangeConfig) -> list[_Series]:
    c = pl.col
    features = [f.value for f in (cfg.features or tuple(Feature))]
    v = (analysis.values.filter(c("feature").is_in(features))
         .with_columns(season=season(analysis.config.calendar)))
    out = []
    for (src, subj, feat, key), g in v.group_by(["source_id", "subject_ref", "feature", "key"], maintain_order=True):
        g = g.sort("day")
        s = _Series(src, subj, feat, key, g["unit"][0], [], [])
        for r in g.iter_rows(named=True):
            if r["season"] is not None:
                s.excluded[r["day"]] = f"calendar:{r['season']}"
            elif r["value"] is None:
                s.excluded[r["day"]] = r["reason"] or "unavailable"
            else:
                s.days.append(r["day"])
                s.xs.append(r["value"])
        out.append(s)
    return sorted(out, key=lambda s: (s.source_id, s.subject_ref, s.feature, s.key or ""))


def _gap_reasons(days: pl.DataFrame) -> dict[tuple[str, str], dict[date, str]]:
    out: dict[tuple[str, str], dict[date, str]] = defaultdict(dict)
    for src, subj, d, reason in days.filter(~pl.col("covered")).select(
            "source_id", "subject_ref", "day", "reason").iter_rows():
        out[(src, subj)][d] = reason
    return out


# ---- context -------------------------------------------------------------------------------------------------

def telemetry_context(analysis: Analysis) -> list[ContextEntry]:
    """Source-level telemetry changes observed in this job (authority job_coverage)."""
    out: list[ContextEntry] = []
    if analysis.sources.is_empty():
        return out
    first_day = analysis.days["day"].min()
    for (src,), g in analysis.sources.group_by(["source_id"], maintain_order=True):
        rows = g.sort("day").to_dicts()
        covered = [r for r in rows if r["covered_subjects"]]
        if not covered:
            continue

        def entry(r: dict, kind: str, detail: str | None, src: str = src) -> ContextEntry:
            return ContextEntry(kind=ContextKind.telemetry_change, type=kind, at=day_start(r["day"]), source_id=src,
                                detail=detail, authority=JOB)

        if covered[0]["day"] > first_day:
            out.append(entry(covered[0], "source_first_covered", None))
        hole = 0
        for r in rows:
            if not r["covered_subjects"]:
                hole += 1
            else:
                if hole and r["day"] != covered[0]["day"]:
                    out.append(entry(r, "coverage_resumed", f"after {hole} source-wide gap days"))
                hole = 0
        for prev, r in pairwise(covered):
            for col, kind in (("mapping_versions", "mapping_version_change"), ("examined_by", "examined_by_change")):
                a, b = prev[col] or [], r[col] or []
                if a and b and a != b:
                    out.append(entry(r, kind, f"{','.join(a)} -> {','.join(b)}"))
        out += [entry(r, "snapshot_changed", None) for r in covered if r["snapshot_changed"]]
    return out


def access_context(subjects: Iterable[str], start: datetime, end: datetime,
                   inputs: ChangeInputs) -> list[ContextEntry]:
    """Membership (group / role / project) changes and grants effective in [start, end) per subject."""
    out: list[ContextEntry] = []
    directory = inputs.directory
    subjects = sorted(set(subjects))
    for s in subjects:
        for ch in directory.membership_changes(s, start, end) if directory else ():
            out.append(ContextEntry(kind=ContextKind.access_change, type=ch.change, at=ch.at, subject_ref=s,
                                    detail=f"{ch.kind}:{ch.group}", authority=ch.authority))
    for g in inputs.grants or ():
        for at, change in ((g.effective_from, "granted"), (g.effective_to, "revoked")):
            if at is None or not start <= at < end:
                continue
            if g.principal_kind == "subject":
                holders = [(g.principal, None)] if g.principal in subjects else []
            else:
                probe = at if change == "granted" else at - timedelta(microseconds=1)
                holders = [(s, g.principal) for s in subjects if directory and any(
                    m.group == g.principal for m in directory.memberships_at(s, probe))]
            for s, via in holders:
                detail = f"grant {g.target_kind}:{g.target}" + (f" via group {via}" if via else "")
                out.append(ContextEntry(kind=ContextKind.access_change, type=change, at=at, subject_ref=s,
                                        detail=detail, authority=g.authority))
    return out


def workload_context(inputs: ChangeInputs) -> list[ContextEntry]:
    return [ContextEntry(kind=ContextKind.workload, type="workload_period", at=w.effective_from,
                         until=w.effective_to, subject_ref=w.subject_ref, detail=w.label, authority=w.authority)
            for w in inputs.workload]


def near(entries: Iterable[ContextEntry], source_id: str, subject_ref: str, day: date, days: int,
         telemetry_after: bool = True) -> tuple[ContextEntry, ...]:
    """Entries for this source/subject within +-days of `day` (telemetry only up to `day` unless
    telemetry_after). Workload periods match when they overlap the range."""
    lo, hi = day_start(day - days * ONE), day_start(day + (days + 1) * ONE)
    out = []
    for e in entries:
        if e.source_id not in (None, source_id) or e.subject_ref not in (None, subject_ref):
            continue
        end = e.until or (e.at + timedelta(microseconds=1) if e.kind != ContextKind.workload else None)
        if e.kind == ContextKind.telemetry_change and not telemetry_after:
            hi_t = day_start(day + ONE)
            if lo <= e.at < hi_t:
                out.append(e)
        elif e.at < hi and (end is None or end > lo):
            out.append(e)
    return tuple(sorted(out, key=_order))


def _order(e: ContextEntry) -> tuple:
    return (e.at, e.kind.value, e.type, e.source_id or "", e.subject_ref or "", e.detail or "", e.authority)


def hint(context: Sequence[ContextEntry], peers: tuple[int, int] | None, cfg: ChangeConfig,
         extra: Sequence[str] = (), hole: bool = False) -> tuple[Hint, tuple[str, ...]]:
    """peers: (shifted, eligible) comparable subjects of the source, or None when not compared."""
    reasons = list(extra)
    tele = sorted({e.type for e in context if e.kind == ContextKind.telemetry_change})
    access = [e for e in context if e.kind == ContextKind.access_change]
    work = [e for e in context if e.kind == ContextKind.workload]
    reasons += [f"telemetry:{t}" for t in tele]
    reasons += [f"access:{e.type}@{e.at.date().isoformat()}" for e in access]
    reasons += [f"workload:{e.detail}" for e in work]
    stable = False
    if peers is not None:
        shifted, eligible = peers
        if eligible < cfg.min_peer_subjects:
            reasons.append(f"insufficient_peers:{eligible}")
        elif shifted / eligible >= cfg.telemetry_share:
            if "source_wide_shift" not in tele:
                tele.append("source_wide_shift")
                reasons.append("telemetry:source_wide_shift")
            reasons.append(f"peers_shifted:{shifted}/{eligible}")
        else:
            stable = True
            reasons.append(f"peers_stable:{shifted}/{eligible}")
    if tele:
        return Hint.telemetry_change, tuple(reasons)
    if access:
        return Hint.access_change_context, tuple(reasons)
    if stable and not hole:
        return Hint.activity_change, tuple(reasons)
    if not reasons:
        reasons.append("no_context")
    return Hint.undetermined, tuple(reasons)


# ---- assembly ------------------------------------------------------------------------------------------------

def _count(days: list[date], start: date, end: date) -> int:
    return bisect_left(days, end) - bisect_left(days, start)


def detect(analysis: Analysis, inputs: ChangeInputs | None = None) -> ChangeResult:
    """Change points with context and hints, and the analysis records with context and hints attached."""
    cfg = analysis.config.changes
    if cfg is None:
        raise ValueError("analytics changes are not configured")
    inputs = inputs or ChangeInputs()
    series = _series(analysis, cfg)
    gaps = _gap_reasons(analysis.days)
    if analysis.days.is_empty():
        return ChangeResult((), (), ())
    first, last = analysis.days["day"].min(), analysis.days["day"].max()
    subjects = analysis.days["subject_ref"].unique().to_list()
    pad = cfg.context_days * ONE
    context = (telemetry_context(analysis) + workload_context(inputs)
               + access_context(subjects, day_start(first) - pad, day_start(last + ONE) + pad, inputs))

    raw = []  # (series, k, lo, hi)
    for s in series:
        ks = _splits(cfg, s.days, s.xs)
        bounds = [0, *ks, len(s.xs)]
        raw += [(s, k, bounds[i], bounds[i + 2]) for i, k in enumerate(ks)]

    by_group: dict[tuple, list[_Series]] = defaultdict(list)
    for s in series:
        by_group[(s.source_id, s.feature, s.key)].append(s)
    shifted: dict[tuple, set[tuple[str, int]]] = defaultdict(set)
    for s, k, lo, hi in raw:
        sign = 1 if statistics.median(s.xs[k:hi]) > statistics.median(s.xs[lo:k]) else -1
        shifted[(s.source_id, s.feature, s.key, s.days[k])].add((s.subject_ref, sign))

    wide: list[ContextEntry] = []
    points = []
    for s, k, lo, hi in raw:
        day = s.days[k]
        b_start, a_end = s.days[lo], s.days[hi - 1] + ONE
        sign = 1 if statistics.median(s.xs[k:hi]) > statistics.median(s.xs[lo:k]) else -1
        eligible = [p for p in by_group[(s.source_id, s.feature, s.key)]
                    if _count(p.days, b_start, day) >= cfg.min_support
                    and _count(p.days, day, a_end) >= cfg.min_support]
        n_shift = sum((p.subject_ref, sign) in shifted[(s.source_id, s.feature, s.key, day)] for p in eligible)
        own: list[ContextEntry] = []
        if len(eligible) >= cfg.min_peer_subjects and n_shift / len(eligible) >= cfg.telemetry_share:
            label = s.feature + (f"[{s.key}]" if s.key else "")
            own.append(ContextEntry(kind=ContextKind.telemetry_change, type="source_wide_shift", at=day_start(day),
                                    source_id=s.source_id, detail=f"{label}: {n_shift}/{len(eligible)} subjects",
                                    authority=JOB))
        wide += own
        values = dict(zip(s.days, s.xs, strict=True))
        reasons = gaps.get((s.source_id, s.subject_ref), {}) | s.excluded
        before = window(b_start, s.days[k - 1] + ONE, values, reasons)
        after = window(day, a_end, values, reasons)
        diff, eff = effect(before, after)
        gap_between = [GapDay(day=d, reason=reasons.get(d, "no_record"))
                       for d in (s.days[k - 1] + i * ONE for i in range(1, (day - s.days[k - 1]).days))]
        between = sum(1 for g in gap_between if not g.reason.startswith("calendar:"))
        labels = []
        if before.mad == 0 and after.mad == 0:
            labels.append("flat_windows")
        if between:
            labels.append("spans_gap")
        hole = between > cfg.max_bridge_gap_days
        if hole:
            labels.append("coverage_hole")
        if any(not g.reason.startswith("calendar:") for g in (*before.gaps, *after.gaps)):
            labels.append("gaps_in_windows")
        if any(b_start <= d < a_end and r.startswith("calendar:") for d, r in s.excluded.items()):
            labels.append("calendar_excluded")
        ctx = tuple(sorted({*near(context, s.source_id, s.subject_ref, day, cfg.context_days), *own},
                           key=_order))
        why_labels = [f"label:{lab}" for lab in labels if lab in ("spans_gap", "coverage_hole")]
        h, why = hint(ctx, (n_shift, len(eligible)), cfg, why_labels, hole)
        points.append(ChangePoint(source_id=s.source_id, subject_ref=s.subject_ref, feature=s.feature, key=s.key,
                                  unit=s.unit, day=day, method=METHOD, before=before, after=after, abs_change=diff,
                                  effect=eff, gap_days_between=between, between=tuple(gap_between),
                                  support_labels=tuple(labels), context=ctx,
                                  classification_hint=h, hint_reasons=why))
    context_all = tuple(sorted(set(context) | set(wide), key=_order))
    return ChangeResult(tuple(points), context_all, annotate(analysis, context_all, cfg))


def annotate(analysis: Analysis, context: Sequence[ContextEntry], cfg: ChangeConfig) -> tuple[Deviation, ...]:
    """Analysis records with nearby context and a hint. Deviations see telemetry only up to their day."""
    records = analysis.records()
    notable: dict[tuple, list[tuple[str, int]]] = defaultdict(list)
    scored: dict[tuple, int] = defaultdict(int)
    for r in records:
        if r.label is Label.scored:
            g = (r.source_ids[0], r.feature, r.key, r.period.start)
            scored[g] += 1
            if abs(r.robust_z) >= cfg.min_effect:
                notable[g].append((r.subject_ref, 1 if r.robust_z > 0 else -1))
    out = []
    for r in records:
        day = r.period.start.date()
        ctx = near(context, r.source_ids[0], r.subject_ref, day, cfg.context_days, telemetry_after=False)
        ctx = tuple(e for e in ctx if e.type != "source_wide_shift" or e.at.date() == day)
        if r.label is Label.scored and abs(r.robust_z) >= cfg.min_effect:
            g = (r.source_ids[0], r.feature, r.key, r.period.start)
            sign = 1 if r.robust_z > 0 else -1
            peers = (sum(1 for _, sg in notable[g] if sg == sign), scored[g])
            h, why = hint(ctx, peers, cfg)
        else:
            h, why = hint(ctx, None, cfg, [f"not_notable:{r.label.value}"])  # never activity_change
        out.append(r.model_copy(update={"context": ctx, "classification_hint": h, "hint_reasons": why}))
    return tuple(out)


def compare(records: Sequence[Deviation], anchor: date, before_days: int, after_days: int,
            context: Sequence[ContextEntry] = ()) -> BeforeAfter:
    """Before [anchor - before_days, anchor) vs after [anchor, anchor + after_days) for ONE series (the stored or
    in-job records of one source x subject x feature x key). Gap and unavailable days are listed, never filled."""
    if not records:
        raise ValueError("no records for this series")
    keys = {(r.source_ids[0], r.subject_ref, r.feature, r.key) for r in records if r.label is not Label.excluded_gap}
    if len(keys) > 1:
        raise ValueError("records of more than one series")
    first = next(r for r in records if r.label is not Label.excluded_gap) if keys else records[0]
    values: dict[date, float] = {}
    gaps: dict[date, str] = {}
    for r in records:
        d = r.period.start.date()
        cmp = r.baseline.comparator if r.baseline else None
        if cmp and cmp.startswith("calendar:"):
            gaps[d] = cmp  # site-calendar days are not compared with ordinary days
        elif r.value is not None and r.label is not Label.excluded_gap:
            values[d] = r.value
        else:
            gaps[d] = r.reason or r.label.value
    before = window(anchor - before_days * ONE, anchor, values, gaps)
    after = window(anchor, anchor + after_days * ONE, values, gaps)
    diff, eff = effect(before, after)
    lo, hi = day_start(anchor - before_days * ONE), day_start(anchor + after_days * ONE)
    ctx = tuple(sorted((e for e in context if e.at < hi and (e.until or e.at + timedelta(microseconds=1)) > lo
                        and e.source_id in (None, first.source_ids[0]) and e.subject_ref in (None, first.subject_ref)),
                       key=_order))
    return BeforeAfter(source_id=first.source_ids[0], subject_ref=first.subject_ref, feature=first.feature,
                       key=first.key if keys else None, anchor=anchor, before=before, after=after, abs_change=diff,
                       effect=eff, comparator=COMPARE_COMPARATOR, context=ctx)
