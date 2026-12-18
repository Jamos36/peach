"""06A records: analysis configuration, per-day feature values, baselines and deviations.

Every deviation is one feature of one source x subject x UTC day. There is no person-level aggregate score: a
robust z is one feature's distance from that account's own comparable history, nothing more.
"""

from datetime import date
from enum import StrEnum
from typing import Literal

from pydantic import Field, NonNegativeInt, PositiveFloat, PositiveInt, field_validator, model_validator

from argus.contracts import Comparison, Contract, Interval, UtcDatetime

UNCLASSIFIED = "unclassified"


def normalize_application(name: str | None) -> str | None:
    """Executable base name, lowercased (path and surrounding spaces dropped). Empty -> None (not recorded)."""
    if name is None:
        return None
    base = name.replace("\\", "/").rsplit("/", 1)[-1].strip().lower()
    return base or None


class SeasonalCalendar(Contract):
    """Site-supplied calendar (06B). Nothing is invented: only the dates and month days listed here are labeled.

    dates:   label -> UTC days (e.g. the site's holiday list)
    monthly: label -> days of the month, 1..31, or -1..-7 counted from the month's end (-1 = last day)
    A labeled day is compared only with prior days of the same label; unlabeled days never use labeled days.
    Labels are matched in name order, dates before monthly; the first match wins.
    """

    version: str = Field(min_length=1)  # label of the approved calendar, shown with results
    authority: str = Field(min_length=1)  # reference to the site calendar export, not a person
    dates: dict[str, tuple[date, ...]] = Field(default_factory=dict)
    monthly: dict[str, tuple[int, ...]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check(self):
        for label in [*self.dates, *self.monthly]:
            if not label:
                raise ValueError("empty calendar label")
        for days in self.monthly.values():
            if any(not (1 <= d <= 31 or -7 <= d <= -1) for d in days):
                raise ValueError("monthly days must be 1..31 or -1..-7")
        return self


class ChangeConfig(Contract):
    """Change points, before/after windows and context (06B). Site configuration with no defaults (P-007).

    A split of a covered-day series is reported when both sides have >= min_support values spanning
    >= min_segment_days days, |after median - before median| >= min_abs_change, and the robust effect
    0.6745 * (after median - before median) / sqrt((MAD_b^2 + MAD_a^2) / 2) is >= min_effect in size (when both
    MADs are 0 the effect is undefined and the absolute change alone decides; labeled flat_windows).
    """

    min_segment_days: PositiveInt  # calendar days each side must span (first..last value day, inclusive)
    min_support: PositiveInt  # covered values each side must have
    min_abs_change: PositiveFloat
    min_effect: PositiveFloat
    max_change_points: PositiveInt  # per series
    max_bridge_gap_days: NonNegativeInt  # more gap days than this between the windows -> coverage_hole label
    context_days: NonNegativeInt  # access/workload records within +-N days are shown beside the result
    min_peer_subjects: PositiveInt  # subjects of the source with data on both sides before peers are compared
    telemetry_share: float = Field(gt=0, le=1)  # share of those subjects shifting the same day -> telemetry
    features: tuple["Feature", ...] | None = None  # None = every feature


# Organizational attributes that must never select peers (06C): peers come from observed behavior only.
HR_ATTRIBUTES = frozenset({
    "job_title", "title", "job", "position", "role", "roles", "department", "dept", "division", "team", "unit",
    "org_unit", "organization", "manager", "grade", "level", "job_family", "job_code", "cost_center", "location",
    "employment_type",
})


class CohortConfig(Contract):
    """Optional behavior-derived peer context (06C). Site configuration with no defaults (P-007).

    Peers are other subjects of the same run and source, never fetched for the purpose. A subject's profile is,
    per profile feature (and key), the median of its covered-day values when it has >= min_covered_days of them;
    each profile feature is scaled robustly across the run's profiled subjects (median/MAD; MAD 0 -> dropped).
    Distance = mean |scaled difference| over the features both subjects have (>= min_shared_features).
    The peer set is the k nearest subjects with distance <= max_distance (ties by subject id). Offered only when
    the source has >= min_subjects profiled subjects (the subject included). There are deliberately no
    organizational inputs (job title, department, role, ...): they are rejected, not ignored.
    """

    min_subjects: int = Field(ge=2)
    min_covered_days: PositiveInt
    min_shared_features: PositiveInt
    k: PositiveInt
    max_distance: PositiveFloat
    min_peer_support: PositiveInt  # covered peers on the day before a peer z is reported

    @model_validator(mode="before")
    @classmethod
    def _no_hr(cls, data):
        if isinstance(data, dict) and (bad := sorted(HR_ATTRIBUTES & {str(k).lower() for k in data})):
            raise ValueError(f"organizational attributes are not peer inputs: {', '.join(bad)}")
        return data


class AnalyticsConfig(Contract):
    """Site configuration (P-007: no production defaults; tests set explicit values).

    command_families is the approved family -> executable names mapping. Names are matched on the normalized
    executable base name; anything not listed is "unclassified". The mapping carries no security judgment.
    """

    lookback_days: PositiveInt  # comparison period: the lookback_days UTC days before the target day
    min_support: PositiveInt  # comparable covered days needed before a robust z is reported
    comparison: Literal["same_weekday", "all_days"] = "same_weekday"
    command_families: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    command_families_version: str | None = None  # label of the approved mapping, shown with results
    calendar: SeasonalCalendar | None = None  # 06B optional site calendar for baselines and change points
    changes: ChangeConfig | None = None  # 06B change points and context; None = not run
    cohorts: CohortConfig | None = None  # 06C optional peer context; None = not offered

    @model_validator(mode="before")
    @classmethod
    def _no_hr(cls, data):
        if isinstance(data, dict) and (bad := sorted(HR_ATTRIBUTES & {str(k).lower() for k in data})):
            raise ValueError(f"organizational attributes are not analytics inputs: {', '.join(bad)}")
        return data

    @field_validator("command_families")
    @classmethod
    def _families(cls, v: dict[str, tuple[str, ...]]) -> dict[str, tuple[str, ...]]:
        seen: dict[str, str] = {}
        for family, names in v.items():
            if not family or family == UNCLASSIFIED:
                raise ValueError(f"family name {family!r} is reserved or empty")
            for name in names:
                n = normalize_application(name)
                if n is None:
                    raise ValueError("empty executable name in command_families")
                if seen.setdefault(n, family) != family:
                    raise ValueError(f"executable {n!r} is mapped to more than one family")
        return v

    def family_lookup(self) -> dict[str, str]:
        return {normalize_application(n): f for f, names in self.command_families.items() for n in names}

    @property
    def method(self) -> str:
        return f"median_mad_{self.comparison}"


class Feature(StrEnum):
    events = "events"  # accepted events on the day
    unique_resources = "unique_resources"  # distinct non-null resources (single detailed window only)
    action_rate = "action_rate"  # key = action: events with that action / events
    distinct_applications = "distinct_applications"  # distinct normalized process names
    new_applications = "new_applications"  # process names absent from the prior covered days in the lookback
    command_family_events = "command_family_events"  # key = family: events whose process maps to it


class Label(StrEnum):
    scored = "scored"  # robust z reported (support >= min_support, MAD > 0)
    flat_baseline = "flat_baseline"  # MAD == 0: absolute change only
    limited_support = "limited_support"  # 0 < comparable days < min_support: absolute change only
    cold_start = "cold_start"  # no comparable prior covered day
    excluded_gap = "excluded_gap"  # the day was not fully examined: no value, never zero
    unavailable = "unavailable"  # examined, but this feature cannot be measured from what the source gave


class Baseline(Contract):
    method: str
    period: Interval  # comparison period [day - lookback_days, day): never the target day or later
    comparable_days: tuple[date, ...]  # covered prior days actually used
    support: NonNegativeInt
    median: float | None
    mad: float | None
    comparator: str | None = None  # same_weekday | all_days | calendar:<label> (06B)
    calendar_version: str | None = None


class Deviation(Contract):
    source_ids: tuple[str, ...]
    subject_ref: str
    period: Interval  # the target UTC day
    feature: Feature
    key: str | None = None  # action or command family for keyed features
    unit: str | None = None
    numerator: int | None = None
    denominator: int | None = None
    value: float | None = None
    baseline: Baseline | None = None
    robust_z: float | None = None
    abs_change: float | None = None
    label: Label
    reason: str | None = None  # gap or unavailability reason code
    note: str | None = None  # e.g. prior gap days that limit "new" (history_gap_days=N)
    context: tuple["ContextEntry", ...] = ()  # 06B: shown beside the value, never subtracted from it
    classification_hint: "Hint | None" = None  # 06B: a hint with reasons, never a verdict
    hint_reasons: tuple[str, ...] = ()

    def comparison(self) -> Comparison | None:
        """The finding-contract comparison (baseline period vs the target day), for 08A findings."""
        if self.baseline is None:
            return None
        return Comparison(method=self.baseline.method, baseline=self.baseline.period, comparator=self.period,
                          description=f"{self.feature.value} vs {self.baseline.support} comparable covered days")


# ---- 06B: context, change points and before/after windows --------------------------------------------------

class Hint(StrEnum):
    activity_change = "activity_change"  # peers of the source did not shift, telemetry stable, no context
    telemetry_change = "telemetry_change"  # onboarding, coverage/mapping/snapshot change or a source-wide shift
    access_change_context = "access_change_context"  # a documented access change near the day
    undetermined = "undetermined"


class ContextKind(StrEnum):
    access_change = "access_change"
    telemetry_change = "telemetry_change"
    workload = "workload"


class ContextEntry(Contract):
    """A dated record shown beside a deviation, change point or comparison. Nothing is subtracted."""

    kind: ContextKind
    type: str  # granted | revoked | source_first_covered | coverage_resumed | mapping_version_change |
    #            examined_by_change | snapshot_changed | source_wide_shift | workload_period
    at: UtcDatetime  # effective date (start)
    until: UtcDatetime | None = None  # workload periods: end
    source_id: str | None = None  # telemetry: the source; None for access and site-wide workload
    subject_ref: str | None = None  # access / subject workload; None for source- or site-wide
    detail: str | None = None  # group/kind, grant target, "old -> new", label
    authority: str  # the export/view asserting it, or "job_coverage" for what this job observed


class WorkloadRecord(Contract):
    """Site-supplied workload or project calendar period (optional). subject_ref None = site-wide."""

    label: str = Field(min_length=1)
    effective_from: UtcDatetime
    effective_to: UtcDatetime | None = None
    subject_ref: str | None = None
    authority: str = Field(min_length=1)


class GapDay(Contract):
    day: date
    reason: str  # gap reason code, "calendar:<label>" (excluded by the calendar) or no_record


class WindowStats(Contract):
    period: Interval  # UTC days [start, end)
    n: NonNegativeInt  # values used
    median: float | None
    mad: float | None
    days: tuple[date, ...]  # the days whose values were used (inspectable)
    values: tuple[float, ...]  # their values, in day order
    gaps: tuple[GapDay, ...]  # days of the window without a used value, with the reason
    covered_share: float  # n / days in the window


class ChangePoint(Contract):
    """The level of one feature series shifts at `day` (first day of the after window). Retrospective: both
    windows are used, so this is not a baseline label (deviations never look ahead)."""

    source_id: str
    subject_ref: str
    feature: Feature
    key: str | None = None
    unit: str | None = None
    day: date
    method: str
    before: WindowStats
    after: WindowStats
    abs_change: float
    effect: float | None  # robust effect size; None when both windows are flat
    gap_days_between: NonNegativeInt  # coverage gap days between the last before and first after value
    between: tuple[GapDay, ...] = ()  # every day between the two windows, with its reason (never bridged silently)
    support_labels: tuple[str, ...]  # flat_windows, spans_gap, coverage_hole, gaps_in_windows, calendar_excluded
    context: tuple[ContextEntry, ...] = ()
    classification_hint: Hint
    hint_reasons: tuple[str, ...]


class BeforeAfter(Contract):
    """Both windows around an anchor day: before = [anchor - before_days, anchor), after = [anchor,
    anchor + after_days). Values are the stored daily values; gap days are listed, never filled."""

    source_id: str
    subject_ref: str
    feature: Feature
    key: str | None = None
    anchor: date
    before: WindowStats
    after: WindowStats
    abs_change: float | None
    effect: float | None
    comparator: str  # which values were compared (e.g. "all covered days" or calendar exclusion)
    context: tuple[ContextEntry, ...] = ()


for _m in (ChangeConfig, AnalyticsConfig, Deviation):
    _m.model_rebuild()
