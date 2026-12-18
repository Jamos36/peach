"""Worker integration and job-scoped storage of deviations (06A).

Inside a job, after the pipeline has processed its windows:

    analysis = analyze(ctx, config, db)       # reads scratch features, stores deviations, returns Analysis
or wrap a runner:
    runner = with_analysis(make_runner(settings, binder), lambda: config, db)

    runner = with_analysis(runner, lambda: config, db, inputs=lambda: ChangeInputs(directory=..., grants=...))

Analysis runs only when the approved plan lists the "analytics" module. With config.changes set (06B), change
points and context (access, telemetry, workload) are computed too, and every stored deviation carries its
context and classification hint. Features are read from the job's committed windows (durable per window,
deleted with their checkpoints, 21A-D1), so a resumed job analyzes every attempt's windows; Deviation records
(numbers and labels) are stored with
the checkpoint retention, and are deleted once the job's checkpoints are gone (migration 0006 / 0008 triggers).
"""

import json
import sqlite3
from collections.abc import Callable, Sequence
from datetime import date, timedelta
from typing import Literal

from argus import perf
from argus.contracts import Contract
from argus.db import Database, now_utc, retention_expiry, ts
from argus.pipeline import read_features
from argus.worker import JobContext, JobStop, Outcome, Runner

from .baseline import Analysis, analyze_features
from .changes import ChangeInputs, ChangeResult, day_start, detect
from .cohorts import CohortResult, PeerComparison, PeerSet, peer_context
from .records import AnalyticsConfig, ChangeConfig, ChangePoint, CohortConfig, ContextEntry, Deviation

MODULE = "analytics"


class AnalyticsRun(Contract):
    status: Literal["stored", "config_unset", "failed", "expired"]
    reason: str | None = None
    lookback_days: int | None = None
    min_support: int | None = None
    comparison: str | None = None
    command_families_version: str | None = None
    calendar_version: str | None = None
    changes: ChangeConfig | None = None  # None: change points were not configured for this job
    cohorts: CohortConfig | None = None  # 06C; None: peer context was not configured for this job
    deviations: int = 0
    change_points: int = 0
    peer_sets: int = 0
    peer_comparisons: int = 0
    peers_reason: str | None = None  # peer context failed (exception type name); individual results stand
    computed_at: str
    expires_at: str | None = None


def _record_run(conn: sqlite3.Connection, job_id: str, status: str, reason: str | None,
                config: AnalyticsConfig | None, count: int, expires: str | None, changes: int = 0,
                peers: CohortResult | None = None, peers_reason: str | None = None) -> None:
    cfg = None if config is None else json.dumps(
        {"lookback_days": config.lookback_days, "min_support": config.min_support, "comparison": config.comparison,
         "command_families_version": config.command_families_version,
         "calendar_version": config.calendar.version if config.calendar else None,
         "changes": config.changes.model_dump(mode="json") if config.changes else None,
         "cohorts": config.cohorts.model_dump(mode="json") if config.cohorts else None}, sort_keys=True)
    sets, comps = (len(peers.peer_sets), len(peers.comparisons)) if peers else (0, 0)
    conn.execute("INSERT INTO analytics_runs (job_id, status, reason, config_json, deviations, change_points, "
                 "peer_sets, peer_comparisons, peers_reason, computed_at, expires_at) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (job_id) DO UPDATE SET "
                 "status = excluded.status, reason = excluded.reason, config_json = excluded.config_json, "
                 "deviations = excluded.deviations, change_points = excluded.change_points, "
                 "peer_sets = excluded.peer_sets, peer_comparisons = excluded.peer_comparisons, "
                 "peers_reason = excluded.peers_reason, "
                 "computed_at = excluded.computed_at, expires_at = excluded.expires_at",
                 (job_id, status, reason, cfg, count, changes, sets, comps, peers_reason, ts(now_utc()), expires))


