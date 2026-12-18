"""Adjudicated replay evaluation (18B): replay frozen detection revisions over the runs of approved adjudicated
cases in test mode (15B replay) and read their shadow results, then compare alert bursts, analyst burden, evidence
accuracy and temporal precision against the adjudication, locally and after the fact.

    python -m argus.evaluation.replay_eval --cases <cases.json> --out <dir> [--session-file F]

Site work only (D-011). The cases file comes from the approved intranet store and stays outside this checkout:

    {"evaluation_ref": "IVR-<site>-<n>",
     "revisions": [{"rule_id": "...", "revision": 1, "revision_hash": "<sha256>"}],
     "cases": [{"case_ref": "...", "adjudication_ref": "...", "approved": true,
                "label": "positive" | "negative" | null, "periods": [{"start": "...", "end": "..."}],
                "job_ids": ["..."]}],
     "min_forecast_days": 1, "burst_threshold_per_day": null, "minutes_per_alert": null}

Outcomes stay out of model context: labels, periods and adjudication references are never sent anywhere. The only
request bodies are `{"job_ids", "min_forecast_days"}` to the replay route; model routes are refused by the client
and the client may write nothing else. Production writes are checked, not assumed: the harness refuses to run
while production publication is enabled, and compares alert and case counts before and after.

Metric bases (stated in the record): the 15B replay exposes per-day counts, so evidence accuracy and temporal
precision are computed at UTC-day resolution (a match's evidence lies on its match day). Cases are replayed one at
a time over their own runs, so dedup and cooldown apply within a case. A metric without labels, periods or
matches is `unknown`, never zero.
"""

import argparse
import os
import re
import statistics
import sys
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .pilot import (
    API,
    Api,
    HarnessError,
    client_from_args,
    now,
    outside_repo,
    read_json,
    sha256_file,
    write_record,
)

REPLAY_WRITES = (re.compile(rf"^{API}/rules/[^/]+/revisions/\d+/replay$"),)
DAY = timedelta(days=1)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Period(_Strict):
    start: datetime
    end: datetime


class AdjudicatedCase(_Strict):
    case_ref: str = Field(min_length=1, max_length=128)
    adjudication_ref: str = Field(min_length=1, max_length=128)
    approved: bool
    label: Literal["positive", "negative"] | None = None  # None: not labeled
    periods: tuple[Period, ...] = ()
    job_ids: tuple[str, ...] = Field(min_length=1)


class FrozenRevision(_Strict):
    rule_id: str
    revision: int = Field(ge=1)
    revision_hash: str = Field(min_length=1)


class EvaluationInput(_Strict):
    evaluation_ref: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")
    revisions: tuple[FrozenRevision, ...] = Field(min_length=1)
    cases: tuple[AdjudicatedCase, ...]
    min_forecast_days: int = Field(ge=1)  # no default (P-007)
    burst_threshold_per_day: int | None = Field(default=None, ge=0)  # reviewer target, set before the run
    minutes_per_alert: float | None = Field(default=None, gt=0)  # fallback when ARGUS has none


# Pure metrics (unit tested) -------------------------------------------------------------------------------

@dataclass
class CaseOutcome:
    """One case's test-mode replay, joined locally with its adjudication."""

    label: str | None
    periods: list[tuple[datetime, datetime]]
    evaluated: bool  # every run of the case was evaluated (inputs available)
    matches: dict[date, int] = field(default_factory=dict)
    alerts: dict[date, int] = field(default_factory=dict)  # would-be alerts per day


def _day_span(d: date) -> tuple[datetime, datetime]:
    start = datetime(d.year, d.month, d.day, tzinfo=UTC)
    return start, start + DAY


def in_periods(d: date, periods: list[tuple[datetime, datetime]]) -> bool:
    lo, hi = _day_span(d)
    return any(s < hi and lo < e for s, e in periods)  # half-open overlap (D-003)


def distance_days(d: date, start: datetime, end: datetime) -> int:
    """Days between a UTC day and the nearest UTC day a half-open period touches; 0 when they overlap."""
    first, last = start.astimezone(UTC).date(), (end.astimezone(UTC) - timedelta(microseconds=1)).date()
    return (first - d).days if d < first else (d - last).days if d > last else 0


