"""Rule alert creation for activated revisions (15C), inside the job after shadow evaluation (`with_rollout`, wired
in argus.jobs.runners).

For every rule with a current activation (active or paused), once per job (idempotent across resumes): the
revision is evaluated on the job's stored outputs, then dedup and cooldown run against the rule's earlier alerts.
Each remaining would-be alert either becomes a production alert through `argus.alerts.store.create_rule_alert`
(the same gates as a manual production alert, plus argus.rules.guard) or is counted as suppressed with one
reason, in this order:

    test_run, production_disabled, global_paused, paused, out_of_scope, global_ceiling_unset,
    rule_ceiling (pauses this rule: one operational warning), global_ceiling (pauses all rules: one warning),
    refused (a service gate refused it)

Duplicates and cooldown suppressions are counted too. Counts are per rule, revision, UTC evaluation day and
reason; nothing per match is kept, so suppression never builds a backlog. Paused rules keep counting and never
catch up later. Each rule is evaluated in its own savepoint: a failure in one rule is logged by type name and
leaves the other rules and the job outcome unchanged.
"""

import logging
import sqlite3
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta

from argus.contracts import Interval, RunPlan
from argus.db import Database, now_utc, ts
from argus.rules import evaluate, fire, get_revision, rule_check
from argus.rules import rollout as ro
from argus.rules.facts import JobFacts, job_facts
from argus.rules.model import kinds
from argus.settings import Settings
from argus.worker import JobContext, JobStop, Outcome, Runner

from .publish import AlertPublisher
from .store import AlertError, create_rule_alert

log = logging.getLogger(__name__)


def _earlier(conn: sqlite3.Connection, rule_id: str) -> list[tuple[str, date]]:
    """(subject, day) of the rule's earlier alerts, across its revisions: dedup and cooldown history."""
    prefix = f"{rule_id}@"
    return [(r[0], datetime.fromisoformat(r[1]).astimezone(UTC).date()) for r in conn.execute(
        "SELECT subject_ref, period_start FROM alerts WHERE substr(rule_ref, 1, ?) = ? AND subject_ref IS NOT NULL",
        (len(prefix), prefix))]


def _key(defn, subject: str, day: date) -> tuple:
    return tuple(subject if k == "subject" else day for k in defn.dedup_by)


def _period(day: date, plan: RunPlan) -> Interval:
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    s, e = max(start, plan.interval.start), min(start + timedelta(days=1), plan.interval.end)
    return Interval(start=s, end=e) if s < e else Interval(start=start, end=start + timedelta(days=1))


