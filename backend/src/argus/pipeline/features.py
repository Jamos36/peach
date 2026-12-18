"""Temporary per-day features in the job scratch directory (expire with scratch; never durable).

subject_days: one row per source x requested subject x UTC day window, gaps included:
    source_id, window_start, window_end (UTC), subject_ref,
    events            accepted rows, null unless coverage_state is "examined" (a gap is never zero),
    events_observed   rows actually seen (a lower bound when the window is a gap),
    unique_resources  distinct non-null resources, null unless examined,
    mapping_versions  sorted mapping versions seen,
    coverage_state, coverage_reason   CoverageState value and reason code,
    examined_by       how the window was examined: "detailed" (rows streamed) or "aggregate" (native/adapter
                      counts only: events is the aggregate count, events_observed and unique_resources are null),
    plan_reason       why the planner chose that method (04B; null for the single-source runner),
    snapshot          source snapshot label (04B): "recorded", "changed" (recomputed because the source changed
                      since an earlier commit) or "unknown" (the adapter cannot tell); null when not tracked.
action_days: source_id, window_start, subject_ref, action, events (observed rows; join subject_days for coverage).
process_days: source_id, window_start, subject_ref, process_name, events (observed rows of detailed scans with a
    normalized process name; join subject_days for coverage). Empty for aggregate windows (06A: applications).
"""

import hashlib
from dataclasses import dataclass, field
from pathlib import Path

import polars as pl

from argus.contracts import CoverageRecord, CoverageState, Interval
from argus.db import ts
from argus.worker import JobContext, SubjectCoverage, Window

from .buffer import ACTION_COUNTS

FEATURE_STAGE = "daily_features"
_UTC = pl.Datetime("us", "UTC")
SUBJECT_DAYS = {
    "source_id": pl.String(), "window_start": _UTC, "window_end": _UTC, "subject_ref": pl.String(),
    "events": pl.UInt32(), "events_observed": pl.UInt32(), "unique_resources": pl.UInt32(),
    "mapping_versions": pl.List(pl.String()), "coverage_state": pl.String(), "coverage_reason": pl.String(),
    "examined_by": pl.String(), "plan_reason": pl.String(), "snapshot": pl.String(),
}
ACTION_DAYS = {"source_id": pl.String(), "window_start": _UTC, **ACTION_COUNTS}
PROCESS_COUNTS = {"subject_ref": pl.String(), "process_name": pl.String(), "events": pl.UInt32()}
PROCESS_DAYS = {"source_id": pl.String(), "window_start": _UTC, **PROCESS_COUNTS}


def features_dir(ctx: JobContext) -> Path:
    return ctx.scratch_dir / "pipeline" / "features"


def _stem(window: Window) -> str:
    # source ids may contain dots; file names come from a hash of the window key instead
    return hashlib.sha256("|".join(window.key).encode()).hexdigest()[:24]


def write_window(ctx: JobContext, window: Window, subject_days: pl.DataFrame, action_days: pl.DataFrame,
                 process_days: pl.DataFrame | None = None) -> None:
    d = features_dir(ctx)
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    stem = _stem(window)
    subject_days.select(list(SUBJECT_DAYS)).write_parquet(d / f"{stem}.subjects.parquet")
    action_days.select(list(ACTION_DAYS)).write_parquet(d / f"{stem}.actions.parquet")
    procs = pl.DataFrame(schema=PROCESS_DAYS) if process_days is None else process_days.select(list(PROCESS_DAYS))
    procs.write_parquet(d / f"{stem}.processes.parquet")
    ctx.check_scratch()


def subject_coverage(subject_days: pl.DataFrame) -> tuple[SubjectCoverage, ...]:
    """Per-subject coverage of one window's subject_days rows, committed with its checkpoint (05C)."""
    return tuple(SubjectCoverage(r["subject_ref"], r["coverage_state"], r["events"], r["coverage_reason"])
                 for r in subject_days.select("subject_ref", "coverage_state", "events", "coverage_reason")
                 .iter_rows(named=True))


@dataclass(frozen=True)
class Features:
    subject_days: pl.DataFrame
    action_days: pl.DataFrame
    # committed by an earlier attempt of this job: their features expired with that attempt's scratch
    expired_windows: tuple[tuple[str, str], ...]
    process_days: pl.DataFrame = field(default_factory=lambda: pl.DataFrame(schema=PROCESS_DAYS))

    def coverage(self) -> tuple[CoverageRecord, ...]:
        """One record per subject-day. An examined record's reason says how it was examined when that is not a
        plain detailed scan of a recorded snapshot: examined_by_aggregate, source_changed_recomputed,
        snapshot_unknown (joined with "+")."""
        return tuple(
            CoverageRecord(source_id=r["source_id"], subject_ref=r["subject_ref"],
                           interval=Interval(start=r["window_start"], end=r["window_end"]), stage=FEATURE_STAGE,
                           state=CoverageState(r["coverage_state"]), reason=_reason(r),
                           processed_records=r["events_observed"])
            for r in self.subject_days.iter_rows(named=True))


def _reason(r: dict) -> str | None:
    if r["coverage_state"] != CoverageState.examined or r["coverage_reason"] is not None:
        return r["coverage_reason"]
    labels = [label for label, on in (("examined_by_aggregate", r["examined_by"] == "aggregate"),
                                      ("source_changed_recomputed", r["snapshot"] == "changed"),
                                      ("snapshot_unknown", r["snapshot"] == "unknown")) if on]
    return "+".join(labels) or None


def read_features(ctx: JobContext) -> Features:
    """All features written by this attempt, sorted by source, window and subject."""
    d = features_dir(ctx)
    subj = sorted(d.glob("*.subjects.parquet")) if d.is_dir() else []
    acts = sorted(d.glob("*.actions.parquet")) if d.is_dir() else []
    procs = sorted(d.glob("*.processes.parquet")) if d.is_dir() else []
    subject_days = pl.concat([pl.read_parquet(p) for p in subj]) if subj else pl.DataFrame(schema=SUBJECT_DAYS)
    action_days = pl.concat([pl.read_parquet(p) for p in acts]) if acts else pl.DataFrame(schema=ACTION_DAYS)
    process_days = pl.concat([pl.read_parquet(p) for p in procs]) if procs else pl.DataFrame(schema=PROCESS_DAYS)
    present = {(s, ts(w)) for s, w in subject_days.select("source_id", "window_start").unique().iter_rows()}
    return Features(
        subject_days=subject_days.sort("source_id", "window_start", "subject_ref"),
        action_days=action_days.sort("source_id", "window_start", "subject_ref", "action", nulls_last=True),
        expired_windows=tuple(sorted(ctx.committed() - present)),
        process_days=process_days.sort("source_id", "window_start", "subject_ref", "process_name", nulls_last=True),
    )
