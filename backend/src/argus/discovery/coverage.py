"""Coverage policies and per-stage accounting (08B).

    policy = resolve_policy(plan, cfg.coverage, review_configured)    # survey | deep | exhaustive | custom
    report = coverage_report(conn, job_id, plan, cfg, ...)            # stages, denominators, label, review counts

Policies (COVERAGE_VERSION) follow the 04B planner's analysis modes:
  survey      detail "aggregate": daily aggregate counts, no detailed scan (normalization not declared);
  deep        detail "nonzero": detailed scan of every day with a nonzero aggregate count (zero days measured);
  exhaustive  detail "all": detailed scan of every accessible day, whatever the count;
  custom      the deep planner behaviour with the site's explicit stage list (`CoverageConfig.custom_stages`).
Optional stages are declared when configured: exploration sampling and sequence mining (their configs), semantic
retrieval (custom only), LLM review (`DiscoveryConfig.review`).

Every stage reports units eligible (the denominator; None when unknown, never estimated), processed, sampled
(with the sampling method and seed), skipped by reason and truncation. Machine stages are retrieval,
normalization, features, baseline, change detection, candidate ranking, sequence mining and semantic retrieval.
Review stages (exploration sampling and LLM review) choose a bounded set for direct review by design: they are
reported separately and listed as sampled, and never count as machine processing.

Label: `exhaustive` only when the policy scans everything (detail "all"), declares every REQUIRED stage, the job
ended `complete`, and every declared machine stage processed all of its eligible units with a known denominator,
no sampling, no skips and no truncation. Anything else is `partial`, with every failing condition listed in
`reasons`. No other field of the report calls a run exhaustive (the requested policy is `policy.requested`).

The resolved policy is recorded once per job (discovery_coverage, kind "policy", expiring with the checkpoints)
by the background pass; before that the report shows the policy from the current configuration with
`policy_recorded` false.
"""

import json
import sqlite3
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Literal

from pydantic import Field, NonNegativeInt

from argus.contracts import AnalysisMode, Contract, RunPlan, config_hash
from argus.db import now_utc, retention_expiry, ts

from .exploration import ExplorationConfig, ExplorationSample
from .sequences import SequenceConfig, SequenceRun

COVERAGE_VERSION = "coverage/1"


class Stage(StrEnum):
    retrieval = "retrieval"
    normalization = "normalization"
    features = "features"
    baseline = "baseline"
    change_detection = "change_detection"
    candidate_ranking = "candidate_ranking"
    exploration_sampling = "exploration_sampling"
    sequence_mining = "sequence_mining"
    semantic_retrieval = "semantic_retrieval"
    llm_review = "llm_review"


REQUIRED = (Stage.retrieval, Stage.normalization, Stage.features, Stage.baseline, Stage.change_detection,
            Stage.candidate_ranking)
REVIEW_STAGES = frozenset({Stage.exploration_sampling, Stage.llm_review})
_DETAIL = {AnalysisMode.survey: "aggregate", AnalysisMode.deep: "nonzero", AnalysisMode.exhaustive: "all",
           AnalysisMode.custom: "nonzero"}


class CoverageConfig(Contract):
    """Site configuration of the optional 08B stages (P-007: no defaults beyond "not configured")."""

    exploration: ExplorationConfig | None = None
    sequences: SequenceConfig | None = None
    custom_stages: tuple[Stage, ...] | None = None  # the custom policy's declared stages; None: deep's


class CoveragePolicy(Contract):
    requested: AnalysisMode  # the plan's analysis mode, as approved (not a statement about the result)
    version: str
    detail: Literal["aggregate", "nonzero", "all"]
    stages: tuple[Stage, ...]
    exploration: ExplorationConfig | None
    sequences: SequenceConfig | None
    parameters_hash: str


