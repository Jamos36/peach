"""Stored baseline deviations of a job (06A). Case members only (load_in_scope: 404 otherwise, audited).

Numbers and labels only (numerator, denominator, comparison period, comparable days, source ids); never events.
They expire with the job's checkpoints. A job whose plan did not include analytics has state "not_run".

06B: /changes lists stored change points (both windows, context, classification hint); /compare restates both
windows around an anchor day from the stored daily values, with the stored context of those windows. A job whose
analytics ran without change configuration has state "changes_unset".

06C: /peers lists the optional peer context: every subject's peer set (eligibility with reasons, size, coverage
limitations) and peer comparisons beside individual values. Peers are subjects of the same run only. A job whose
analytics ran without cohort configuration has state "cohorts_unset"; individual results are unaffected.
"""

from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query

from argus.analytics import (
    AnalyticsRun,
    BeforeAfter,
    ChangePoint,
    Deviation,
    Feature,
    Hint,
    Label,
    PeerComparison,
    PeerLabel,
    PeerSet,
    compare,
)
from argus.analytics.store import context, load, query, query_changes, query_peers, series
from argus.api.deps import require_module
from argus.api.errors import ApiError
from argus.auth import Conn, Principal, load_in_scope, require
from argus.contracts import Contract, ErrorEnvelope

# 21B: every route answers 424 module_unavailable while the analytics module is not available; stored rows are kept.
router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}},
                   dependencies=[Depends(require_module("analytics"))])

Reader = Annotated[Principal, Depends(require("investigations.read"))]
MAX_PAGE = 1000


class DeviationsView(Contract):
    job_id: str
    state: Literal["available", "expired", "not_run", "config_unset", "failed"]
    run: AnalyticsRun | None = None
    total: int = 0  # matching stored deviations
    offset: int = 0
    deviations: tuple[Deviation, ...] = ()


@router.get("/investigations/{job_id}/deviations")
def job_deviations(job_id: str, conn: Conn, who: Reader, subject_ref: str | None = None,
                   source_id: str | None = None, feature: Feature | None = None, label: Label | None = None,
                   offset: Annotated[int, Query(ge=0)] = 0,
                   limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = MAX_PAGE) -> DeviationsView:
    load_in_scope(conn, who, "job", job_id)
    run = load(conn, job_id)
    if run is None:
        return DeviationsView(job_id=job_id, state="not_run")
    if run.status != "stored":
        return DeviationsView(job_id=job_id, state=run.status, run=run)
    total, page = query(conn, job_id, subject_ref=subject_ref, source_id=source_id,
                        feature=feature and feature.value, label=label and label.value, offset=offset, limit=limit)
    return DeviationsView(job_id=job_id, state="available", run=run, total=total, offset=offset, deviations=page)


MAX_WINDOW_DAYS = 3660
State = Literal["available", "expired", "not_run", "config_unset", "failed", "changes_unset"]


class ChangesView(Contract):
    job_id: str
    state: State
    run: AnalyticsRun | None = None
    total: int = 0
    offset: int = 0
    changes: tuple[ChangePoint, ...] = ()


class CompareView(Contract):
    job_id: str
    state: State
    run: AnalyticsRun | None = None
    comparison: BeforeAfter | None = None


def _state(conn, who: Principal, job_id: str) -> tuple[State, AnalyticsRun | None]:
    load_in_scope(conn, who, "job", job_id)
    run = load(conn, job_id)
    if run is None:
        return "not_run", None
    if run.status != "stored":
        return run.status, run
    return ("available" if run.changes is not None else "changes_unset"), run


@router.get("/investigations/{job_id}/changes")
def job_changes(job_id: str, conn: Conn, who: Reader, subject_ref: str | None = None, source_id: str | None = None,
                feature: Feature | None = None, hint: Hint | None = None,
                offset: Annotated[int, Query(ge=0)] = 0,
                limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = MAX_PAGE) -> ChangesView:
    state, run = _state(conn, who, job_id)
    if state != "available":
        return ChangesView(job_id=job_id, state=state, run=run)
    total, page = query_changes(conn, job_id, subject_ref=subject_ref, source_id=source_id,
                                feature=feature and feature.value, hint=hint and hint.value, offset=offset,
                                limit=limit)
    return ChangesView(job_id=job_id, state=state, run=run, total=total, offset=offset, changes=page)


def _anchor(raw: str) -> date:
    """A UTC day (YYYY-MM-DD) or an event time with an offset (its UTC day)."""
    try:
        if len(raw) == 10:
            return date.fromisoformat(raw)
        at = datetime.fromisoformat(raw)
    except ValueError:
        at = None
    if at is None or at.tzinfo is None:
        raise ApiError(422, "invalid_anchor", "anchor must be a day (YYYY-MM-DD) or a time with a UTC offset")
    return at.astimezone(UTC).date()


@router.get("/investigations/{job_id}/compare")
def job_compare(job_id: str, conn: Conn, who: Reader, feature: Feature, subject: str, source: str, anchor: str,
                before: Annotated[int, Query(ge=1, le=MAX_WINDOW_DAYS)],
                after: Annotated[int, Query(ge=1, le=MAX_WINDOW_DAYS)], key: str | None = None) -> CompareView:
    state, run = _state(conn, who, job_id)
    day = _anchor(anchor)
    if state not in ("available", "changes_unset"):
        return CompareView(job_id=job_id, state=state, run=run)
    start, end = day - timedelta(days=before), day + timedelta(days=after)
    records = series(conn, job_id, source, subject, feature.value, key, start, end)
    if not records:
        raise ApiError(404, "series_not_found", "no stored values for this series in these windows")
    return CompareView(job_id=job_id, state=state, run=run,
                       comparison=compare(records, day, before, after, context(conn, job_id, start, end)))


class PeersView(Contract):
    job_id: str
    state: Literal["available", "expired", "not_run", "config_unset", "failed", "cohorts_unset", "peers_failed"]
    run: AnalyticsRun | None = None
    peer_sets: tuple[PeerSet, ...] = ()
    total: int = 0  # matching stored peer comparisons
    offset: int = 0
    comparisons: tuple[PeerComparison, ...] = ()


@router.get("/investigations/{job_id}/peers")
def job_peers(job_id: str, conn: Conn, who: Reader, subject_ref: str | None = None, source_id: str | None = None,
              feature: Feature | None = None, label: PeerLabel | None = None,
              offset: Annotated[int, Query(ge=0)] = 0,
              limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = MAX_PAGE) -> PeersView:
    load_in_scope(conn, who, "job", job_id)
    run = load(conn, job_id)
    if run is None:
        return PeersView(job_id=job_id, state="not_run")
    if run.status != "stored":
        return PeersView(job_id=job_id, state=run.status, run=run)
    if run.peers_reason:
        return PeersView(job_id=job_id, state="peers_failed", run=run)
    if run.cohorts is None:
        return PeersView(job_id=job_id, state="cohorts_unset", run=run)
    sets, total, page = query_peers(conn, job_id, subject_ref=subject_ref, source_id=source_id,
                                    feature=feature and feature.value, label=label and label.value, offset=offset,
                                    limit=limit)
    return PeersView(job_id=job_id, state="available", run=run, peer_sets=sets, total=total, offset=offset,
                     comparisons=page)