def alert_bursts(days: Iterable[dict], threshold: int | None) -> dict:
    """days: replay or shadow day rows ({"would_alert", "examined"?}). Unknown when nothing was examined."""
    counts = [d["would_alert"] for d in days if d.get("examined", True)]
    if not counts:
        return {"state": "unknown", "reason": "no_examined_days"}
    return {"state": "available", "days": len(counts), "days_with_alerts": sum(c > 0 for c in counts),
            "max_per_day": max(counts), "threshold_per_day": threshold,
            "days_above_threshold": None if threshold is None else sum(c > threshold for c in counts)}


def analyst_burden(alerts: int | None, minutes: float | None, basis: str) -> dict:
    if alerts is None or minutes is None:
        return {"state": "unknown", "reason": "alerts_unknown" if alerts is None else "minutes_per_alert_unknown"}
    return {"state": "available", "basis": basis, "would_alert": alerts, "minutes_per_alert": minutes,
            "expected_minutes": alerts * minutes}


def _usable(cases: Iterable[CaseOutcome]) -> tuple[list[CaseOutcome], dict]:
    cases = list(cases)
    usable = [c for c in cases if c.evaluated and (c.label == "negative" or (c.label == "positive" and c.periods))]
    why = {"unlabeled": sum(c.label is None for c in cases),
           "positive_without_periods": sum(c.label == "positive" and not c.periods for c in cases),
           "not_evaluated": sum(not c.evaluated and c.label is not None for c in cases)}
    return usable, why


def evidence_accuracy(cases: Iterable[CaseOutcome]) -> dict:
    """Matches whose evidence day lies inside an adjudicated period of a positive case, over all matches of
    labeled cases (every match of a negative case is outside). Unknown without labeled cases or matches."""
    usable, why = _usable(cases)
    if not usable:
        return {"state": "unknown", "reason": "no_labeled_cases", "excluded": why}
    total = sum(sum(c.matches.values()) for c in usable)
    inside = sum(n for c in usable if c.label == "positive" for d, n in c.matches.items() if in_periods(d, c.periods))
    if total == 0:
        return {"state": "unknown", "reason": "no_matches", "labeled_cases": len(usable), "excluded": why}
    return {"state": "available", "basis": "match_day", "labeled_cases": len(usable), "matches": total,
            "matches_in_adjudicated_periods": inside, "value": inside / total, "excluded": why}


def temporal_precision(cases: Iterable[CaseOutcome]) -> dict:
    """Per adjudicated period of positive cases: distance in days to the nearest would-be alert day (0 inside);
    periods with no alert are missed. Alert days inside periods over all alert days of labeled cases."""
    usable, why = _usable(cases)
    positives = [c for c in usable if c.label == "positive"]
    if not positives:
        return {"state": "unknown", "reason": "no_positive_cases_with_periods", "excluded": why}
    distances, missed = [], 0
    for c in positives:
        alert_days = [d for d, n in c.alerts.items() if n > 0]
        for s, e in c.periods:
            if alert_days:
                distances.append(min(distance_days(d, s, e) for d in alert_days))
            else:
                missed += 1
    alert_days = [(c, d) for c in usable for d, n in c.alerts.items() if n > 0]
    inside = sum(1 for c, d in alert_days if c.label == "positive" and in_periods(d, c.periods))
    return {"state": "available", "basis": "utc_day", "periods": len(distances) + missed,
            "periods_detected": len(distances), "periods_missed": missed,
            "distance_days_median": statistics.median(distances) if distances else None,
            "distance_days_max": max(distances) if distances else None,
            "alert_days": len(alert_days), "alert_days_in_periods": inside,
            "day_precision": inside / len(alert_days) if alert_days else None,
            "missed_known_incidents": sum(1 for c in positives if not any(c.alerts.values())),
            "false_positive_alert_days": sum(1 for c, _ in alert_days if c.label == "negative"), "excluded": why}


# Orchestration --------------------------------------------------------------------------------------------