def _evaluate(conn: sqlite3.Connection, settings: Settings, publisher: AlertPublisher, act: ro.Activation,
              job_id: str, case_id: str, plan: RunPlan, jf: JobFacts, day: date) -> None:
    rev = get_revision(conn, act.rule_id, act.revision)
    defn = rev.definition

    def record(state: str, reason: str | None = None, created: int = 0, suppressed: int = 0) -> None:
        conn.execute("INSERT INTO rule_rollout_jobs (rule_id, revision, job_id, state, reason, created, suppressed, "
                     "evaluated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     (act.rule_id, act.revision, job_id, state, reason, created, suppressed, ts(now_utc())))

    missing = sorted(kinds(defn.condition) - jf.kinds)
    if missing:
        record("inputs_unavailable", ",".join(missing))
        return
    earlier = _earlier(conn, act.rule_id)
    seen = {_key(defn, s, d) for s, d in earlier}
    prior: dict[str, list[date]] = {}
    for subject, d in earlier:
        prior.setdefault(subject, []).append(d)
    outcomes: dict[str, int] = {"duplicate": 0, "cooled": 0}
    pending = []
    for m in evaluate(defn.condition, jf.facts):  # history first: dedup and cooldown against earlier alerts
        if _key(defn, m.subject_ref, m.day) in seen:
            outcomes["duplicate"] += 1
        elif any(0 < (m.day - d).days <= defn.cooldown_days for d in prior.get(m.subject_ref, ())):
            outcomes["cooled"] += 1
        else:
            pending.append(m)
    firing = fire(defn, pending)
    outcomes["duplicate"] += len(firing.duplicates)
    outcomes["cooled"] += len(firing.cooled)
    ref = rev.ref
    ra = ro.rollout_approval(conn, act.approval_id)
    check = rule_check(conn, settings)
    for m in firing.fired:
        outcome = _decide(conn, settings, act, ra, case_id, m.subject_ref, plan.test, day)
        if outcome is None:
            try:
                create_rule_alert(conn, settings, publisher, rule_check=check, rule_ref=ref,
                                  actor=act.activated_by, case_id=case_id, job_id=job_id, run_is_test=plan.test,
                                  period=_period(m.day, plan), subject_ref=m.subject_ref,
                                  reason=f"rule {ref}: {defn.name}", output_refs=m.refs)
                outcome = "created"
            except AlertError as e:
                log.info("rules.rollout_refused", extra={"rule_id": act.rule_id, "code": e.code})
                outcome = "refused"
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
    for outcome, n in outcomes.items():
        ro.count(conn, act.rule_id, act.revision, day, outcome, n)
    created = outcomes.get("created", 0)
    record("evaluated", None, created, sum(outcomes.values()) - created)


def _decide(conn: sqlite3.Connection, settings: Settings, act: ro.Activation, ra: ro.RolloutApproval | None,
            case_id: str, subject_ref: str, run_is_test: bool, day: date) -> str | None:
    """The suppression reason of one would-be alert, or None when it may be created. Pauses on ceilings."""
    if run_is_test:
        return "test_run"
    if not settings.alerts_production_enabled:
        return "production_disabled"
    if ro.global_control(conn).paused:
        return "global_paused"
    now = ro.current(conn, act.rule_id)
    if now is None or now.activation_id != act.activation_id or now.state != "active" or ra is None:
        return "paused"
    if case_id not in ra.scope.case_ids or (ra.scope.subject_refs and subject_ref not in ra.scope.subject_refs):
        return "out_of_scope"
    ceiling = settings.alerts_rule_daily_ceiling
    if ceiling is None:
        return "global_ceiling_unset"
    created = ro.created_on(conn, day, f"{act.rule_id}@{act.revision}")
    if created >= now.daily_ceiling:
        ro.auto_pause(conn, now, "rule_ceiling_exceeded",
                      {"day": day.isoformat(), "created": created, "daily_ceiling": now.daily_ceiling})
        return "rule_ceiling"
    total = ro.created_on(conn, day)
    if total >= ceiling:
        ro.auto_global_pause(conn, "global_ceiling_exceeded",
                             {"day": day.isoformat(), "created": total, "global_ceiling": ceiling,
                              "rule_id": act.rule_id})
        return "global_ceiling"
    return None


def evaluate_job(conn: sqlite3.Connection, settings: Settings, publisher: AlertPublisher, job_id: str,
                 discovery_config=None, day: date | None = None) -> int:
    """Evaluate every current activation on the job once. Returns the number of activations evaluated now."""
    acts = [a for a in ro.current_activations(conn) if not conn.execute(
        "SELECT 1 FROM rule_rollout_jobs WHERE rule_id = ? AND revision = ? AND job_id = ?",
        (a.rule_id, a.revision, job_id)).fetchone()]
    job = conn.execute("SELECT case_id, plan_json FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if not acts or job is None:
        return 0
    jf = job_facts(conn, job_id, discovery_config)
    if jf.state != "available":
        return 0  # evaluated once the job has stored outputs
    plan = RunPlan.model_validate_json(job["plan_json"])
    day = day or now_utc().date()
    done = 0
    for act in acts:
        conn.execute("SAVEPOINT rollout_rule")
        try:
            _evaluate(conn, settings, publisher, act, job_id, job["case_id"], plan, jf, day)
        except Exception as e:  # noqa: BLE001 - one rule's failure leaves the others and the job outcome
            conn.execute("ROLLBACK TO rollout_rule")
            log.warning("rules.rollout_failed", extra={"rule_id": act.rule_id, "error_type": type(e).__name__})
        else:
            done += 1
        conn.execute("RELEASE rollout_rule")
    return done


def with_rollout(runner: Runner, db: Database, settings: Callable[[], Settings],
                 publisher: Callable[[], AlertPublisher], discovery_config: Callable[[], object] | None = None
                 ) -> Runner:
    """Run `runner` (pipeline, analytics, discovery, shadow), then evaluate activated rule revisions."""

    def run(ctx: JobContext) -> Outcome:
        outcome = runner.run(ctx)
        try:
            with db.transaction() as conn:
                n = evaluate_job(conn, settings(), publisher(), ctx.job_id,
                                 discovery_config() if discovery_config else None)
            if n:
                ctx.log("rules.rollout", revisions=n)
        except JobStop:
            raise
        except Exception as e:  # noqa: BLE001 - rollout never changes the job outcome
            ctx.log("rules.rollout_failed", error_type=type(e).__name__)
        return outcome

    return Runner(run=run, needs_scratch=runner.needs_scratch)