def resolve_policy(plan: RunPlan, cfg: CoverageConfig | None, review_configured: bool) -> CoveragePolicy:
    cfg = cfg or CoverageConfig()
    mode = plan.analysis_mode
    if mode is AnalysisMode.custom and cfg.custom_stages is not None:
        stages = set(cfg.custom_stages)
    else:
        stages = set(REQUIRED) - ({Stage.normalization} if mode is AnalysisMode.survey else set())
        stages |= {s for s, on in ((Stage.exploration_sampling, cfg.exploration), (Stage.sequence_mining,
                                   cfg.sequences), (Stage.llm_review, review_configured)) if on}
    ordered = tuple(s for s in Stage if s in stages)
    params = {"requested": mode.value, "version": COVERAGE_VERSION, "detail": _DETAIL[mode],
              "stages": [s.value for s in ordered],
              "exploration": cfg.exploration.model_dump(mode="json") if cfg.exploration else None,
              "sequences": cfg.sequences.model_dump(mode="json") if cfg.sequences else None}
    return CoveragePolicy(requested=mode, version=COVERAGE_VERSION, detail=_DETAIL[mode], stages=ordered,
                          exploration=cfg.exploration, sequences=cfg.sequences, parameters_hash=config_hash(params))


# Stage accounts --------------------------------------------------------------------------------------------

class Sampling(Contract):
    method: str
    seed: int | None


class StageAccount(Contract):
    stage: Stage
    kind: Literal["machine", "review"]
    declared: bool
    unit: str
    state: Literal["complete", "partial", "sampled", "not_run", "unavailable", "not_declared"]
    eligible: NonNegativeInt | None = None  # denominator; None: unknown
    processed: NonNegativeInt = 0
    sampled: NonNegativeInt | None = None  # units chosen by a sampling policy; None: no sampling
    sampling: Sampling | None = None
    skipped: dict[str, int] = Field(default_factory=dict)  # reason -> units
    truncated: bool = False
    reason: str | None = None  # machine code for not_run / unavailable / unknown denominator

    @property
    def complete(self) -> bool:
        return (self.eligible is not None and self.processed == self.eligible and self.sampled is None
                and not any(self.skipped.values()) and not self.truncated)


def account(stage: Stage, declared: bool, unit: str, *, eligible: int | None = None, processed: int = 0,
            sampled: int | None = None, sampling: Sampling | None = None, skipped: dict[str, int] | None = None,
            truncated: bool = False, reason: str | None = None, state: str | None = None) -> StageAccount:
    kind = "review" if stage in REVIEW_STAGES else "machine"
    skipped = {k: v for k, v in (skipped or {}).items() if v}
    a = StageAccount(stage=stage, kind=kind, declared=declared, unit=unit, state="partial", eligible=eligible,
                     processed=processed, sampled=sampled, sampling=sampling, skipped=skipped, truncated=truncated,
                     reason=reason)
    if state is None:
        state = "sampled" if sampled is not None else "complete" if a.complete else "partial"
    if not declared and state == "not_run":
        state = "not_declared"
    return a.model_copy(update={"state": state})


def _day(text: str) -> date:
    return date.fromisoformat(text[:10])


def _plan_days(plan: RunPlan) -> list[tuple[date, datetime, datetime]]:
    out = []
    d = plan.interval.start.date()
    while (start := datetime(d.year, d.month, d.day, tzinfo=UTC)) < plan.interval.end:
        out.append((d, max(start, plan.interval.start), min(start + timedelta(days=1), plan.interval.end)))
        d += timedelta(days=1)
    return out


def _covers(spans: list[tuple[datetime, datetime]], lo: datetime, hi: datetime) -> bool:
    at = lo
    for a, b in sorted(spans):
        if a > at:
            break
        at = max(at, b)
    return at >= hi