def write_state(api: Api) -> dict:
    """Counts that a production write, automatic case or notification would change (counts only)."""
    pub = api.get(f"{API}/alerts/publication", optional=True)
    queue = api.get(f"{API}/alerts", optional=True)
    prod = api.get(f"{API}/alerts", optional=True, mode="production")
    return {"production_enabled": None if pub is None else pub["production_enabled"],
            "alerts_total": None if queue is None else queue["total"],
            "alerts_production": None if prod is None else prod["total"],
            "cases_total": len(api.get(f"{API}/cases"))}


def _outcome(case: AdjudicatedCase, result: dict) -> CaseOutcome:
    days = result["days"]
    return CaseOutcome(label=case.label, periods=[(p.start, p.end) for p in case.periods],
                       evaluated=all(j["state"] == "evaluated" for j in result["jobs"]),
                       matches={date.fromisoformat(d["day"]): d["matches"] for d in days if d["matches"]},
                       alerts={date.fromisoformat(d["day"]): d["would_alert"] for d in days})


def evaluate_revision(api: Api, inp: EvaluationInput, rev: FrozenRevision, cases: list[AdjudicatedCase]) -> dict:
    base = f"{API}/rules/{rev.rule_id}/revisions/{rev.revision}"
    stored = api.get(base, optional=True)
    out: dict = {"rule_id": rev.rule_id, "revision": rev.revision, "revision_hash": rev.revision_hash}
    if stored is None:
        return {**out, "state": "unavailable", "reason": "revision_not_found"}
    if stored["content_hash"] != rev.revision_hash:
        return {**out, "state": "refused", "reason": "revision_hash_mismatch"}
    out["revision_state"] = stored["state"]
    outcomes, per_case, minutes, judgment = [], [], None, None
    all_days: list[dict] = []
    for i, case in enumerate(cases, 1):
        view = api.post(f"{base}/replay", {"job_ids": list(case.job_ids), "min_forecast_days": inp.min_forecast_days})
        res = view["result"]
        if res["revision_hash"] != rev.revision_hash:  # changed between the check and the replay
            return {**out, "state": "refused", "reason": "revision_hash_changed"}
        judgment = res["judgment"]
        oc = _outcome(case, res)
        outcomes.append(oc)
        all_days += res["days"]
        m = api.get(f"{base}/replays/{view['replay_id']}/metrics", optional=True)
        if m and m["analyst_time"]["basis"] != "unknown" and minutes is None:
            minutes = (m["analyst_time"]["minutes_per_alert"], m["analyst_time"]["basis"])
        per_case.append({"case": i, "label": case.label or "unknown", "evaluated": oc.evaluated,
                         "job_states": dict(Counter(j["state"] for j in res["jobs"])),
                         "matches": res["matches"], "would_alert": res["would_alert"],
                         "duplicates": res["duplicates"], "cooled": res["cooled"],
                         "bursts": alert_bursts(res["days"], inp.burst_threshold_per_day)})
    if minutes is None and inp.minutes_per_alert is not None:
        minutes = (inp.minutes_per_alert, "operator_configured")
    total_alerts = sum(c["would_alert"] for c in per_case) if per_case else None
    out["test"] = {
        "judgment": judgment, "cases": per_case,
        "bursts_per_case_max": max((c["bursts"].get("max_per_day") or 0 for c in per_case), default=None),
        "analyst_burden": analyst_burden(total_alerts, *(minutes or (None, "unknown"))),
        "evidence_accuracy": evidence_accuracy(outcomes), "temporal_precision": temporal_precision(outcomes)}
    shadow = api.get(f"{base}/shadow", optional=True)
    if shadow is None:
        out["shadow"] = {"state": "unavailable"}
    else:
        runs = {r["job_id"]: r for r in shadow["runs"]}
        out["shadow"] = {
            "state": "available", "basis": "runs evaluated at completion while the revision was approved for shadow",
            "cases": [{"case": i, "runs_evaluated": sum(j in runs for j in c.job_ids),
                       "runs_missing": sum(j not in runs for j in c.job_ids),
                       "would_alert": sum(runs[j]["would_alert"] for j in c.job_ids if j in runs)}
                      for i, c in enumerate(cases, 1)],
            "deployment_bursts": alert_bursts(shadow["days"], inp.burst_threshold_per_day)}
    out["state"] = "evaluated"
    return out


