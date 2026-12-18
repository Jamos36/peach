"""Rolling per-account baselines and deviations (06A).

For each feature value on day d: the comparable days are the covered days of the same source, subject, feature
and key in [d - lookback_days, d) with a value (and the same weekday for "same_weekday"). The target day and
later days are never used (no look-ahead); gap days are never values, so they are excluded from both sides.

    support == 0                -> cold_start       (no z; no absolute change)
    support < min_support       -> limited_support  (absolute change vs the median only)
    MAD == 0                    -> flat_baseline    (absolute change only)
    otherwise                   -> scored           robust_z = 0.6745 * (value - median) / MAD
A z that is not finite is never reported. Values are finite counts and ratios, so medians and MADs are too.

Seasonality (06B): the comparator is the weekday profile ("same_weekday") or all days, and with a site calendar
a labeled day (holiday, month-end, ...) is compared only with prior days of the same label while unlabeled days
never use labeled ones. The comparator used is reported on each baseline.
"""

import math
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta

import polars as pl

from argus.contracts import Interval
from argus.pipeline import Features

from .daily import DAY, daily_values, day_coverage, source_days
from .records import AnalyticsConfig, Baseline, Deviation, Feature, Label, SeasonalCalendar

Z_SCALE = 0.6745
_SERIES = ["source_id", "subject_ref", "feature", "key"]


def season(calendar: SeasonalCalendar | None, day: pl.Expr | None = None) -> pl.Expr:
    """Calendar label of each day (null when unlabeled or no calendar)."""
    day = pl.col("day") if day is None else day
    out = None
    rules = [(label, day.is_in(list(dates))) for label, dates in sorted((calendar.dates if calendar else {}).items())]
    for label, days in sorted((calendar.monthly if calendar else {}).items()):
        from_end = day.dt.month_end().dt.day() - day.dt.day() + 1
        pos, neg = [d for d in days if d > 0], [-d for d in days if d < 0]
        rules.append((label, day.dt.day().is_in(pos) | from_end.is_in(neg)))
    for label, cond in rules:
        out = (pl.when(cond) if out is None else out.when(cond)).then(pl.lit(label))
    return pl.lit(None, pl.String()) if out is None else out.otherwise(pl.lit(None, pl.String()))


def comparator(config: AnalyticsConfig) -> pl.Expr:
    """The comparator of each day: calendar:<label>, else the configured comparison."""
    return (pl.when(pl.col("season").is_not_null()).then(pl.concat_str(pl.lit("calendar:"), pl.col("season")))
            .otherwise(pl.lit(config.comparison)))


def baselines(values: pl.DataFrame, config: AnalyticsConfig) -> pl.DataFrame:
    """values + season, comparator, support, median, mad, comparable_days (null/0 for rows without a value)."""
    c = pl.col
    values = values.with_columns(season=season(config.calendar)).with_columns(comparator=comparator(config))
    weekday = c("day").dt.weekday().cast(pl.String) if config.comparison == "same_weekday" else pl.lit("all")
    group = pl.when(c("season").is_not_null()).then(pl.concat_str(pl.lit("cal:"), c("season"))).otherwise(weekday)
    valid = values.filter(c("value").is_not_null()).with_columns(_cmp=group).sort([*_SERIES, "_cmp", "day"],
                                                                                    nulls_last=True)
    roll = (valid.rolling(index_column="day", period=f"{config.lookback_days}d", closed="left",
                          group_by=[*_SERIES, "_cmp"])
            .agg(support=pl.len().cast(pl.Int64), median=c("value").median(),
                 mad=(c("value") - c("value").median()).abs().median(), comparable_days=c("day"))
            .drop("_cmp"))
    return (values.join(roll, on=[*_SERIES, "day"], how="left", nulls_equal=True)
            .with_columns(support=c("support").fill_null(0)))


