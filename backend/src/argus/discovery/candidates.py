"""Candidate review periods (08A) from a job's stored deviations and change points.

A deviating day is one subject x source x feature x UTC day whose stored deviation is
  - scored with |robust z| >= min_robust_z, or
  - flat_baseline / limited_support with |abs change| >= min_abs_change[feature] (features not listed never
    qualify by absolute change: units differ per feature).
Deviating days and change-point days of one subject at most `join_gap_days` quiet days apart form one window.

Each window carries its components separately; there is no combined score and nothing about the person:
  magnitude      largest |robust z| (and the signal that set it); largest absolute change of unscored signals
  persistence    deviating days, calendar span, longest run of consecutive deviating days
  corroboration  independent source lineages (a source declaring `derived_from` shares its upstream's lineage),
                 sources, features and change points inside the window
  coverage       gap days (excluded_gap) of the subject inside the window, with their reasons
Ordering (documented, lexicographic): more independent lineages, more deviating days, larger |robust z|
(windows without a robust z after those with one), more change points, fewer gap days, then earlier start and
subject id. Absolute changes are shown but never ordered across features.
"""

import hashlib
from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal

from pydantic import Field, NonNegativeInt, PositiveFloat, PositiveInt

from argus.analytics import ChangePoint, Deviation, Feature, Label
from argus.contracts import Comparison, Contract, Interval, Level
from argus.identity.frames import lineage_root
from argus.inference.scoped import SessionLimits

from .coverage import CoverageConfig


class ConsequentialPolicy(Contract):
    """Which findings ARGUS marks as consequential (challenge recommended), besides those an analyst challenged.
    Severity and evidence confidence are analyst-set levels; None disables that criterion."""

    alert_referenced: bool
    min_severity: Level | None
    min_evidence_confidence: Level | None


class ChallengeConfig(Contract):
    """08C site configuration (no defaults)."""

    session: SessionLimits | None  # None: no model challenge (deterministic verification still runs)
    context_days: NonNegativeInt  # days on each side of the finding period in the challenger's evidence scope
    deepen_max_days: NonNegativeInt  # largest extension per side a deeper-context request may ask for
    deepen_max_requests: NonNegativeInt  # deeper-context requests per finding
    consequential: ConsequentialPolicy


class DiscoveryConfig(Contract):
    """Site configuration (P-007: no defaults; tests set explicit values)."""

    min_robust_z: PositiveFloat
    min_abs_change: dict[Feature, PositiveFloat] = Field(default_factory=dict)  # empty: |z| only
    join_gap_days: NonNegativeInt
    max_candidates: PositiveInt
    review_top_k: NonNegativeInt  # candidates (by rank) a model may review; 0 = none
    review_context_days: NonNegativeInt  # days on each side of the window inside the model's evidence scope
    review: SessionLimits | None = None  # None: model review is not configured
    coverage: CoverageConfig | None = None  # 08B optional stages (exploration, sequences, custom stage list)
    challenge: ChallengeConfig | None = None  # 08C challenge and verification; None reports config_unset


class Signal(Contract):
    day: date
    source_id: str
    feature: Feature
    key: str | None = None
    label: Label
    value: float | None = None
    baseline_median: float | None = None
    support: int | None = None
    robust_z: float | None = None
    abs_change: float | None = None
    comparison: Comparison | None = None  # baseline period vs the day (finding contract form)


class ChangeMark(Contract):
    day: date
    source_id: str
    feature: Feature
    key: str | None = None
    abs_change: float
    effect: float | None
    hint: str


class Magnitude(Contract):
    robust_z: float | None  # signed value of the largest |robust z|
    z_signal: Signal | None
    abs_signal: Signal | None  # largest |abs change| among signals without a robust z


class Persistence(Contract):
    deviating_days: int
    span_days: int
    longest_run_days: int


class Corroboration(Contract):
    independent_sources: int
    lineages: tuple[str, ...]
    sources: tuple[str, ...]
    features: tuple[str, ...]  # feature or feature:key
    change_points: int


class GapMark(Contract):
    source_id: str
    day: date
    reason: str | None


class CoverageQuality(Contract):
    state: Literal["complete", "gaps"]
    gap_days: tuple[GapMark, ...]


class Candidate(Contract):
    candidate_id: str
    job_id: str
    rank: PositiveInt
    subject_ref: str
    period: Interval
    basis: Literal["isolated_deviation", "single_source", "corroborated"]
    isolated: bool
    magnitude: Magnitude
    persistence: Persistence
    corroboration: Corroboration
    coverage: CoverageQuality
    signals: tuple[Signal, ...]
    change_points: tuple[ChangeMark, ...] = ()


def _day(d: Deviation) -> date:
    return d.period.start.date()


def _start(d: date) -> datetime:
    return datetime.combine(d, time(), UTC)


def _qualifies(d: Deviation, cfg: DiscoveryConfig) -> bool:
    if d.label == Label.scored:
        return d.robust_z is not None and abs(d.robust_z) >= cfg.min_robust_z
    if d.label in (Label.flat_baseline, Label.limited_support):
        limit = cfg.min_abs_change.get(d.feature)
        return limit is not None and d.abs_change is not None and abs(d.abs_change) >= limit
    return False


def _signal(d: Deviation) -> Signal:
    b = d.baseline
    return Signal(day=_day(d), source_id=d.source_ids[0], feature=d.feature, key=d.key, label=d.label, value=d.value,
                  baseline_median=b.median if b else None, support=b.support if b else None, robust_z=d.robust_z,
                  abs_change=d.abs_change, comparison=d.comparison())


