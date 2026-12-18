"""Per-day features of committed windows, durable for the job (21A-D1), plus this attempt's uncommitted windows.

Each window's features are written to the attempt scratch (`write_window`) and, when the window commits
(`commit_window`), persisted job-scoped in the same transaction as its checkpoint (migration 0032 tables
window_subject_days / window_action_days / window_process_days) and deleted with it (uncommit, retention purge,
job deletion). `read_features` returns the union of every committed window of the job across attempts plus this
attempt's uncommitted windows (gaps) from scratch, so a resumed run analyzes everything it committed. Never
resources, process names, command lines or other record values (D-019): action keys are categorical
(`argus.inference.redact.category`: record text that is not a vocabulary token is counted under `other`), and
applications are keyed digests (`application_digest`: HMAC-SHA256 under the deployment key, bound to the job, of
the lowercased executable base name), stable across attempts so distinct and new applications stay measurable;
analytics hashes the approved command-family mapping the same way (`Features.application_key`).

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
action_days: source_id, window_start, subject_ref, action (categorical), events (observed rows; join subject_days
    for coverage).
process_days: source_id, window_start, subject_ref, process_name (keyed application digest, never the name), events
    (observed rows of detailed scans with a process name; join subject_days for coverage). Empty for aggregate
    windows (06A: applications).
"""

import hashlib
import hmac
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import polars as pl

from argus.adapters.common import cursor_key
from argus.contracts import CoverageRecord, CoverageState, Interval
from argus.db import ts
from argus.inference.redact import category
from argus.settings import Settings
from argus.worker import JobContext, SubjectCoverage, Window
from argus.worker.context import Meta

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


def _categorical(df: pl.DataFrame, col: pl.Expr, name: str, schema: dict) -> pl.DataFrame:
    """Rows keyed by `category(col)` (D-019), null keys dropped, events summed per key."""
    keyed = df.with_columns(col.alias(name)).filter(pl.col(name).is_not_null())
    cats = {v: category(v) for v in keyed.get_column(name).unique().to_list()}
    keys = [k for k in schema if k != "events"]
    return (keyed.with_columns(pl.col(name).replace_strict(cats, return_dtype=pl.String()))
            .filter(pl.col(name).is_not_null())
            .group_by(keys).agg(pl.col("events").cast(pl.Int64).sum().cast(pl.UInt32()))
            .select(list(schema)))


def categorical_actions(action_days: pl.DataFrame) -> pl.DataFrame:
    return _categorical(action_days, pl.col("action"), "action", ACTION_DAYS)


APP_DOMAIN = b"argus.features.application.v1\x00"


def normalize_application(name: str | None) -> str | None:
    """Executable base name, lowercased (same rule as argus.analytics.normalize_application). Empty -> None."""
    if name is None:
        return None
    base = name.replace("\\", "/").rsplit("/", 1)[-1].strip().lower()
    return base or None


def application_digest(settings: Settings, job_id: str) -> Callable[[str | None], str | None]:
    """Keyed digest of a normalized application name under the deployment key, bound to the job. Without the key
    it cannot be tested against guesses; the same name gets the same digest in every attempt of the job."""
    key = cursor_key(settings)
    prefix = APP_DOMAIN + job_id.encode() + b"\x00"

    def digest(name: str | None) -> str | None:
        n = normalize_application(name)
        return None if n is None else "app-" + hmac.new(key, prefix + n.encode(), hashlib.sha256).hexdigest()[:32]

    return digest


def keyed_processes(process_days: pl.DataFrame, digest: Callable[[str | None], str | None]) -> pl.DataFrame:
    """Rows keyed by the application digest (no name kept), null names dropped, events summed per key."""
    names = process_days.get_column("process_name").unique().to_list()
    keys = {v: digest(v) for v in names if v is not None}
    keyed = process_days.filter(pl.col("process_name").is_not_null()).with_columns(
        pl.col("process_name").replace_strict(keys, return_dtype=pl.String()))
    cols = [k for k in PROCESS_DAYS if k != "events"]
    return (keyed.filter(pl.col("process_name").is_not_null())
            .group_by(cols).agg(pl.col("events").cast(pl.Int64).sum().cast(pl.UInt32()))
            .select(list(PROCESS_DAYS)))


