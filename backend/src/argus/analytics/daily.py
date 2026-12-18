"""Daily per-account feature values from the pipeline's job features (06A; every committed window of every attempt,
21A-D1). Vectorized Polars.

A day (source x subject x UTC day) is covered only when every window of it was `examined` and the examined
windows add up to the whole day. Anything else is a gap with a reason and gets no value, never zero:
not_processed (no window committed or attempted), features_expired (a committed window whose features are gone:
committed before durable window features existed, or purged), partial_day (plan boundary), overlapping_windows,
or the worst window's coverage "state:reason".

Per covered day (unit in brackets):
    events                  events / 1 day
    unique_resources        distinct resources / 1 day; only for one detailed window (distinct counts do not
                            add across split windows; aggregate counts carry none)
    action_rate[action]     events with that action / events; detailed scans only; 0 events -> unavailable.
                            The key is the categorical action (`argus.inference.redact.category`): record text
                            that is not a vocabulary token counts under `other` (D-019)
    distinct_applications   distinct applications (normalized process names, keyed digests in job features) / 1 day;
                            detailed scans only
    new_applications        names absent from every covered detailed day in [day - lookback, day) / 1 day;
                            no such prior day -> cold_start; prior gap days are noted
    command_family_events[family]   events whose process maps to the family / 1 day; detailed scans only
Keyed features are zero-filled over the covered detailed days of the same source and subject.
"""

from datetime import date, datetime, timedelta

import polars as pl

from argus.contracts import CoverageState, Interval
from argus.inference.redact import category
from argus.pipeline import Features

from .records import UNCLASSIFIED, AnalyticsConfig, Feature

DAY = timedelta(days=1)
_SERIES = ["source_id", "subject_ref"]
_DAY_KEY = [*_SERIES, "day"]
VALUES = {
    "source_id": pl.String(), "subject_ref": pl.String(), "day": pl.Date(), "feature": pl.String(),
    "key": pl.String(), "unit": pl.String(), "numerator": pl.Int64(), "denominator": pl.Int64(),
    "value": pl.Float64(), "reason": pl.String(), "note": pl.String(),
}
DAYS = {
    "source_id": pl.String(), "subject_ref": pl.String(), "day": pl.Date(), "covered": pl.Boolean(),
    "detailed": pl.Boolean(), "reason": pl.String(), "events": pl.Int64(), "unique_resources": pl.Int64(),
    "n_windows": pl.Int64(),
}


def _days_in(interval: Interval) -> list[date]:
    first, last = interval.start.date(), (interval.end - timedelta(microseconds=1)).date()
    return [first + timedelta(days=i) for i in range((last - first).days + 1)]


def day_coverage(features: Features, interval: Interval | None = None) -> pl.DataFrame:
    """One row per source x subject x UTC day (DAYS schema). With `interval`, every day of it for every subject
    seen per source; days without windows are gaps."""
    sd = features.subject_days.with_columns(
        day=pl.col("window_start").dt.date(), dur=pl.col("window_end") - pl.col("window_start"),
        ok=pl.col("coverage_state") == CoverageState.examined.value)
    g = sd.sort("window_start").group_by(_DAY_KEY).agg(
        all_ok=pl.col("ok").all(), covered_time=pl.col("dur").sum(), n_windows=pl.len().cast(pl.Int64),
        detailed=(pl.col("examined_by") == "detailed").all(),
        events=pl.col("events").cast(pl.Int64).sum(),
        unique_resources=pl.col("unique_resources").cast(pl.Int64).first(),
        bad_state=pl.col("coverage_state").filter(~pl.col("ok")).first(),
        bad_reason=pl.col("coverage_reason").filter(~pl.col("ok")).first())
    if interval is not None:
        subjects = sd.select(_SERIES).unique()
        grid = subjects.join(pl.DataFrame({"day": _days_in(interval)}, schema={"day": pl.Date()}), how="cross")
        g = grid.join(g, on=_DAY_KEY, how="left")
    expired = pl.DataFrame([(s, datetime.fromisoformat(w).date()) for s, w in features.expired_windows],
                           schema={"source_id": pl.String(), "day": pl.Date()}, orient="row").unique()
    g = g.join(expired.with_columns(expired=pl.lit(True)), on=["source_id", "day"], how="left")
    c = pl.col
    reason = (pl.when(c("n_windows").is_null() & c("expired").is_not_null()).then(pl.lit("features_expired"))
              .when(c("n_windows").is_null()).then(pl.lit("not_processed"))
              .when(~c("all_ok")).then(pl.concat_str(c("bad_state"), pl.lit(":"), c("bad_reason").fill_null("")))
              .when(c("expired").is_not_null()).then(pl.lit("features_expired"))
              .when(c("covered_time") < pl.duration(days=1)).then(pl.lit("partial_day"))
              .when(c("covered_time") > pl.duration(days=1)).then(pl.lit("overlapping_windows"))
              .otherwise(None))
    out = g.with_columns(reason=reason.str.strip_suffix(":")).with_columns(covered=c("reason").is_null())
    return (out.with_columns(
        detailed=c("covered") & c("detailed"),
        events=pl.when(c("covered")).then(c("events")),
        unique_resources=pl.when(c("covered") & c("detailed") & (c("n_windows") == 1)).then(c("unique_resources")))
        .select([c(k).cast(t) for k, t in DAYS.items()]).sort(_DAY_KEY))