def _pipeline_accounts(conn: sqlite3.Connection, job_id: str, plan: RunPlan, policy: CoveragePolicy
                       ) -> tuple[StageAccount, StageAccount, StageAccount, set[tuple[str, date]]]:
    """retrieval (source-days), normalization (events), features (subject-days) from committed checkpoints."""
    days = _plan_days(plan)
    cps = conn.execute("SELECT source_id, window_start, window_end, meta_json FROM checkpoints WHERE job_id = ? "
                       "AND (expires_at IS NULL OR expires_at > ?)", (job_id, ts(now_utc()))).fetchall()
    spans: dict[str, list[tuple[datetime, datetime]]] = defaultdict(list)
    retention: set[tuple[str, date]] = set()
    eligible_events: int | None = 0
    processed_events = 0
    skipped_events: Counter[str] = Counter()
    truncated = False
    unknown_reason = None
    for cp in cps:
        a, b = datetime.fromisoformat(cp["window_start"]), datetime.fromisoformat(cp["window_end"])
        spans[cp["source_id"]].append((a, b))
        meta = json.loads(cp["meta_json"] or "{}")
        if meta.get("before_retention"):
            retention.add((cp["source_id"], a.date()))
            continue
        events = meta.get("events")
        if meta.get("examined_by_aggregate"):
            if events is None:
                eligible_events, unknown_reason = None, unknown_reason or "aggregate_count_unknown"
            elif eligible_events is not None:
                eligible_events += events
            skipped_events["aggregate_only"] += events or 0
            continue
        invalid, rejected = meta.get("invalid_rows"), meta.get("source_rejected")
        processed_events += events or 0
        skipped_events["invalid_rows"] += invalid or 0
        if meta.get("truncated"):
            truncated = True
        if events is None or invalid is None or rejected is None or rejected > 0 or meta.get("truncated"):
            eligible_events = None
            unknown_reason = unknown_reason or ("window_truncated" if meta.get("truncated") else
                                                "source_rejected_rows" if rejected else "window_counts_not_recorded")
        elif eligible_events is not None:
            eligible_events += events + invalid
    covered: set[tuple[str, date]] = set()
    not_committed = 0
    for source in plan.source_ids:
        for d, lo, hi in days:
            if (source, d) in retention:
                continue
            if _covers(spans[source], lo, hi):
                covered.add((source, d))
            else:
                not_committed += 1
    retrieval = account(Stage.retrieval, Stage.retrieval in policy.stages, "source_days",
                        eligible=len(plan.source_ids) * len(days), processed=len(covered),
                        skipped={"before_retention": len(retention), "not_committed": not_committed})
    if not_committed:
        eligible_events, unknown_reason = None, unknown_reason or "days_not_committed"
    normalization = account(Stage.normalization, Stage.normalization in policy.stages, "events",
                            eligible=eligible_events, processed=processed_events, skipped=dict(skipped_events),
                            truncated=truncated, reason=unknown_reason if eligible_events is None else None)
    # features: subject-days of committed windows (05C per-subject coverage)
    rows = conn.execute("SELECT source_id, window_start, subject_ref, state, reason FROM checkpoint_subjects "
                        "WHERE job_id = ?", (job_id,)).fetchall()
    by_day: dict[tuple[str, str, date], list[tuple[str, str | None]]] = defaultdict(list)
    subjects: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        by_day[(r["source_id"], r["subject_ref"], _day(r["window_start"]))].append((r["state"], r["reason"]))
        subjects[r["source_id"]].add(r["subject_ref"])
    skipped: Counter[str] = Counter()
    processed = 0
    for (source, _, d), states in by_day.items():
        bad = next((s for s in states if s[0] != "examined"), None)
        if bad is None and (source, d) in covered:
            processed += 1
        elif bad is not None:
            skipped[f"{bad[0]}:{bad[1]}" if bad[1] else bad[0]] += 1
        else:
            skipped["partial_day"] += 1
    known = bool(cps) and all(subjects[s] for s in plan.source_ids)
    eligible = sum(len(subjects[s]) for s in plan.source_ids) * len(days) if known else None
    if eligible is not None:
        skipped["not_committed"] += max(eligible - processed - sum(skipped.values()), 0)
    features = account(Stage.features, Stage.features in policy.stages, "subject_days", eligible=eligible,
                       processed=processed, skipped=dict(skipped),
                       reason=None if known else "subject_coverage_not_recorded")
    return retrieval, normalization, features, covered