def run(api: Api, inp: EvaluationInput, input_sha256: str | None = None) -> dict:
    started = now()
    before = write_state(api)
    if before["production_enabled"] is not False:
        raise HarnessError("production_publication_enabled_or_unknown")
    cases = [c for c in inp.cases if c.approved]
    revisions = [evaluate_revision(api, inp, r, cases) for r in inp.revisions]
    after = write_state(api)
    changed = {k: [before[k], after[k]] for k in before if before[k] != after[k]}
    record = {
        "kind": "argus.replay_evaluation", "evaluation_ref": inp.evaluation_ref,
        "header": {"input_sha256": input_sha256, "time_start": started, "time_end": now(),
                   "cases_total": len(inp.cases), "cases_approved": len(cases),
                   "cases_not_approved": len(inp.cases) - len(cases),
                   "label_counts": {k: sum((c.label or "unknown") == k for c in cases)
                                    for k in ("positive", "negative", "unknown")},
                   "min_forecast_days": inp.min_forecast_days, "burst_threshold_per_day": inp.burst_threshold_per_day},
        "revisions": revisions,
        "production_writes": {"before": before, "after": after, "changed": changed,
                              "status": "pass" if not changed else "fail"},
        "outcomes_in_model_context": "none: labels are used only in this process after replay; model routes refused"}
    return record


def markdown(record: dict) -> str:
    h = record["header"]
    lines = [f"# Replay evaluation {record['evaluation_ref']}", "",
             "Counts and internal references only. Keep inside the approved intranet store.", "",
             f"- cases: {h['cases_approved']} approved of {h['cases_total']}; labels {h['label_counts']}",
             (f"- production writes: {record['production_writes']['status']} "
             f"(changed: {record['production_writes']['changed'] or 'none'})"), ""]
    for r in record["revisions"]:
        lines.append(f"## {r['rule_id']} revision {r['revision']} ({r['state']})")
        if r["state"] != "evaluated":
            lines += [f"- reason: {r['reason']}", ""]
            continue
        t = r["test"]
        for key in ("analyst_burden", "evidence_accuracy", "temporal_precision"):
            m = {k: v for k, v in t[key].items() if k != "excluded"}
            lines.append(f"- {key}: {m}")
        lines.append(f"- largest per-case burst (would-be alerts per day): {t['bursts_per_case_max']}")
        lines.append(f"- shadow: {r['shadow'].get('deployment_bursts', r['shadow']['state'])}")
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m argus.evaluation.replay_eval", description=__doc__.split("\n\n")[0])
    ap.add_argument("--cases", type=Path, required=True, help="adjudicated cases JSON (outside the repo)")
    ap.add_argument("--out", type=Path, required=True, help="output directory (outside the repo)")
    ap.add_argument("--base-url", default=os.environ.get("ARGUS_BASE_URL", "http://127.0.0.1:8000"))
    ap.add_argument("--session-file", type=Path, help="analyst session token file (else $ARGUS_SESSION_TOKEN)")
    ap.add_argument("--ca-bundle", type=Path)
    a = ap.parse_args(argv)
    try:
        outside_repo(a.out)
        inp = EvaluationInput.model_validate(read_json(a.cases))
        api = Api(client_from_args(a.base_url, a.session_file, a.ca_bundle, "ARGUS_SESSION_TOKEN"), REPLAY_WRITES)
        record = run(api, inp, sha256_file(outside_repo(a.cases)))
        paths = write_record(a.out, f"{inp.evaluation_ref}.replay", record, markdown(record))
    except ValidationError as e:  # field locations only: operator values are not echoed
        fields = sorted({".".join(map(str, x["loc"])) for x in e.errors(include_input=False)})
        print(f"replay_eval: invalid input fields: {', '.join(fields)}", file=sys.stderr)
        return 2
    except (HarnessError, ValueError, OSError, httpx.HTTPError) as e:
        print(f"replay_eval: refused or failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    print(f"replay evaluation written: {paths[0]} and {paths[1]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