def store(db: Database, job_id: str, config: AnalyticsConfig, records: tuple[Deviation, ...],
          changes: ChangeResult | None = None, peers: CohortResult | None = None,
          peers_reason: str | None = None) -> int:
    """Replace the job's stored deviations (and 06B change points and context, 06C peer context) atomically.
    Returns the number of deviations stored. Peer context is stored in its own tables, beside the deviations."""
    points = changes.change_points if changes else ()
    context = changes.context if changes else ()
    with db.transaction() as conn:
        expires = retention_expiry(conn, "checkpoints")
        for table in ("analytics_deviations", "analytics_changes", "analytics_context", "analytics_peer_sets",
                      "analytics_peer_comparisons"):
            conn.execute(f"DELETE FROM {table} WHERE job_id = ?", (job_id,))
        conn.executemany(
            "INSERT INTO analytics_deviations (job_id, source_id, subject_ref, day, feature, key, label, robust_z, "
            "record_json, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(job_id, r.source_ids[0], r.subject_ref, ts(r.period.start), r.feature.value, r.key, r.label.value,
              r.robust_z, r.model_dump_json(), expires) for r in records])
        conn.executemany(
            "INSERT INTO analytics_changes (job_id, source_id, subject_ref, day, feature, key, hint, record_json, "
            "expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(job_id, p.source_id, p.subject_ref, ts(day_start(p.day)), p.feature.value, p.key,
              p.classification_hint.value, p.model_dump_json(), expires) for p in points])
        conn.executemany(
            "INSERT INTO analytics_context (job_id, kind, source_id, subject_ref, at, record_json, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(job_id, e.kind.value, e.source_id, e.subject_ref, ts(e.at), e.model_dump_json(), expires)
             for e in context])
        if peers:
            conn.executemany(
                "INSERT INTO analytics_peer_sets (job_id, source_id, subject_ref, eligibility, record_json, "
                "expires_at) VALUES (?, ?, ?, ?, ?, ?)",
                [(job_id, p.source_id, p.subject_ref, p.eligibility, p.model_dump_json(), expires)
                 for p in peers.peer_sets])
            conn.executemany(
                "INSERT INTO analytics_peer_comparisons (job_id, source_id, subject_ref, day, feature, key, label, "
                "record_json, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(job_id, p.source_id, p.subject_ref, ts(p.period.start), p.feature.value, p.key, p.label.value,
                  p.model_dump_json(), expires) for p in peers.comparisons])
        _record_run(conn, job_id, "stored", None, config, len(records), expires, len(points), peers, peers_reason)
    return len(records)


def mark(db: Database, job_id: str, status: str, reason: str | None) -> None:
    with db.transaction() as conn:
        _record_run(conn, job_id, status, reason, None, 0, retention_expiry(conn, "checkpoints"))


def analyze(ctx: JobContext, config: AnalyticsConfig | None, db: Database,
            inputs: ChangeInputs | None = None) -> Analysis | None:
    """Compute and store deviations (and, with config.changes, change points and context) for this job. None
    when the plan does not include analytics or the site has not configured it (recorded as config_unset)."""
    if MODULE not in ctx.plan.modules:
        return None
    if config is None:
        mark(db, ctx.job_id, "config_unset", "analytics_config_unset")
        ctx.log("analytics.config_unset")
        return None
    analysis = analyze_features(read_features(ctx), config, ctx.plan.interval)
    changes = detect(analysis, inputs) if config.changes else None
    records = changes.deviations if changes else analysis.records()
    peers, peers_reason = None, None
    if config.cohorts:  # optional and separate: a failure here never touches the individual results
        try:
            peers = peer_context(analysis, config.cohorts)
        except Exception as e:  # noqa: BLE001 - recorded by type name
            peers_reason = type(e).__name__
            ctx.log("analytics.peers_failed", error_type=peers_reason)
    ctx.raise_if_cancelled()  # do not store for a job this worker no longer runs
    n = store(db, ctx.job_id, config, records, changes, peers, peers_reason)
    ctx.log("analytics.stored", deviations=n, change_points=len(changes.change_points) if changes else 0,
            peer_sets=len(peers.peer_sets) if peers else 0)
    return analysis