def _analysis_accounts(conn: sqlite3.Connection, job_id: str, policy: CoveragePolicy, cfg, candidates_state: str,
                       windows_total: int | None) -> list[StageAccount]:
    from argus.analytics.store import load as load_analytics

    run = load_analytics(conn, job_id)
    declared = policy.stages
    if run is None or run.status != "stored":
        why = "not_run" if run is None else run.status
        state = "unavailable" if why == "expired" else "not_run"
        return [account(s, s in declared, u, reason=why, state=state)
                for s, u in ((Stage.baseline, "series_days"), (Stage.change_detection, "series_days"),
                             (Stage.candidate_ranking, "series_days"))]
    labels = dict(conn.execute("SELECT label, count(*) FROM analytics_deviations WHERE job_id = ? AND "
                               "(expires_at IS NULL OR expires_at > ?) GROUP BY label", (job_id, ts(now_utc()))))
    total, gaps = sum(labels.values()), labels.get("excluded_gap", 0)
    baseline = account(Stage.baseline, Stage.baseline in declared, "series_days", eligible=total,
                       processed=total - gaps, skipped={"excluded_gap": gaps})
    # change detection reads every baseline series (06B); it is either configured for the job or not run
    if run.changes is None:
        changes = account(Stage.change_detection, Stage.change_detection in declared, "series_days",
                          reason="not_configured", state="not_run")
    else:
        changes = account(Stage.change_detection, Stage.change_detection in declared, "series_days",
                          eligible=baseline.processed, processed=baseline.processed)
    if cfg is None or candidates_state != "available":
        ranking = account(Stage.candidate_ranking, Stage.candidate_ranking in declared, "series_days",
                          reason="config_unset" if cfg is None else candidates_state, state="not_run")
    else:
        cut = 0 if windows_total is None else max(windows_total - cfg.max_candidates, 0)
        ranking = account(Stage.candidate_ranking, Stage.candidate_ranking in declared, "series_days",
                          eligible=total, processed=total, truncated=cut > 0,
                          reason="max_candidates" if cut else None)
    return [baseline, changes, ranking]


# Review counts ---------------------------------------------------------------------------------------------

class ReviewCounts(Contract):
    """Direct model review, reported apart from machine processing."""

    label: Literal["candidate", "exploration"]
    eligible: int | None  # windows a model may review (review bound); None: review not configured or unknown
    reviewed: int  # windows with a complete model review
    not_complete: dict[str, int]  # stored state -> windows
    events_shown_to_model: int  # events the model retrieved in complete reviews (07B events_retrieved)


class MachineCounts(Contract):
    events_eligible: int | None
    events_processed: int  # events normalized by the detailed pipeline
    events_counted_by_aggregate: int  # events counted by source aggregates only (never normalized)
    subject_days_eligible: int | None
    subject_days_processed: int


class CoverageReport(Contract):
    job_id: str
    job_state: str
    policy: CoveragePolicy
    policy_recorded: bool
    label: Literal["exhaustive", "partial"]
    policy_complete: bool  # every declared machine stage processed all of its eligible units
    reasons: tuple[str, ...]  # why the label is partial
    sampled_stages: tuple[Stage, ...]
    stages: tuple[StageAccount, ...]
    machine: MachineCounts
    model_review: tuple[ReviewCounts, ...]


