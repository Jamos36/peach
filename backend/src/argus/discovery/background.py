"""Candidate loading shared by the API and the job, and the background model-review pass (07C).

    state, candidates = load_candidates(conn, job_id, cfg)          # from the job's stored, unexpired analytics
    runner = with_review(runner, db, settings, config=..., inference=...)   # job kind wiring (jobs/runners.py)

The background pass runs after the job's windows and analytics, only when the frozen plan lists the "discovery"
module. It first records the job's coverage policy and, when exploration is configured (08B), draws and records the
exploration sample (statistics only, no model). With model review configured (`DiscoveryConfig.review`) it then
reviews the top-K candidates and the first `review_max` exploration windows (stored with label `exploration`) at
background priority, charged to the job's inference budget (durable `job_usage`):
- a candidate with a stored complete review for the same key (argus.discovery.review) is skipped: a resumed job
  never calls the model twice for it and never resets the spent budget;
- an unavailable model (no route, connection, timeout, 5xx/429) stores `unavailable` and ends the pass; the
  job outcome stays as the pipeline left it, so timeline and statistics are unaffected;
- a spent budget stops the job as partial (`inference_budget_exhausted`); cancel, worker stop and a lost lease
  cancel the queued and running calls and stop the job with the worker's own signal; a busy or full queue
  leaves the remaining candidates for on-demand review (logged, outcome unchanged).
"""

import logging
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from argus import perf
from argus.analytics import Deviation
from argus.analytics.store import load as load_analytics
from argus.analytics.store import query_changes
from argus.cases.scopes import ScopeDenied
from argus.contracts import RunPlan
from argus.db import Database, list_sources, now_utc, ts
from argus.inference.errors import (
    InferenceBudgetExhausted,
    InferenceBusy,
    InferenceCancelled,
    InferenceError,
    InferenceLimitsUnset,
    InferenceQueueFull,
    ModelRouteUnavailable,
)
from argus.inference.scheduler import CallContext, JobBudget, Scheduler, UsageLedger, run_for_job, shared
from argus.inference.scoped import EvidenceScope, open_scope
from argus.inference.service import Inference
from argus.jobs.binding import AdapterFactory, DirectoryProvider, SourceUnavailable, default_factory
from argus.settings import Settings
from argus.worker import BudgetExhausted, JobContext, JobStop, Outcome, Runner

from .candidates import Candidate, DiscoveryConfig, rank, windows
from .coverage import resolve_policy, save_record
from .exploration import ExplorationSample, ExplorationWindow, draw, subject_units
from .review import Review, load_reviews, review, review_key, save_review

log = logging.getLogger(__name__)

# shortcut: change points are bounded per series by ChangeConfig.max_change_points; page if jobs grow past this.
MAX_CHANGE_POINTS = 100_000
TRANSIENT = (InferenceBusy, InferenceCancelled, InferenceQueueFull)  # not a review outcome: never stored


def _deviations(conn: sqlite3.Connection, job_id: str, cfg: DiscoveryConfig) -> list[Deviation]:
    """Stored, unexpired deviations that can qualify (or mark a gap); the rest never reach Python."""
    rows = conn.execute(
        "SELECT record_json FROM analytics_deviations WHERE job_id = ? AND (expires_at IS NULL OR expires_at > ?) "
        "AND (label IN ('excluded_gap', 'flat_baseline', 'limited_support') OR "
        "(label = 'scored' AND abs(robust_z) >= ?))", (job_id, ts(now_utc()), cfg.min_robust_z))
    return [Deviation.model_validate_json(raw) for (raw,) in rows]


def _lineage(conn: sqlite3.Connection) -> dict[str, str]:
    return {c.id: v for c in list_sources(conn) if isinstance(v := c.options.get("derived_from"), str)}


