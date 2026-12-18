"""Historical replay and volume forecast of one revision over completed runs' stored outputs.

    result = replay(conn, revision, job_ids, discovery_config, min_forecast_days=N)

Each run is evaluated on its own facts; the matches of all runs are merged in day order and pass dedup and
cooldown once, as one history. Runs without stored analytics, or lacking a fact kind the rule reads, contribute
nothing and are listed with the reason (unknown, never zero). Replay never creates or publishes an alert.

Forecast: would-be alerts per examined day (days with analytics coverage in at least one replayed run; days with
no match count as zero). Mean, median, p95 (nearest rank) and maximum over those days, with the day count as the
denominator. Fewer examined days than the requested minimum reports `insufficient_coverage` and no values.
A rule with model judgment reports pre-judgment counts (`judgment: not_evaluated`).
"""

import json
import math
import sqlite3
import statistics
import uuid
from collections import Counter
from collections.abc import Sequence
from datetime import date
from typing import Literal

from pydantic import PositiveInt

from argus.contracts import Contract
from argus.db import audit, now_utc, retention_expiry, ts

from .evaluate import Firing, Match, evaluate, fire
from .facts import job_facts
from .model import kinds
from .store import Revision

JobState = Literal["evaluated", "inputs_unavailable", "not_run", "expired", "failed", "config_unset", "unknown"]
_ANALYTICS_STATES = frozenset({"not_run", "expired", "failed", "config_unset"})


class JobReplay(Contract):
    job_id: str
    state: JobState
    reason: str | None = None
    missing_kinds: tuple[str, ...] = ()
    examined_days: int = 0
    matches: int = 0


class DayCount(Contract):
    day: date
    examined: bool  # False: a match on a day without analytics coverage (not part of the forecast denominator)
    matches: int
    would_alert: int
    duplicates: int
    cooled: int


class Forecast(Contract):
    state: Literal["available", "insufficient_coverage"]
    examined_days: int  # denominator
    min_days: int
    mean_per_day: float | None = None
    median_per_day: float | None = None
    p95_per_day: float | None = None
    max_per_day: int | None = None  # alert-burst estimate


class ReplayResult(Contract):
    rule_id: str
    revision: int
    revision_hash: str
    judgment: Literal["none", "not_evaluated"]
    jobs: tuple[JobReplay, ...]
    days: tuple[DayCount, ...]
    matches: int
    would_alert: int
    duplicates: int
    cooled: int
    forecast: Forecast


def counts_by_day(firing: Firing, matches: Sequence[Match]) -> dict[date, Counter]:
    by_day: dict[date, Counter] = {}
    for label, items in (("matches", matches), ("would_alert", firing.fired), ("duplicates", firing.duplicates),
                         ("cooled", firing.cooled)):
        for m in items:
            by_day.setdefault(m.day, Counter())[label] += 1
    return by_day


def forecast(per_day: Sequence[int], min_days: int) -> Forecast:
    n = len(per_day)
    if n == 0 or n < min_days:
        return Forecast(state="insufficient_coverage", examined_days=n, min_days=min_days)
    ordered = sorted(per_day)
    return Forecast(state="available", examined_days=n, min_days=min_days, mean_per_day=statistics.fmean(ordered),
                    median_per_day=float(statistics.median(ordered)),
                    p95_per_day=float(ordered[math.ceil(0.95 * n) - 1]), max_per_day=ordered[-1])


def replay(conn: sqlite3.Connection, rev: Revision, job_ids: Sequence[str], discovery_config, *,
           min_forecast_days: PositiveInt) -> ReplayResult:
    needed = kinds(rev.definition.condition)
    jobs, matches, examined = [], [], set()
    for job_id in dict.fromkeys(job_ids):
        jf = job_facts(conn, job_id, discovery_config)
        if jf.state != "available":
            state = jf.state if jf.state in _ANALYTICS_STATES else "unknown"
            jobs.append(JobReplay(job_id=job_id, state=state, reason=jf.state))
            continue
        missing = tuple(sorted(needed - jf.kinds))
        if missing:
            jobs.append(JobReplay(job_id=job_id, state="inputs_unavailable", reason="fact_kind_unavailable",
                                  missing_kinds=missing))
            continue
        found = evaluate(rev.definition.condition, jf.facts)
        matches += found
        examined |= jf.examined_days
        jobs.append(JobReplay(job_id=job_id, state="evaluated", examined_days=len(jf.examined_days),
                              matches=len(found)))
    firing = fire(rev.definition, matches)
    by_day = counts_by_day(firing, matches)
    days = tuple(DayCount(day=d, examined=d in examined, matches=c["matches"], would_alert=c["would_alert"],
                          duplicates=c["duplicates"], cooled=c["cooled"])
                 for d in sorted(examined | set(by_day)) for c in [by_day.get(d, Counter())])
    return ReplayResult(
        rule_id=rev.rule_id, revision=rev.revision, revision_hash=rev.content_hash,
        judgment="not_evaluated" if rev.definition.judgment else "none", jobs=tuple(jobs), days=days,
        matches=len(matches), would_alert=len(firing.fired), duplicates=len(firing.duplicates),
        cooled=len(firing.cooled),
        forecast=forecast([d.would_alert for d in days if d.examined], min_forecast_days))


def save(conn: sqlite3.Connection, actor: str, result: ReplayResult, job_ids: Sequence[str]) -> str:
    """Store a replay result (counts only) under the checkpoints retention. Returns its id."""
    replay_id = f"rpl-{uuid.uuid4().hex}"
    conn.execute("INSERT INTO rule_replays (id, rule_id, revision, revision_hash, requested_by, job_ids_json, "
                 "result_json, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (replay_id, result.rule_id, result.revision, result.revision_hash, actor,
                  json.dumps(list(dict.fromkeys(job_ids))), result.model_dump_json(), ts(now_utc()),
                  retention_expiry(conn, "checkpoints")))
    audit(conn, actor, "rule.replay", "rule", result.rule_id, f"r{result.revision}:{replay_id}")
    return replay_id


def load(conn: sqlite3.Connection, rule_id: str, revision: int, replay_id: str) -> tuple[list[str], ReplayResult] | None:
    row = conn.execute("SELECT job_ids_json, result_json FROM rule_replays WHERE id = ? AND rule_id = ? AND "
                       "revision = ? AND (expires_at IS NULL OR expires_at > ?)",
                       (replay_id, rule_id, revision, ts(now_utc()))).fetchone()
    if row is None:
        return None
    return json.loads(row[0]), ReplayResult.model_validate_json(row[1])