def with_analysis(runner: Runner, config: Callable[[], AnalyticsConfig | None], db: Database,
                  inputs: Callable[[], ChangeInputs | None] | None = None) -> Runner:
    """Run `runner`, then analyze its committed window features (and this attempt's uncommitted gaps from
    scratch). Stop signals propagate; an analysis error is recorded (type name only) and leaves the pipeline outcome unchanged. `inputs` supplies the site's
    directory, grants and workload calendar for 06B context (loaded per job, job memory only)."""

    def run(ctx: JobContext) -> Outcome:
        outcome = runner.run(ctx)
        try:
            with perf.measure("analytics"):  # 19A: analysis time of the job
                analyze(ctx, config(), db, inputs() if inputs else None)
        except JobStop:
            raise
        except Exception as e:  # noqa: BLE001 - recorded by type name; counts already committed stay valid
            ctx.log("analytics.failed", error_type=type(e).__name__)
            mark(db, ctx.job_id, "failed", type(e).__name__)
        return outcome

    return Runner(run=run, needs_scratch=True)


def load(conn: sqlite3.Connection, job_id: str) -> AnalyticsRun | None:
    row = conn.execute("SELECT * FROM analytics_runs WHERE job_id = ?", (job_id,)).fetchone()
    if row is None:
        return None
    cfg = json.loads(row["config_json"]) if row["config_json"] else {}
    status = row["status"]
    if row["expires_at"] is not None and row["expires_at"] <= ts(now_utc()):
        status = "expired"
    live = status != "expired"
    return AnalyticsRun(status=status, reason=row["reason"], deviations=row["deviations"] if live else 0,
                        change_points=row["change_points"] if live else 0,
                        peer_sets=row["peer_sets"] if live else 0,
                        peer_comparisons=row["peer_comparisons"] if live else 0, peers_reason=row["peers_reason"],
                        computed_at=row["computed_at"],
                        expires_at=row["expires_at"], **cfg)


def query(conn: sqlite3.Connection, job_id: str, *, subject_ref: str | None = None, source_id: str | None = None,
          feature: str | None = None, label: str | None = None, offset: int = 0, limit: int = 500
          ) -> tuple[int, tuple[Deviation, ...]]:
    """(matching total, page) of unexpired stored deviations, ordered by source, subject, day, feature, key."""
    where, args = ["job_id = ?", "(expires_at IS NULL OR expires_at > ?)"], [job_id, ts(now_utc())]
    for col, v in (("subject_ref", subject_ref), ("source_id", source_id), ("feature", feature), ("label", label)):
        if v is not None:
            where.append(f"{col} = ?")
            args.append(v)
    cond = " AND ".join(where)
    total = conn.execute(f"SELECT count(*) FROM analytics_deviations WHERE {cond}", args).fetchone()[0]
    rows = conn.execute(f"SELECT record_json FROM analytics_deviations WHERE {cond} ORDER BY source_id, "
                        "subject_ref, day, feature, key NULLS FIRST LIMIT ? OFFSET ?", [*args, limit, offset])
    return total, tuple(Deviation.model_validate_json(r[0]) for r in rows)


def _where(job_id: str, filters: Sequence[tuple[str, object]]) -> tuple[str, list]:
    where, args = ["job_id = ?", "(expires_at IS NULL OR expires_at > ?)"], [job_id, ts(now_utc())]
    for col, v in filters:
        if v is not None:
            where.append(f"{col} = ?")
            args.append(v)
    return " AND ".join(where), args