def _values(df: pl.DataFrame, feature: Feature, unit: str, **cols: pl.Expr) -> pl.DataFrame:
    base = {"feature": pl.lit(feature.value), "unit": pl.lit(unit), "key": pl.lit(None, pl.String()),
            "denominator": pl.lit(1), "reason": pl.lit(None, pl.String()), "note": pl.lit(None, pl.String())}
    out = df.with_columns(**(base | cols))
    if "value" not in cols:
        out = out.with_columns(value=pl.col("numerator").cast(pl.Float64) / pl.col("denominator"))
    return out.select([pl.col(k).cast(t) for k, t in VALUES.items()])


def _keyed(counts: pl.DataFrame, detailed: pl.DataFrame) -> pl.DataFrame:
    """counts (source, subject, day, key, n) restricted to covered detailed days and zero-filled over them."""
    counts = counts.join(detailed.select(_DAY_KEY), on=_DAY_KEY, how="semi")
    keys = counts.select([*_SERIES, "key"]).unique()
    return (keys.join(detailed.select(*_DAY_KEY, "events"), on=_SERIES)
            .join(counts, on=[*_DAY_KEY, "key"], how="left").with_columns(pl.col("n").fill_null(0)))


def daily_values(features: Features, config: AnalyticsConfig, days: pl.DataFrame) -> pl.DataFrame:
    """Feature values (VALUES schema) for the covered days of `days` (from day_coverage)."""
    c = pl.col
    covered = days.filter(c("covered"))
    detailed = covered.filter(c("detailed"))
    parts = [
        _values(covered, Feature.events, "events/day", numerator=c("events")),
        _values(covered, Feature.unique_resources, "resources/day", numerator=c("unique_resources"),
                reason=pl.when(c("unique_resources").is_null()).then(
                    pl.when(c("detailed")).then(pl.lit("split_day")).otherwise(pl.lit("not_measured")))),
    ]
    actions = features.action_days.filter(c("action").is_not_null())
    keys = {v: category(v) for v in actions.get_column("action").unique().to_list()}
    actions = (actions.with_columns(c("action").replace_strict(keys, return_dtype=pl.String()))
               .filter(c("action").is_not_null())
               .with_columns(day=c("window_start").dt.date())
               .group_by(*_DAY_KEY, c("action").alias("key")).agg(n=c("events").cast(pl.Int64).sum()))
    a = _keyed(actions, detailed)
    parts.append(_values(a, Feature.action_rate, "events with action/events", key=c("key"), numerator=c("n"),
                         denominator=c("events"),
                         value=pl.when(c("events") > 0).then(c("n").cast(pl.Float64) / c("events")),
                         reason=pl.when(c("events") == 0).then(pl.lit("zero_denominator"))))

    apps = (features.process_days
            .with_columns(day=c("window_start").dt.date(),
                          app=c("process_name").str.replace_all("\\", "/", literal=True)
                          .str.replace(r"^.*/", "").str.strip_chars().str.to_lowercase())
            .filter(c("app").is_not_null() & (c("app") != ""))
            .group_by(*_DAY_KEY, "app").agg(n=c("events").cast(pl.Int64).sum())
            .join(detailed.select(_DAY_KEY), on=_DAY_KEY, how="semi"))
    distinct = detailed.join(apps.group_by(_DAY_KEY).agg(k=pl.len().cast(pl.Int64)), on=_DAY_KEY, how="left")
    parts.append(_values(distinct, Feature.distinct_applications, "applications/day",
                         numerator=c("k").fill_null(0)))
    parts.append(_new_applications(apps, detailed, days, config.lookback_days))

    lookup = config.family_lookup()
    if features.application_key is not None:  # job features hold keyed digests, never names (D-019)
        lookup = {k: f for n, f in lookup.items() if (k := features.application_key(n)) is not None}
    fam = (apps.with_columns(key=c("app").replace_strict(lookup, default=UNCLASSIFIED, return_dtype=pl.String()))
           .group_by(*_DAY_KEY, "key").agg(n=c("n").sum()))
    f = _keyed(fam, detailed)
    parts.append(_values(f, Feature.command_family_events, "events/day", key=c("key"), numerator=c("n")))
    return pl.concat(parts).sort([*_DAY_KEY, "feature", "key"], nulls_last=True)