def load_candidates(conn: sqlite3.Connection, job_id: str, cfg: DiscoveryConfig
                    ) -> tuple[str, tuple[Candidate, ...]]:
    """(state, ranked candidates). State: available, or the analytics run status (not_run, expired, failed...)."""
    run = load_analytics(conn, job_id)
    if run is None:
        return "not_run", ()
    if run.status != "stored":
        return run.status, ()
    _, changes = query_changes(conn, job_id, limit=MAX_CHANGE_POINTS)
    return "available", rank(job_id, _deviations(conn, job_id, cfg), changes, cfg, derived_from=_lineage(conn))


def count_windows(conn: sqlite3.Connection, job_id: str, cfg: DiscoveryConfig) -> int:
    """Candidate windows before the max_candidates bound (stored analytics assumed)."""
    _, changes = query_changes(conn, job_id, limit=MAX_CHANGE_POINTS)
    return len(windows(job_id, _deviations(conn, job_id, cfg), changes, cfg, derived_from=_lineage(conn)))


def error_state(e: InferenceError) -> str:
    """Stored review state for a model error: unavailable (no usable route or the endpoint is down) or failed."""
    unusable = isinstance(e, ModelRouteUnavailable | InferenceLimitsUnset)
    return "unavailable" if unusable or e.fallback_eligible else "failed"


@dataclass
class ReviewPass:
    state: str  # available, or why no candidate could be reviewed (analytics state, scope or source code)
    reviewed: int = 0
    reused: int = 0  # stored complete reviews with the same key: no model call
    not_complete: dict[str, int] = field(default_factory=dict)  # stored state -> count


async def review_job(db: Database, job_id: str, cfg: DiscoveryConfig, inference: Inference,
                     scope_opener: Callable[[], EvidenceScope], call: CallContext,
                     exploration: Sequence[ExplorationWindow] = ()) -> ReviewPass:
    """Review the job's top-K candidates, then the given exploration windows, that have no reusable stored review.
    Raises InferenceBudgetExhausted and InferenceCancelled (after storing what finished); other model errors are
    stored per window. An unavailable model ends the pass (statistics stand on their own)."""
    with db.transaction() as conn:
        state, candidates = load_candidates(conn, job_id, cfg)
        stored = load_reviews(conn, job_id)
    out = ReviewPass(state)
    if state != "available":
        return out
    items: list[Candidate | ExplorationWindow] = [c for c in candidates if c.rank <= cfg.review_top_k]
    items += list(exploration)
    scope: EvidenceScope | None = None

    def save(item: Candidate | ExplorationWindow, r_state: str, pv: str, fp: str, reason=None, draft=None) -> None:
        explore = isinstance(item, ExplorationWindow)
        r = Review(candidate_id=item.window_id if explore else item.candidate_id,
                   kind="exploration" if explore else "candidate", period=item.period, state=r_state, reason=reason,
                   draft=draft, reviewed_at=datetime.now(UTC), prompt_version=pv, fingerprint=fp)
        with db.transaction() as conn:
            save_review(conn, job_id, r)

    try:
        for item in items:
            if scope is None:
                try:
                    scope = scope_opener()
                except (ScopeDenied, SourceUnavailable) as e:
                    out.state = e.code
                    return out
            pv, fp = review_key(scope, item, cfg)
            prior = stored.get(item.window_id if isinstance(item, ExplorationWindow) else item.candidate_id)
            if prior is not None and prior.reusable(pv, fp):
                out.reused += 1
                continue
            try:
                draft = await review(inference, scope, item, cfg, call=call)
            except TRANSIENT:
                raise
            except InferenceBudgetExhausted as e:
                save(item, "failed", pv, fp, e.code)
                out.not_complete["failed"] = out.not_complete.get("failed", 0) + 1
                raise
            except InferenceError as e:
                st = error_state(e)
                save(item, st, pv, fp, e.code)
                out.not_complete[st] = out.not_complete.get(st, 0) + 1
                if st == "unavailable":
                    break  # the model is down: statistics stand on their own
                continue
            save(item, "complete", pv, fp, draft=draft)
            out.reviewed += 1
    finally:
        if scope is not None:
            await scope.release()
    return out