def deviations(scored: pl.DataFrame, days: pl.DataFrame, config: AnalyticsConfig) -> pl.DataFrame:
    """Label each value; append one excluded_gap row per feature for every gap day."""
    c = pl.col
    has = c("value").is_not_null()
    label = (pl.when(~has & (c("reason") == "cold_start")).then(pl.lit(Label.cold_start.value))
             .when(~has).then(pl.lit(Label.unavailable.value))
             .when(c("support") == 0).then(pl.lit(Label.cold_start.value))
             .when(c("support") < config.min_support).then(pl.lit(Label.limited_support.value))
             .when(c("mad") == 0).then(pl.lit(Label.flat_baseline.value))
             .otherwise(pl.lit(Label.scored.value)))
    out = scored.with_columns(label=label).with_columns(
        abs_change=pl.when(has & (c("support") > 0)).then(c("value") - c("median")),
        robust_z=pl.when(c("label") == Label.scored.value).then(Z_SCALE * (c("value") - c("median")) / c("mad")))
    # never report a non-finite z (cannot arise from finite values and MAD > 0; guarded regardless)
    bad = c("robust_z").is_not_null() & ~c("robust_z").is_finite()
    out = out.with_columns(label=pl.when(bad).then(pl.lit(Label.flat_baseline.value)).otherwise(c("label")),
                           robust_z=pl.when(bad).then(None).otherwise(c("robust_z")))
    gaps = (days.filter(~c("covered")).select("source_id", "subject_ref", "day", "reason")
            .join(pl.DataFrame({"feature": [f.value for f in Feature]}), how="cross")
            .with_columns(label=pl.lit(Label.excluded_gap.value)))
    return pl.concat([out, gaps], how="diagonal_relaxed").sort(["source_id", "subject_ref", "day", "feature", "key"],
                                                               nulls_last=True)


@dataclass(frozen=True)
class Analysis:
    """Temporary results inside the job: frames for downstream work, records for display and storage."""

    config: AnalyticsConfig
    days: pl.DataFrame  # per source x subject x day coverage (daily.DAYS)
    values: pl.DataFrame  # feature values (daily.VALUES)
    deviations: pl.DataFrame  # values + baseline columns + label, plus excluded_gap rows
    sources: pl.DataFrame  # per source x day telemetry state (daily.SOURCE_DAYS), for 06B context

    def records(self) -> tuple[Deviation, ...]:
        return tuple(_record(r, self.config) for r in self.deviations.iter_rows(named=True))


def analyze_features(features: Features, config: AnalyticsConfig, interval: Interval | None = None) -> Analysis:
    """Daily features, baselines and deviations for every source x subject in `features`."""
    days = day_coverage(features, interval)
    values = daily_values(features, config, days)
    return Analysis(config, days, values, deviations(baselines(values, config), days, config),
                    source_days(features, days))


def _finite(x: float | None) -> float | None:
    return x if x is not None and math.isfinite(x) else None


def _record(r: dict, config: AnalyticsConfig) -> Deviation:
    start = datetime.combine(r["day"], time(), UTC)
    baseline = None
    if r["label"] not in (Label.excluded_gap, Label.unavailable) and r.get("value") is not None:
        baseline = Baseline(method=config.method,
                            period=Interval(start=start - timedelta(days=config.lookback_days), end=start),
                            comparable_days=tuple(r["comparable_days"] or ()), support=r["support"],
                            median=_finite(r["median"]), mad=_finite(r["mad"]), comparator=r.get("comparator"),
                            calendar_version=config.calendar.version if config.calendar else None)
    return Deviation(source_ids=(r["source_id"],), subject_ref=r["subject_ref"],
                     period=Interval(start=start, end=start + DAY), feature=r["feature"], key=r.get("key"),
                     unit=r.get("unit"), numerator=r.get("numerator"), denominator=r.get("denominator"),
                     value=_finite(r.get("value")), baseline=baseline, robust_z=_finite(r.get("robust_z")),
                     abs_change=_finite(r.get("abs_change")), label=r["label"], reason=r.get("reason"),
                     note=r.get("note"))
