"""Shadow evaluation: every revision approved for shadow (approval bound to its hash) runs on each completed job's
stored outputs, inside the job after analytics and discovery (`with_shadow`, wired in argus.jobs.runners).

Recorded per revision: one row per job (idempotent: a resumed job is not counted twice), counts per day (matches,
would-be alerts, duplicates, cooldown suppressions) and at most SAMPLES_PER_DAY references per day. Nothing else
accumulates: suppressed matches are counts, never a queue. Cooldown state is the subject's last would-be alert
day. Shadow never creates an alert, never calls a publisher and never notifies anyone; a failure is logged by
type name and leaves the job outcome unchanged.
"""

import json
import logging
import sqlite3
from collections.abc import Callable
from datetime import date

from argus.contracts import Contract, UtcDatetime
from argus.db import Database, now_utc, ts
from argus.worker import JobContext, JobStop, Outcome, Runner

from .evaluate import evaluate, fire
from .facts import job_facts
from .model import kinds
from .replay import counts_by_day
from .store import Revision, shadow_revisions

log = logging.getLogger(__name__)

SAMPLES_PER_DAY = 20


def _record_run(conn: sqlite3.Connection, rev: Revision, job_id: str, state: str, reason: str | None = None,
                **counts: int) -> None:
    conn.execute("INSERT INTO rule_shadow_runs (rule_id, revision, job_id, revision_hash, state, reason, matches, "
                 "would_alert, duplicates, cooled, evaluated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (rev.rule_id, rev.revision, job_id, rev.content_hash, state, reason, counts.get("matches", 0),
                  counts.get("would_alert", 0), counts.get("duplicates", 0), counts.get("cooled", 0),
                  ts(now_utc())))


def evaluate_job(conn: sqlite3.Connection, job_id: str, discovery_config=None) -> int:
    """Evaluate every shadow revision on the job. Returns the number of revisions evaluated now."""
    revs = [r for r in shadow_revisions(conn) if not conn.execute(
        "SELECT 1 FROM rule_shadow_runs WHERE rule_id = ? AND revision = ? AND job_id = ?",
        (r.rule_id, r.revision, job_id)).fetchone()]
    if not revs:
        return 0
    jf = job_facts(conn, job_id, discovery_config)
    if jf.state != "available":
        return 0  # no stored analytics (yet): nothing recorded, so a resumed job is evaluated once it has them
    for rev in revs:
        missing = sorted(kinds(rev.definition.condition) - jf.kinds)
        if missing:
            _record_run(conn, rev, job_id, "inputs_unavailable", ",".join(missing))
            continue
        matches = evaluate(rev.definition.condition, jf.facts)
        last = {r["subject_ref"]: date.fromisoformat(r["last_day"]) for r in conn.execute(
            "SELECT subject_ref, last_day FROM rule_shadow_cooldowns WHERE rule_id = ? AND revision = ?",
            (rev.rule_id, rev.revision))}
        firing = fire(rev.definition, matches, last)
        for subject, day in firing.last_fired.items():
            if last.get(subject) != day:
                conn.execute("INSERT INTO rule_shadow_cooldowns (rule_id, revision, subject_ref, last_day, job_id) "
                             "VALUES (?, ?, ?, ?, ?) ON CONFLICT (rule_id, revision, subject_ref) DO UPDATE SET "
                             "last_day = excluded.last_day, job_id = excluded.job_id",
                             (rev.rule_id, rev.revision, subject, day.isoformat(), job_id))
        for day, c in counts_by_day(firing, matches).items():
            conn.execute("INSERT INTO rule_shadow_days (rule_id, revision, day, matches, would_alert, duplicates, "
                         "cooled) VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (rule_id, revision, day) DO UPDATE SET "
                         "matches = matches + excluded.matches, would_alert = would_alert + excluded.would_alert, "
                         "duplicates = duplicates + excluded.duplicates, cooled = cooled + excluded.cooled",
                         (rev.rule_id, rev.revision, day.isoformat(), c["matches"], c["would_alert"],
                          c["duplicates"], c["cooled"]))
        for m in firing.fired:
            kept = conn.execute("SELECT count(*) FROM rule_shadow_samples WHERE rule_id = ? AND revision = ? "
                                "AND day = ?", (rev.rule_id, rev.revision, m.day.isoformat())).fetchone()[0]
            if kept < SAMPLES_PER_DAY:
                conn.execute("INSERT INTO rule_shadow_samples (rule_id, revision, day, job_id, subject_ref, "
                             "refs_json) VALUES (?, ?, ?, ?, ?, ?)", (rev.rule_id, rev.revision, m.day.isoformat(),
                                                                      job_id, m.subject_ref, json.dumps(m.refs)))
        _record_run(conn, rev, job_id, "evaluated", None, matches=len(matches), would_alert=len(firing.fired),
                    duplicates=len(firing.duplicates), cooled=len(firing.cooled))
    return len(revs)


