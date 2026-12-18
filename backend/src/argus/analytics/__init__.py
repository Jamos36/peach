"""Behavioral analytics (06A): daily per-account features and robust baselines over prior covered days.

In a job (after the pipeline windows):
    analysis = analyze(ctx, config, db)            # or with_analysis(runner, get_config, db)
    analysis.values / analysis.deviations          # Polars frames, in-job only (temporary profiles)
    analysis.records()                             # Deviation records (also stored, job-scoped)
Outside a job (frames you already hold): analyze_features(features, config, interval).
Stored results: store.load(conn, job_id), store.query(conn, job_id, ...) and
GET /api/v1/investigations/{job_id}/deviations.

06B (config.changes set): seasonal comparators from a site calendar, change points with both windows, context
(access changes, telemetry changes, workload) and classification hints:
    result = detect(analysis, ChangeInputs(directory=..., grants=..., workload=...))
    result.change_points / result.context / result.deviations (records with context and hints)
    compare(series_records, anchor_day, before_days, after_days, context) -> BeforeAfter
Stored: GET /api/v1/investigations/{job_id}/changes and /compare.

06C (config.cohorts set, optional): behavior-derived peer sets from the same run's subjects and peer context beside
each individual value (never in it):
    result = peer_context(analysis, config.cohorts)   # CohortResult(peer_sets, comparisons)
Stored: GET /api/v1/investigations/{job_id}/peers.
"""

from .baseline import Z_SCALE, Analysis, analyze_features, baselines, deviations
from .changes import ChangeInputs, ChangeResult, compare, detect
from .cohorts import CohortResult, Peer, PeerComparison, PeerGap, PeerLabel, PeerSet, peer_context
from .daily import daily_values, day_coverage, source_days
from .records import (
    UNCLASSIFIED,
    AnalyticsConfig,
    Baseline,
    BeforeAfter,
    ChangeConfig,
    ChangePoint,
    CohortConfig,
    ContextEntry,
    ContextKind,
    Deviation,
    Feature,
    GapDay,
    Hint,
    Label,
    SeasonalCalendar,
    WindowStats,
    WorkloadRecord,
    normalize_application,
)
from .store import MODULE, AnalyticsRun, analyze, with_analysis

__all__ = [
    "MODULE",
    "UNCLASSIFIED",
    "Z_SCALE",
    "Analysis",
    "AnalyticsConfig",
    "AnalyticsRun",
    "Baseline",
    "BeforeAfter",
    "ChangeConfig",
    "ChangeInputs",
    "ChangePoint",
    "ChangeResult",
    "CohortConfig",
    "CohortResult",
    "ContextEntry",
    "ContextKind",
    "Deviation",
    "Feature",
    "GapDay",
    "Hint",
    "Label",
    "Peer",
    "PeerComparison",
    "PeerGap",
    "PeerLabel",
    "PeerSet",
    "SeasonalCalendar",
    "WindowStats",
    "WorkloadRecord",
    "analyze",
    "analyze_features",
    "baselines",
    "compare",
    "daily_values",
    "day_coverage",
    "detect",
    "deviations",
    "normalize_application",
    "peer_context",
    "source_days",
    "with_analysis",
]