def query_changes(conn: sqlite3.Connection, job_id: str, *, subject_ref: str | None = None,
                  source_id: str | None = None, feature: str | None = None, hint: str | None = None,
                  offset: int = 0, limit: int = 500) -> tuple[int, tuple[ChangePoint, ...]]:
    """(matching total, page) of unexpired change points, ordered by source, subject, day, feature, key."""
    cond, args = _where(job_id, (("subject_ref", subject_ref), ("source_id", source_id), ("feature", feature),
                                 ("hint", hint)))
    total = conn.execute(f"SELECT count(*) FROM analytics_changes WHERE {cond}", args).fetchone()[0]
    rows = conn.execute(f"SELECT record_json FROM analytics_changes WHERE {cond} ORDER BY source_id, subject_ref, "
                        "day, feature, key NULLS FIRST LIMIT ? OFFSET ?", [*args, limit, offset])
    return total, tuple(ChangePoint.model_validate_json(r[0]) for r in rows)


def series(conn: sqlite3.Connection, job_id: str, source_id: str, subject_ref: str, feature: str,
           key: str | None, start: date, end: date) -> tuple[Deviation, ...]:
    """Stored records of one series on the UTC days [start, end), with the subject's gap rows for the feature."""
    cond, args = _where(job_id, (("source_id", source_id), ("subject_ref", subject_ref)))
    rows = conn.execute(
        f"SELECT record_json FROM analytics_deviations WHERE {cond} AND day >= ? AND day < ? AND "
        "feature = ? AND (key IS ? OR label = 'excluded_gap') ORDER BY day",
        [*args, ts(day_start(start)), ts(day_start(end)), feature, key])
    return tuple(Deviation.model_validate_json(raw) for (raw,) in rows)


def context(conn: sqlite3.Connection, job_id: str, start: date, end: date, pad_days: int = 0
            ) -> tuple[ContextEntry, ...]:
    """Stored context entries with `at` in [start - pad, end + pad) or (workload) overlapping it."""
    cond, args = _where(job_id, ())
    rows = conn.execute(f"SELECT record_json FROM analytics_context WHERE {cond} AND (at < ?) ORDER BY at",
                        [*args, ts(day_start(end + timedelta(days=pad_days)))])
    lo = day_start(start - timedelta(days=pad_days))
    out = []
    for (raw,) in rows:
        e = ContextEntry.model_validate_json(raw)
        if e.at >= lo or (e.kind == "workload" and (e.until is None or e.until > lo)):
            out.append(e)
    return tuple(out)


def query_peers(conn: sqlite3.Connection, job_id: str, *, subject_ref: str | None = None,
                source_id: str | None = None, feature: str | None = None, label: str | None = None,
                offset: int = 0, limit: int = 500
                ) -> tuple[tuple[PeerSet, ...], int, tuple[PeerComparison, ...]]:
    """(peer sets, matching comparison total, comparison page) of unexpired 06C peer context. Peer sets are
    filtered by subject and source only (every subject's eligibility is shown, eligible or not)."""
    cond, args = _where(job_id, (("subject_ref", subject_ref), ("source_id", source_id)))
    sets = tuple(PeerSet.model_validate_json(raw) for (raw,) in conn.execute(
        f"SELECT record_json FROM analytics_peer_sets WHERE {cond} ORDER BY source_id, subject_ref", args))
    cond, args = _where(job_id, (("subject_ref", subject_ref), ("source_id", source_id), ("feature", feature),
                                 ("label", label)))
    total = conn.execute(f"SELECT count(*) FROM analytics_peer_comparisons WHERE {cond}", args).fetchone()[0]
    rows = conn.execute(f"SELECT record_json FROM analytics_peer_comparisons WHERE {cond} ORDER BY source_id, "
                        "subject_ref, day, feature, key NULLS FIRST LIMIT ? OFFSET ?", [*args, limit, offset])
    return sets, total, tuple(PeerComparison.model_validate_json(raw) for (raw,) in rows)
