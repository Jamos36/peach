"""Shared, policy-checked plan service (16A): the gates, read-only estimate and queueing used by every way of
launching a run: the investigation wizard (argus.api.runs, argus.api.selections) and the assistant
(argus.assistant). One implementation, so the assistant cannot reach a source or queue a run by a path the wizard
does not also use.

Gate order (05A): permission (route dependency) -> case membership (404) -> approved scope covers every subject,
source and the whole interval (403 with a scope code) -> source configured and its module available (424) ->
adapter factory. A refusal at any step means no adapter was built and no query was sent.

`state` is the application state (`request.app.state`): registry, adapter_factory, settings, identity_directory.
"""

import asyncio
import contextlib
import hashlib
import sqlite3
from datetime import UTC, datetime
from typing import Any

from pydantic import NonNegativeInt

from argus.api.errors import ApiError
from argus.auth import Principal, load_in_scope
from argus.cases.scopes import Scope, ScopeDenied, check_scope
from argus.contracts import (
    AggregateRequest,
    Budgets,
    Contract,
    Interval,
    JobState,
    Notice,
    RunPlan,
    SourceAdapter,
    SourceRequest,
)
from argus.db import SourceConfig, audit
from argus.pipeline import day_windows

from . import IdempotencyConflict, create_job, set_state
from .binding import RUN_FIELDS, SourceUnavailable, build_adapter, load_source, subject_refs

SOURCE_TIMEOUT_SECONDS = 60
# Optional analysis modules frozen into a plan whenever they are available at launch.
ANALYSIS_MODULES = ("analytics", "discovery")


class SourceEstimate(Contract):
    """Measured figures only; None is unknown, never zero. `unknown` names the figures the source could not
    measure."""

    source_id: str
    windows: int  # UTC day windows the run will process (computed from the interval, not estimated)
    rows: NonNegativeInt | None
    transfer_bytes: NonNegativeInt | None
    queries: NonNegativeInt | None
    basis: tuple[str, ...]
    unknown: tuple[str, ...]
    truncated: bool
    warnings: tuple[Notice, ...]


# Gates -------------------------------------------------------------------------------------------------------

def deny(conn: sqlite3.Connection, who: Principal, action: str, object_id: str, code: str) -> ApiError:
    audit(conn, who.user_id, action, "scope", object_id, code)
    conn.commit()
    status = 404 if code == "scope_not_found" else 403
    return ApiError(status, code, "request is outside the approved scope", {"scope_check": code})


def module_available(state: Any, module: str) -> bool:
    s = state.registry.states.get(module)
    return s is not None and s.status.value == "available"


def usable_source(conn: sqlite3.Connection, state: Any, source_id: str) -> SourceConfig:
    try:
        cfg = load_source(conn, source_id)
    except SourceUnavailable as e:
        raise ApiError(424, e.code, "source is not configured") from None
    s = state.registry.states.get(cfg.kind)
    if s is None or s.status.value != "available":
        raise ApiError(424, "module_unavailable", "the source module for this source is not available",
                       {"module": cfg.kind, "status": s.status.value if s else "unknown"})
    return cfg


def adapter_for(state: Any, cfg: SourceConfig, subjects: tuple[str, ...], interval: Interval, run_id: str
                ) -> tuple[SourceAdapter, tuple[str, ...]]:
    try:
        directory = getattr(state, "identity_directory", None)
        refs = subject_refs(cfg, subjects, interval, directory)
        adapter = build_adapter(state.adapter_factory, cfg, state.settings, run_id=run_id)
    except SourceUnavailable as e:
        raise ApiError(424, e.code, "source cannot be used with its current configuration") from None
    return adapter, refs


def gate(conn: sqlite3.Connection, who: Principal, *, case_id: str, scope_id: str, subject_ids: tuple[str, ...],
         source_ids: tuple[str, ...], interval: Interval, action: str) -> Scope:
    """Case membership (404), then the approved scope must cover the whole request (403). Never widens."""
    load_in_scope(conn, who, "case", case_id, action=action)
    try:
        return check_scope(conn, scope_id, case_id=case_id, subject_ids=subject_ids, source_ids=source_ids,
                           interval=interval)
    except ScopeDenied as e:
        raise deny(conn, who, action, scope_id, e.code) from None


# Estimate ----------------------------------------------------------------------------------------------------

def source_failure(e: Exception) -> ApiError:
    code = getattr(e, "code", None) or getattr(e, "reason", None)
    if isinstance(e, TimeoutError):
        code = "timeout"
    return ApiError(502, "source_error", "the source request failed",
                    {"source_code": code if isinstance(code, str) else type(e).__name__})