def _groups(days: Iterable[date], join_gap_days: int) -> list[tuple[date, date]]:
    out: list[list[date]] = []
    for d in sorted(set(days)):
        if out and (d - out[-1][1]).days - 1 <= join_gap_days:
            out[-1][1] = d
        else:
            out.append([d, d])
    return [(a, b) for a, b in out]


def _longest_run(days: Iterable[date]) -> int:
    best = run = 0
    prev = None
    for d in sorted(set(days)):
        run = run + 1 if prev is not None and (d - prev).days == 1 else 1
        best, prev = max(best, run), d
    return best


def candidate_id(job_id: str, subject_ref: str, period: Interval) -> str:
    raw = f"{job_id}|{subject_ref}|{period.start.isoformat()}|{period.end.isoformat()}"
    return "cand-" + hashlib.sha256(raw.encode()).hexdigest()[:16]


def _window(job_id: str, subject: str, lo: date, hi: date, signals: list[Signal], marks: list[ChangeMark],
            gaps: list[GapMark], derived_from: Mapping[str, str]) -> Candidate:
    period = Interval(start=_start(lo), end=_start(hi + timedelta(days=1)))
    sources = sorted({s.source_id for s in signals} | {m.source_id for m in marks})
    lineages = sorted({lineage_root(s, derived_from) for s in sources})
    scored = [s for s in signals if s.robust_z is not None]
    unscored = [s for s in signals if s.robust_z is None and s.abs_change is not None]
    z = max(scored, key=lambda s: abs(s.robust_z), default=None)
    days = {s.day for s in signals}
    persistence = Persistence(deviating_days=len(days), span_days=(hi - lo).days + 1,
                              longest_run_days=_longest_run(days))
    corroboration = Corroboration(
        independent_sources=len(lineages), lineages=tuple(lineages), sources=tuple(sources),
        features=tuple(sorted({s.feature.value + (f":{s.key}" if s.key else "") for s in signals})),
        change_points=len(marks))
    if len(lineages) > 1:
        basis = "corroborated"
    elif len(days) == 1 and not marks:
        basis = "isolated_deviation"
    else:
        basis = "single_source"
    return Candidate(
        candidate_id=candidate_id(job_id, subject, period), job_id=job_id, rank=1, subject_ref=subject, period=period,
        basis=basis, isolated=basis == "isolated_deviation",
        magnitude=Magnitude(robust_z=z.robust_z if z else None, z_signal=z,
                            abs_signal=max(unscored, key=lambda s: abs(s.abs_change), default=None)),
        persistence=persistence, corroboration=corroboration,
        coverage=CoverageQuality(state="gaps" if gaps else "complete", gap_days=tuple(gaps)),
        signals=tuple(sorted(signals, key=lambda s: (s.day, s.source_id, s.feature.value, s.key or ""))),
        change_points=tuple(sorted(marks, key=lambda m: (m.day, m.source_id, m.feature.value))))


def _order(c: Candidate) -> tuple:
    z = c.magnitude.robust_z
    return (-c.corroboration.independent_sources, -c.persistence.deviating_days, z is None, -abs(z or 0.0),
            -c.corroboration.change_points, len(c.coverage.gap_days), c.period.start, c.subject_ref)


def rank(job_id: str, deviations: Iterable[Deviation], change_points: Iterable[ChangePoint], cfg: DiscoveryConfig,
         *, derived_from: Mapping[str, str]) -> tuple[Candidate, ...]:
    """Ranked candidate windows (at most cfg.max_candidates). An empty tuple is a valid result."""
    out = windows(job_id, deviations, change_points, cfg, derived_from=derived_from)
    return tuple(c.model_copy(update={"rank": i}) for i, c in enumerate(out[:cfg.max_candidates], 1))


def windows(job_id: str, deviations: Iterable[Deviation], change_points: Iterable[ChangePoint], cfg: DiscoveryConfig,
            *, derived_from: Mapping[str, str]) -> list[Candidate]:
    """Every candidate window in rank order, before the max_candidates bound (ranks not yet assigned)."""
    signals: dict[str, list[Signal]] = defaultdict(list)
    gaps: dict[str, set[tuple[str, date, str | None]]] = defaultdict(set)
    for d in deviations:
        if d.label == Label.excluded_gap:
            gaps[d.subject_ref].add((d.source_ids[0], _day(d), d.reason))
        elif _qualifies(d, cfg):
            signals[d.subject_ref].append(_signal(d))
    marks: dict[str, list[ChangeMark]] = defaultdict(list)
    for p in change_points:
        marks[p.subject_ref].append(ChangeMark(day=p.day, source_id=p.source_id, feature=p.feature, key=p.key,
                                               abs_change=p.abs_change, effect=p.effect,
                                               hint=p.classification_hint.value))
    out = []
    for subject in sorted(signals.keys() | marks.keys()):
        days = [s.day for s in signals[subject]] + [m.day for m in marks[subject]]
        for lo, hi in _groups(days, cfg.join_gap_days):
            inside = [s for s in signals[subject] if lo <= s.day <= hi]
            cps = [m for m in marks[subject] if lo <= m.day <= hi]
            gap = sorted((GapMark(source_id=s, day=d, reason=r) for s, d, r in gaps[subject] if lo <= d <= hi),
                         key=lambda g: (g.day, g.source_id, g.reason or ""))
            out.append(_window(job_id, subject, lo, hi, inside, cps, gap, derived_from))
    out.sort(key=_order)
    return out
