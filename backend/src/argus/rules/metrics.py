"""Editor metrics of a replayed revision (15D): historical matches, expected daily load, duplicates, analyst time.

    m = metrics(replay_id, result, review_minutes(conn, rule_id, user_id), cfg.analyst_minutes_per_alert)

Historical matches, would-be alerts, duplicates and cooldown suppressions are the replay's counts; expected daily
load is its forecast (with its denominator, or insufficient_coverage). Analyst time multiplies would-be alerts by
minutes per alert, labelled by where that figure comes from:
- measured: the median minutes from creation to first closing review status of this rule's alerts (any revision)
  in the user's cases, from the alert's creation time and the audited status change;
- configured: the site's `analyst_minutes_per_alert` (rules.json) when nothing was measured;
- unknown: neither. There is no default figure.
"""

import sqlite3
import statistics
from datetime import datetime
from typing import Literal

from argus.contracts import Contract

from .replay import DayCount, Forecast, ReplayResult

_CLOSED = ("closed_valid", "closed_benign", "closed_insufficient_evidence")  # argus.alerts.store.CLOSED


class AnalystTime(Contract):
    basis: Literal["measured", "configured", "unknown"]
    minutes_per_alert: float | None = None
    reviewed_alerts: int | None = None            # measured: how many reviews the median is taken over
    historical_minutes: float | None = None       # would-be alerts of the replay x minutes per alert
    expected_minutes_per_day: float | None = None  # forecast mean x minutes per alert (None without a forecast)
    reason: str | None = None


class RevisionMetrics(Contract):
    rule_id: str
    revision: int
    revision_hash: str
    replay_id: str
    historical_matches: int
    would_alert: int
    duplicates: int
    cooled: int
    days: tuple[DayCount, ...]
    forecast: Forecast  # expected daily load
    analyst_time: AnalystTime


def review_minutes(conn: sqlite3.Connection, rule_id: str, user_id: str) -> list[float]:
    """Minutes from creation to first closing status of the rule's alerts in the user's cases."""
    rows = conn.execute(
        "SELECT a.created_at, min(x.at) AS closed_at FROM alerts a "
        "JOIN case_members m ON m.case_id = a.case_id AND m.user_id = ? "
        "JOIN audit x ON x.object_type = 'alert' AND x.object_id = a.id AND x.action = 'alert.status' "
        f"AND x.outcome IN ({','.join('?' * len(_CLOSED))}) "
        "WHERE a.rule_ref LIKE ? ESCAPE '\\' GROUP BY a.id",
        (user_id, *_CLOSED, rule_id.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "@%")).fetchall()
    out = []
    for created, closed in rows:
        minutes = (datetime.fromisoformat(closed) - datetime.fromisoformat(created)).total_seconds() / 60
        if minutes >= 0:
            out.append(minutes)
    return out


def analyst_time(result: ReplayResult, measured: list[float], configured: float | None) -> AnalystTime:
    if measured:
        basis, minutes, n, reason = "measured", float(statistics.median(measured)), len(measured), None
    elif configured is not None:
        basis, minutes, n, reason = "configured", float(configured), None, "no_reviewed_alerts"
    else:
        return AnalystTime(basis="unknown", reason="no_reviewed_alerts_and_minutes_unset")
    mean = result.forecast.mean_per_day
    return AnalystTime(basis=basis, minutes_per_alert=minutes, reviewed_alerts=n,
                       historical_minutes=result.would_alert * minutes,
                       expected_minutes_per_day=None if mean is None else mean * minutes, reason=reason)


def metrics(replay_id: str, result: ReplayResult, measured: list[float], configured: float | None) -> RevisionMetrics:
    return RevisionMetrics(rule_id=result.rule_id, revision=result.revision, revision_hash=result.revision_hash,
                           replay_id=replay_id, historical_matches=result.matches, would_alert=result.would_alert,
                           duplicates=result.duplicates, cooled=result.cooled, days=result.days,
                           forecast=result.forecast, analyst_time=analyst_time(result, measured, configured))
