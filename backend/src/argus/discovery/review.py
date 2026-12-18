"""On-demand model review of one candidate (08A) through a 07B scoped evidence session, and its job-scoped storage.

The question is ARGUS-authored from the candidate's numbers (dates, source ids, feature names, robust z, absolute
change, gap days); record values such as action names or keys never enter it. The evidence scope is the run's
frozen scope narrowed to the window plus `review_context_days` on each side (never widened). Stored reviews
expire with the run's checkpoints (migration 0009); a review that could not run stores only a machine code.
"""

import dataclasses
import sqlite3
from datetime import timedelta
from typing import Literal

from argus.contracts import Contract, Interval, UtcDatetime
from argus.db import now_utc, retention_expiry, ts
from argus.inference.scoped import PROMPT_VERSION, EvidenceScope, FindingDraft, investigate
from argus.inference.service import Inference

from .candidates import Candidate, DiscoveryConfig

QUESTION_VERSION = "discovery.review/1"


class Review(Contract):
    candidate_id: str
    period: Interval
    state: Literal["complete", "failed", "unavailable"]
    reason: str | None = None  # machine code when not complete
    draft: FindingDraft | None = None
    reviewed_at: UtcDatetime


def review_interval(c: Candidate, run: Interval, context_days: int) -> Interval:
    pad = timedelta(days=context_days)
    return Interval(start=max(c.period.start - pad, run.start), end=min(c.period.end + pad, run.end))


def _num(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.3g}"


def question(c: Candidate, interval: Interval) -> str:
    lines = [
        (f"Review period [{c.period.start.isoformat()}, {c.period.end.isoformat()}) for the subject under review. "
         f"You may read events in [{interval.start.isoformat()}, {interval.end.isoformat()})."),
        "Statistical reasons this period was ranked for review (computed by ARGUS, not record content):",
    ]
    for s in c.signals:
        lines.append(f"- {s.day.isoformat()} source {s.source_id} feature {s.feature.value}: value {_num(s.value)}, "
                     f"baseline median {_num(s.baseline_median)} over {s.support} comparable days, "
                     f"robust z {_num(s.robust_z)}, absolute change {_num(s.abs_change)} ({s.label.value})")
    for m in c.change_points:
        lines.append(f"- level change from {m.day.isoformat()} source {m.source_id} feature {m.feature.value}: "
                     f"absolute change {_num(m.abs_change)}, effect {_num(m.effect)}")
    for g in c.coverage.gap_days:
        lines.append(f"- coverage gap {g.day.isoformat()} source {g.source_id}: {g.reason or 'unknown'}")
    lines.append(
        "Retrieve the relevant events and draft a finding: describe what the records show in this period (context), "
        "list the evidence that is missing to explain it, and give legitimate (benign) explanations. Cite events "
        "for every observed claim. If the records do not support a claim, return no claims.")
    return "\n".join(lines)


async def review(inference: Inference, scope: EvidenceScope, c: Candidate, cfg: DiscoveryConfig) -> FindingDraft:
    """Run one bounded scoped session over the candidate window. Raises InferenceError subclasses unchanged."""
    if cfg.review is None:
        raise ValueError("model review is not configured")
    interval = review_interval(c, scope.interval, cfg.review_context_days)
    narrowed = dataclasses.replace(scope, interval=interval)
    return await investigate(inference, narrowed, question(c, interval), cfg.review,
                             prompt_version=f"{PROMPT_VERSION}+{QUESTION_VERSION}")


def save_review(conn: sqlite3.Connection, job_id: str, r: Review) -> None:
    conn.execute(
        "INSERT INTO discovery_reviews (job_id, candidate_id, state, reason, review_json, reviewed_at, expires_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (job_id, candidate_id) DO UPDATE SET state = excluded.state, "
        "reason = excluded.reason, review_json = excluded.review_json, reviewed_at = excluded.reviewed_at, "
        "expires_at = excluded.expires_at",
        (job_id, r.candidate_id, r.state, r.reason, r.model_dump_json(), ts(r.reviewed_at),
         retention_expiry(conn, "checkpoints")))


def load_reviews(conn: sqlite3.Connection, job_id: str) -> dict[str, Review]:
    rows = conn.execute("SELECT review_json FROM discovery_reviews WHERE job_id = ? AND "
                        "(expires_at IS NULL OR expires_at > ?)", (job_id, ts(now_utc())))
    return {(r := Review.model_validate_json(raw)).candidate_id: r for (raw,) in rows}