def label(policy: CoveragePolicy, job_state: str, stages: tuple[StageAccount, ...]
          ) -> tuple[Literal["exhaustive", "partial"], bool, tuple[str, ...]]:
    """(label, policy complete, reasons). See the module docstring for the rule."""
    reasons = []
    if policy.detail != "all":
        reasons.append(f"policy_not_exhaustive:{policy.requested.value}")
    reasons += [f"stage_not_declared:{s.value}" for s in REQUIRED if s not in policy.stages]
    if job_state != "complete":
        reasons.append(f"job_state:{job_state}")
    failing = []
    for a in stages:
        if not a.declared or a.kind == "review":
            continue
        if a.state in ("not_run", "unavailable"):
            failing.append(f"stage_{a.state}:{a.stage.value}:{a.reason or 'unknown'}")
            continue
        if a.eligible is None:
            failing.append(f"unknown_denominator:{a.stage.value}:{a.reason or 'unknown'}")
        if a.sampled is not None:
            failing.append(f"sampled:{a.stage.value}")
        if a.truncated:
            failing.append(f"truncated:{a.stage.value}")
        failing += [f"skipped:{a.stage.value}:{k}={v}" for k, v in sorted(a.skipped.items())]
        if a.eligible is not None and a.processed < a.eligible and not a.skipped:
            failing.append(f"incomplete:{a.stage.value}:{a.processed}/{a.eligible}")
    reasons += failing
    return ("partial" if reasons else "exhaustive"), not failing, tuple(reasons)


# Recorded records ------------------------------------------------------------------------------------------

def save_record(conn: sqlite3.Connection, job_id: str, kind: str, record: Contract) -> None:
    conn.execute("INSERT INTO discovery_coverage (job_id, kind, record_json, recorded_at, expires_at) "
                 "VALUES (?, ?, ?, ?, ?) ON CONFLICT (job_id, kind) DO UPDATE SET record_json = excluded.record_json, "
                 "recorded_at = excluded.recorded_at, expires_at = excluded.expires_at",
                 (job_id, kind, record.model_dump_json(), ts(now_utc()), retention_expiry(conn, "checkpoints")))


def load_record[T: Contract](conn: sqlite3.Connection, job_id: str, kind: str, cls: type[T]) -> T | None:
    row = conn.execute("SELECT record_json FROM discovery_coverage WHERE job_id = ? AND kind = ? AND "
                       "(expires_at IS NULL OR expires_at > ?)", (job_id, kind, ts(now_utc()))).fetchone()
    return None if row is None else cls.model_validate_json(row[0])


def _exploration_account(policy: CoveragePolicy, sample: ExplorationSample | None) -> StageAccount:
    declared = Stage.exploration_sampling in policy.stages
    if sample is None:
        return account(Stage.exploration_sampling, declared, "subject_days", state="not_run" if declared else
                       "not_declared", reason="not_drawn" if declared else None)
    return account(Stage.exploration_sampling, declared, "subject_days", eligible=sample.eligible,
                   processed=len(sample.windows), sampled=len(sample.windows),
                   sampling=Sampling(method=sample.method, seed=sample.seed),
                   skipped={"candidate_window": sample.excluded_candidate,
                            "not_examined": sample.excluded_not_examined,
                            "below_min_events": sample.excluded_below_min_events})


def _sequence_account(policy: CoveragePolicy, run: SequenceRun | None) -> StageAccount:
    declared = Stage.sequence_mining in policy.stages
    if run is None:
        return account(Stage.sequence_mining, declared, "days", state="not_run" if declared else "not_declared",
                       reason="not_requested" if declared else None)
    sel = run.selection
    reads = Counter(r.state for r in run.reads)
    return account(Stage.sequence_mining, declared, "days", eligible=sel.eligible, processed=reads["mined"],
                   sampled=len(sel.selected) if sel.sampled else None,
                   sampling=Sampling(method=sel.method, seed=sel.seed) if sel.sampled else None,
                   skipped={"unavailable": reads["unavailable"], "outside_scope": reads["outside_scope"],
                            "unresolved_events": run.unresolved_events},
                   truncated=bool(reads["truncated"]) or any(s.rare_truncated for s in run.subjects),
                   reason="max_events_per_day" if reads["truncated"] else None)