def _new_applications(apps: pl.DataFrame, detailed: pl.DataFrame, days: pl.DataFrame,
                      lookback: int) -> pl.DataFrame:
    c = pl.col
    period = f"{lookback}d"
    prev = (apps.sort([*_SERIES, "app", "day"])
            .with_columns(prev=c("day").shift(1).over([*_SERIES, "app"]))
            .with_columns(new=c("prev").is_null() | (c("prev") < c("day") - pl.duration(days=lookback))))
    new = prev.group_by(_DAY_KEY).agg(k=c("new").sum().cast(pl.Int64))
    # prior covered detailed days and prior known days (covered or gap) inside [day - lookback, day)
    hist = (detailed.select(_DAY_KEY).sort(_DAY_KEY)
            .rolling(index_column="day", period=period, closed="left", group_by=_SERIES)
            .agg(history=pl.len().cast(pl.Int64)))
    span = (days.select(_DAY_KEY).sort(_DAY_KEY)
            .rolling(index_column="day", period=period, closed="left", group_by=_SERIES)
            .agg(known=pl.len().cast(pl.Int64)))
    t = (detailed.join(new, on=_DAY_KEY, how="left").join(hist, on=_DAY_KEY, how="left")
         .join(span, on=_DAY_KEY, how="left").with_columns(gap_days=c("known") - c("history")))
    cold = c("history") == 0
    return _values(t, Feature.new_applications, "applications/day",
                   numerator=pl.when(~cold).then(c("k").fill_null(0)),
                   value=pl.when(~cold).then(c("k").fill_null(0).cast(pl.Float64)),
                   reason=pl.when(cold).then(pl.lit("cold_start")),
                   note=pl.when(~cold & (c("gap_days") > 0)).then(
                       pl.format("history_gap_days={}", c("gap_days"))))


SOURCE_DAYS = {
    "source_id": pl.String(), "day": pl.Date(), "covered_subjects": pl.Int64(),
    "mapping_versions": pl.List(pl.String()), "examined_by": pl.List(pl.String()), "snapshot_changed": pl.Boolean(),
}


def source_days(features: Features, days: pl.DataFrame) -> pl.DataFrame:
    """Telemetry state per source x UTC day (06B, SOURCE_DAYS schema): subjects covered that day, and over the
    examined windows the sorted mapping versions, examination methods and whether the snapshot changed."""
    c = pl.col
    ex = (features.subject_days.filter(c("coverage_state") == CoverageState.examined.value)
          .with_columns(day=c("window_start").dt.date()))
    tele = ex.group_by("source_id", "day").agg(
        mapping_versions=c("mapping_versions").explode().drop_nulls().unique().sort(),
        examined_by=c("examined_by").drop_nulls().unique().sort(),
        snapshot_changed=(c("snapshot") == "changed").any().fill_null(False))
    cov = days.group_by("source_id", "day").agg(covered_subjects=c("covered").sum().cast(pl.Int64))
    return (cov.join(tele, on=["source_id", "day"], how="left")
            .select([c(k).cast(t) for k, t in SOURCE_DAYS.items()]).sort("source_id", "day"))