def with_shadow(runner: Runner, db: Database, discovery_config: Callable[[], object] | None = None) -> Runner:
    """Run `runner` (pipeline, analytics, discovery), then shadow-evaluate the job's stored outputs."""

    def run(ctx: JobContext) -> Outcome:
        outcome = runner.run(ctx)
        try:
            with db.transaction() as conn:
                n = evaluate_job(conn, ctx.job_id, discovery_config() if discovery_config else None)
            if n:
                ctx.log("rules.shadow", revisions=n)
        except JobStop:
            raise
        except Exception as e:  # noqa: BLE001 - shadow results are optional; the job outcome stands
            ctx.log("rules.shadow_failed", error_type=type(e).__name__)
        return outcome

    return Runner(run=run, needs_scratch=runner.needs_scratch)


# Reading -----------------------------------------------------------------------------------------------------

class ShadowDay(Contract):
    day: date
    matches: int
    would_alert: int
    duplicates: int
    cooled: int


class ShadowSample(Contract):
    day: date
    job_id: str
    subject_ref: str
    refs: tuple[str, ...]


class ShadowRun(Contract):
    job_id: str
    revision_hash: str
    state: str
    reason: str | None
    matches: int
    would_alert: int
    duplicates: int
    cooled: int
    evaluated_at: UtcDatetime


class ShadowResults(Contract):
    rule_id: str
    revision: int
    runs: tuple[ShadowRun, ...]  # runs of the reader's cases only
    days: tuple[ShadowDay, ...]  # all evaluated runs (counts only)
    samples: tuple[ShadowSample, ...]  # of the reader's cases only, at most SAMPLES_PER_DAY per day
    samples_per_day: int = SAMPLES_PER_DAY


def results(conn: sqlite3.Connection, rule_id: str, revision: int, visible_job: Callable[[str], bool]
            ) -> ShadowResults:
    key = (rule_id, revision)
    runs = tuple(ShadowRun(job_id=r["job_id"], revision_hash=r["revision_hash"], state=r["state"],
                           reason=r["reason"], matches=r["matches"], would_alert=r["would_alert"],
                           duplicates=r["duplicates"], cooled=r["cooled"], evaluated_at=r["evaluated_at"])
                 for r in conn.execute("SELECT * FROM rule_shadow_runs WHERE rule_id = ? AND revision = ? "
                                       "ORDER BY evaluated_at, job_id", key) if visible_job(r["job_id"]))
    days = tuple(ShadowDay(day=r["day"], matches=r["matches"], would_alert=r["would_alert"],
                           duplicates=r["duplicates"], cooled=r["cooled"])
                 for r in conn.execute("SELECT * FROM rule_shadow_days WHERE rule_id = ? AND revision = ? "
                                       "ORDER BY day", key))
    samples = tuple(ShadowSample(day=r["day"], job_id=r["job_id"], subject_ref=r["subject_ref"],
                                 refs=tuple(json.loads(r["refs_json"])))
                    for r in conn.execute("SELECT * FROM rule_shadow_samples WHERE rule_id = ? AND revision = ? "
                                          "ORDER BY day, id", key) if visible_job(r["job_id"]))
    return ShadowResults(rule_id=rule_id, revision=revision, runs=runs, days=days, samples=samples)