def _review_counts(conn: sqlite3.Connection, job_id: str, cfg, n_candidates: int,
                   sample: ExplorationSample | None) -> tuple[ReviewCounts, ...]:
    from .review import load_reviews

    by: dict[str, list] = {"candidate": [], "exploration": []}
    for r in load_reviews(conn, job_id).values():
        by[r.kind].append(r)
    review_on = cfg is not None and cfg.review is not None
    bounds = {"candidate": min(cfg.review_top_k, n_candidates) if review_on else None,
              "exploration": min(sample.config.review_max, len(sample.windows))
              if review_on and sample is not None else None}
    out = []
    for kind, items in by.items():
        done = [r for r in items if r.state == "complete"]
        out.append(ReviewCounts(label=kind, eligible=bounds[kind], reviewed=len(done),
                                not_complete=dict(Counter(r.state for r in items if r.state != "complete")),
                                events_shown_to_model=sum(r.draft.events_retrieved for r in done if r.draft)))
    return tuple(out)


def _llm_account(policy: CoveragePolicy, counts: tuple[ReviewCounts, ...]) -> StageAccount:
    declared = Stage.llm_review in policy.stages
    if not declared:
        return account(Stage.llm_review, False, "windows", state="not_declared", reason="review_unset")
    bounds = [c.eligible for c in counts]
    eligible = None if any(b is None for b in bounds) else sum(bounds)
    return account(Stage.llm_review, True, "windows", eligible=eligible, processed=sum(c.reviewed for c in counts),
                   sampled=sum(c.reviewed + sum(c.not_complete.values()) for c in counts),
                   sampling=Sampling(method="review_bound", seed=None),
                   skipped={f"{c.label}:{k}": v for c in counts for k, v in c.not_complete.items()})


def coverage_report(conn: sqlite3.Connection, job_id: str, plan: RunPlan, job_state: str, cfg,
                    semantic_reason: str | None) -> CoverageReport:
    """The job's coverage under its policy (recorded, else resolved from `cfg`, a DiscoveryConfig or None).
    `semantic_reason`: why semantic retrieval is unavailable (None: available)."""
    from .background import count_windows, load_candidates

    recorded = load_record(conn, job_id, "policy", CoveragePolicy)
    policy = recorded or resolve_policy(plan, cfg.coverage if cfg else None, bool(cfg and cfg.review))
    retrieval, normalization, features, _ = _pipeline_accounts(conn, job_id, plan, policy)
    state, candidates = load_candidates(conn, job_id, cfg) if cfg else ("config_unset", ())
    total = count_windows(conn, job_id, cfg) if cfg and state == "available" else None
    sample = load_record(conn, job_id, "exploration", ExplorationSample)
    sequences = load_record(conn, job_id, "sequences", SequenceRun)
    sem_declared = Stage.semantic_retrieval in policy.stages
    semantic = account(Stage.semantic_retrieval, sem_declared, "events", state="unavailable" if semantic_reason
                       else "not_run" if sem_declared else "not_declared", reason=semantic_reason)
    counts = _review_counts(conn, job_id, cfg, len(candidates), sample)
    stages = (retrieval, normalization, features,
              *_analysis_accounts(conn, job_id, policy, cfg, state, total),
              _exploration_account(policy, sample), _sequence_account(policy, sequences), semantic,
              _llm_account(policy, counts))
    lab, complete, reasons = label(policy, job_state, stages)
    machine = MachineCounts(events_eligible=normalization.eligible, events_processed=normalization.processed,
                            events_counted_by_aggregate=normalization.skipped.get("aggregate_only", 0),
                            subject_days_eligible=features.eligible, subject_days_processed=features.processed)
    return CoverageReport(job_id=job_id, job_state=job_state, policy=policy, policy_recorded=recorded is not None,
                          label=lab, policy_complete=complete, reasons=reasons,
                          sampled_stages=tuple(a.stage for a in stages if a.sampled is not None), stages=stages,
                          machine=machine, model_review=counts)