def budget_notices(b: Budgets, rows: int | None, transfer: int | None) -> tuple[Notice, ...]:
    out = []
    if rows is not None and b.max_rows is not None and rows > b.max_rows:
        out.append(Notice(code="rows_over_budget", message="measured rows exceed the row budget; the run will "
                                                           "stop with partial results"))
    if transfer is not None and b.max_transfer_bytes_per_source is not None and \
            transfer > b.max_transfer_bytes_per_source:
        out.append(Notice(code="transfer_over_budget", message="measured transfer exceeds the transfer budget"))
    return tuple(out)


def estimate_source(conn: sqlite3.Connection, state: Any, who: Principal, cfg: SourceConfig,
                    subjects: tuple[str, ...], interval: Interval, budgets: Budgets,
                    action: str = "investigation.estimate") -> SourceEstimate:
    """Read-only estimate of one gated source: the adapter's own estimate, plus a daily aggregate when the source
    reports no row count and supports aggregation. Call only after `gate` and `usable_source`."""
    run_id = f"estimate-{hashlib.sha256(f'{who.user_id}|{datetime.now(UTC).isoformat()}'.encode()).hexdigest()[:16]}"
    adapter, refs = adapter_for(state, cfg, subjects, interval, run_id)
    audit(conn, who.user_id, action, "source", cfg.id, "granted")
    conn.commit()
    req = SourceRequest(run_id=run_id, source_id=cfg.id, subject_refs=refs, fields=RUN_FIELDS, interval=interval,
                        budget=budgets)

    async def bounded(coro):
        return await asyncio.wait_for(coro, SOURCE_TIMEOUT_SECONDS)

    async def measure():
        try:
            est = await bounded(adapter.estimate(req))
            rows, basis, truncated, warnings = est.rows, [est.basis], False, list(est.warnings)
            if rows is None and adapter.capabilities().aggregate:
                agg = await bounded(adapter.aggregate(AggregateRequest(**req.model_dump(), bucket="day")))
                truncated, warnings = agg.truncated, warnings + list(agg.warnings)
                counts = [b.count for b in agg.buckets]
                if counts and not truncated and all(c is not None for c in counts):
                    rows = sum(counts)
                    basis.append("daily aggregate over the scope")
            return est, rows, tuple(basis), truncated, tuple(warnings)
        finally:
            with contextlib.suppress(Exception):
                await adapter.cancel(run_id)

    try:
        est, rows, basis, truncated, warnings = asyncio.run(measure())
    except Exception as e:  # noqa: BLE001 - reported by code or type name only
        raise source_failure(e) from None
    warnings += budget_notices(budgets, rows, est.transfer_bytes)
    figures = {"rows": rows, "transfer_bytes": est.transfer_bytes, "queries": est.queries}
    return SourceEstimate(source_id=cfg.id, windows=len(day_windows(interval, cfg.id)), basis=basis,
                          unknown=tuple(k for k, v in figures.items() if v is None), truncated=truncated,
                          warnings=warnings, **figures)


# Launch ------------------------------------------------------------------------------------------------------

def available_modules(state: Any) -> tuple[str, ...]:
    """Modules a new plan freezes by default: core, plus each analysis module available now."""
    return ("core", *(m for m in ANALYSIS_MODULES if module_available(state, m)))


def launch_modules(conn: sqlite3.Connection, state: Any, user_id: str, idempotency_key: str) -> tuple[str, ...]:
    """Modules frozen into a new plan (`available_modules`). A repeated launch key keeps the modules recorded in
    its job, so a later module status change cannot turn a replay into a conflict."""
    existing = conn.execute("SELECT plan_json FROM jobs WHERE created_by = ? AND idempotency_key = ?",
                            (user_id, idempotency_key)).fetchone()
    if existing:
        return RunPlan.model_validate_json(existing["plan_json"]).modules
    return available_modules(state)


def queue_run(conn: sqlite3.Connection, case_id: str, plan: RunPlan, who: Principal, idempotency_key: str, *,
              kind: str) -> tuple[sqlite3.Row, bool]:
    """Create the job (draft -> estimated -> queued) for a gated plan. Returns (job row, created). Repeating the
    key with the same plan returns the existing job (created False); a different plan with the key is 409. No
    source is contacted here."""
    try:
        row, created = create_job(conn, case_id, plan, who.user_id, idempotency_key, kind=kind)
    except IdempotencyConflict:
        raise ApiError(409, "idempotency_conflict", "Idempotency-Key was used for a different request") from None
    if not created:
        return row, False
    set_state(conn, row["id"], JobState.estimated)
    row = set_state(conn, row["id"], JobState.queued, "test run" if plan.test else None)
    audit(conn, who.user_id, "job.create", "job", row["id"], "queued")
    return row, True