def _persist(job_id: str, window: Window, subject_days: pl.DataFrame, action_days: pl.DataFrame,
             process_days: pl.DataFrame, digest: Callable[[str | None], str | None]
             ) -> Callable[[sqlite3.Connection], None]:
    key = (job_id, *window.key)
    subjects = [(*key, r["subject_ref"], ts(r["window_end"]), r["events"], r["events_observed"],
                 r["unique_resources"], json.dumps(sorted(r["mapping_versions"] or [])), r["coverage_state"],
                 r["coverage_reason"], r["examined_by"], r["plan_reason"], r["snapshot"])
                for r in subject_days.select(list(SUBJECT_DAYS)).iter_rows(named=True)]
    actions = [(*key, r["subject_ref"], r["action"], r["events"])
               for r in categorical_actions(action_days).iter_rows(named=True)]
    procs = [(*key, r["subject_ref"], r["process_name"], r["events"])
             for r in keyed_processes(process_days, digest).iter_rows(named=True)]

    def write(conn: sqlite3.Connection) -> None:
        (expires,) = conn.execute("SELECT expires_at FROM checkpoints WHERE job_id = ? AND source_id = ? AND "
                                  "window_start = ?", key).fetchone()
        conn.executemany("INSERT INTO window_subject_days (job_id, source_id, window_start, subject_ref, window_end, "
                         "events, events_observed, unique_resources, mapping_versions_json, coverage_state, "
                         "coverage_reason, examined_by, plan_reason, snapshot, expires_at) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [(*r, expires) for r in subjects])
        conn.executemany("INSERT INTO window_action_days (job_id, source_id, window_start, subject_ref, action, "
                         "events, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?)", [(*r, expires) for r in actions])
        conn.executemany("INSERT INTO window_process_days (job_id, source_id, window_start, subject_ref, "
                         "application_key, events, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                         [(*r, expires) for r in procs])

    return write


def commit_window(ctx: JobContext, window: Window, meta: Meta, subject_days: pl.DataFrame,
                  action_days: pl.DataFrame, process_days: pl.DataFrame | None = None,
                  cursor: str | None = None) -> bool:
    """Commit a window with its per-subject coverage (05C) and its features, durable for the job (21A-D1), in
    one transaction. Returns False (nothing written) when the window was already committed."""
    procs = pl.DataFrame(schema=PROCESS_DAYS) if process_days is None else process_days
    return ctx.commit_window(window, meta, cursor, subject_coverage(subject_days),
                             on_commit=_persist(ctx.job_id, window, subject_days, action_days, procs,
                                                application_digest(ctx.settings, ctx.job_id)))


@dataclass(frozen=True)
class Features:
    subject_days: pl.DataFrame
    action_days: pl.DataFrame
    # committed windows of this job whose features are gone (no durable rows: committed before 0032 or purged)
    expired_windows: tuple[tuple[str, str], ...]
    process_days: pl.DataFrame = field(default_factory=lambda: pl.DataFrame(schema=PROCESS_DAYS))
    # maps an approved executable name to the process_days key (the job's application digest); None: the
    # process_name column holds normalized names (frames built directly, e.g. in tests)
    application_key: Callable[[str | None], str | None] | None = None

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


def _scratch(ctx: JobContext) -> tuple[pl.DataFrame, pl.DataFrame, pl.DataFrame]:
    try:
        d = features_dir(ctx)
    except RuntimeError:  # a runner without scratch has no uncommitted features
        d = None
    found = d is not None and d.is_dir()
    subj = sorted(d.glob("*.subjects.parquet")) if found else []
    acts = sorted(d.glob("*.actions.parquet")) if found else []
    procs = sorted(d.glob("*.processes.parquet")) if found else []
    return (pl.concat([pl.read_parquet(p) for p in subj]) if subj else pl.DataFrame(schema=SUBJECT_DAYS),
            pl.concat([pl.read_parquet(p) for p in acts]) if acts else pl.DataFrame(schema=ACTION_DAYS),
            pl.concat([pl.read_parquet(p) for p in procs]) if procs else pl.DataFrame(schema=PROCESS_DAYS))


def _at(raw: str) -> datetime:
    return datetime.fromisoformat(raw)


def _durable(ctx: JobContext) -> tuple[pl.DataFrame, pl.DataFrame, pl.DataFrame]:
    with ctx.db.transaction() as conn:
        subj = [(r[0], _at(r[1]), _at(r[2]), r[3], r[4], r[5], r[6], json.loads(r[7]), *r[8:])
                for r in conn.execute(
                    "SELECT source_id, window_start, window_end, subject_ref, events, events_observed, "
                    "unique_resources, mapping_versions_json, coverage_state, coverage_reason, examined_by, "
                    "plan_reason, snapshot FROM window_subject_days WHERE job_id = ?", (ctx.job_id,))]
        acts = [(r[0], _at(r[1]), *r[2:]) for r in conn.execute(
            "SELECT source_id, window_start, subject_ref, action, events FROM window_action_days WHERE job_id = ?",
            (ctx.job_id,))]
        procs = [(r[0], _at(r[1]), *r[2:]) for r in conn.execute(
            "SELECT source_id, window_start, subject_ref, application_key, events FROM window_process_days "
            "WHERE job_id = ?", (ctx.job_id,))]
    return (pl.DataFrame(subj, schema=SUBJECT_DAYS, orient="row"),
            pl.DataFrame(acts, schema=ACTION_DAYS, orient="row"),
            pl.DataFrame(procs, schema=PROCESS_DAYS, orient="row"))


def read_features(ctx: JobContext) -> Features:
    """Features of every window this job committed (any attempt, from the durable job-scoped store) and of this
    attempt's windows without durable features (uncommitted gaps, from scratch), sorted by source, window and
    subject. Action keys are categorical and applications keyed digests in both."""
    d_subj, d_acts, d_procs = _durable(ctx)
    s_subj, s_acts, s_procs = _scratch(ctx)
    keys = d_subj.select("source_id", "window_start").unique()

    def scratch_only(df: pl.DataFrame) -> pl.DataFrame:
        return df.join(keys, on=["source_id", "window_start"], how="anti")

    subject_days = pl.concat([d_subj, scratch_only(s_subj).select(list(SUBJECT_DAYS))])
    action_days = pl.concat([d_acts, categorical_actions(scratch_only(s_acts))])
    digest = application_digest(ctx.settings, ctx.job_id)
    process_days = pl.concat([d_procs, keyed_processes(scratch_only(s_procs), digest)])
    present = {(s, ts(w)) for s, w in subject_days.select("source_id", "window_start").unique().iter_rows()}
    return Features(
        subject_days=subject_days.sort("source_id", "window_start", "subject_ref"),
        action_days=action_days.sort("source_id", "window_start", "subject_ref", "action", nulls_last=True),
        expired_windows=tuple(sorted(ctx.committed() - present)),
        process_days=process_days.sort("source_id", "window_start", "subject_ref", "process_name", nulls_last=True),
        application_key=digest,
    )