def record_coverage(db: Database, job_id: str, plan: RunPlan, cfg: DiscoveryConfig) -> ExplorationSample | None:
    """Record the job's resolved coverage policy and (when configured and candidates are available) draw and record
    its exploration sample. Deterministic: the same data and seed give the same sample on every pass."""
    with db.transaction() as conn:
        return record_in(conn, job_id, plan, cfg)


def record_in(conn: sqlite3.Connection, job_id: str, plan: RunPlan, cfg: DiscoveryConfig) -> ExplorationSample | None:
    save_record(conn, job_id, "policy", resolve_policy(plan, cfg.coverage, cfg.review is not None))
    exp = cfg.coverage.exploration if cfg.coverage else None
    if exp is None:
        return None
    state, candidates = load_candidates(conn, job_id, cfg)
    if state != "available":
        return None
    units, not_examined = subject_units(conn, job_id)
    sample = draw(job_id, plan.run_id, units, not_examined, candidates, exp)
    save_record(conn, job_id, "exploration", sample)
    return sample


def with_review(runner: Runner, db: Database, settings: Settings, *, config: Callable[[], DiscoveryConfig | None],
                inference: Callable[[sqlite3.Connection], Inference] | None = None,
                factory: AdapterFactory = default_factory, directory: DirectoryProvider | None = None,
                scheduler: Scheduler | None = None, poll_seconds: float | None = None) -> Runner:
    """Run `runner`, then the background review pass (see the module docstring). Stop signals propagate; any
    other review error is logged by type name and leaves the pipeline outcome unchanged."""
    poll = poll_seconds if poll_seconds is not None else max(settings.worker_lease_seconds / 3, 0.05)

    def run(ctx: JobContext) -> Outcome:
        outcome = runner.run(ctx)
        cfg = config()
        if "discovery" not in ctx.plan.modules or cfg is None:
            return outcome
        sample = None
        try:
            sample = record_coverage(db, ctx.job_id, ctx.plan, cfg)
        except JobStop:
            raise
        except Exception as e:  # noqa: BLE001 - recorded by type name; the pipeline outcome stays valid
            ctx.log("discovery.coverage_failed", error_type=type(e).__name__)
        explore = sample.windows[:sample.config.review_max] if sample else ()
        if cfg.review is None or (cfg.review_top_k == 0 and not explore):
            return outcome
        sched = scheduler or shared()
        with db.transaction() as conn:
            case_id = conn.execute("SELECT case_id FROM jobs WHERE id = ?", (ctx.job_id,)).fetchone()[0]
            svc = inference(conn) if inference else Inference.from_db(conn, settings, scheduler=sched)
        call = CallContext.background(ctx.job_id, UsageLedger(db, ctx.job_id, JobBudget.from_plan(ctx.plan)))

        def opener() -> EvidenceScope:
            with db.transaction() as conn:
                return open_scope(conn, ctx.plan, case_id, settings, factory=factory, directory=directory,
                                  job_id=ctx.job_id)

        try:
            with perf.measure("discovery.review"):  # 19A: background review pass (model calls timed separately)
                result = run_for_job(sched, ctx.job_id, lambda: ctx.cancelled,
                                     lambda: review_job(db, ctx.job_id, cfg, svc, opener, call, explore),
                                     poll_seconds=poll)
        except InferenceBudgetExhausted:
            raise BudgetExhausted("inference_budget_exhausted") from None
        except TRANSIENT as e:
            ctx.raise_if_cancelled()  # cancel, worker stop or lost lease: the worker's own outcome
            ctx.log("discovery.review_deferred", error_code=e.code)  # left for on-demand review or a resume
            return outcome
        except JobStop:
            raise
        except Exception as e:  # noqa: BLE001 - recorded by type name; the pipeline outcome stays valid
            ctx.log("discovery.review_failed", error_type=type(e).__name__)
            return outcome
        ctx.log("discovery.reviewed", state=result.state, count=result.reviewed, skipped=result.reused)
        return outcome

    return Runner(run=run, needs_scratch=runner.needs_scratch)
