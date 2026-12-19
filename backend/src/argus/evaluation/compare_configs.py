"""Configuration comparison (18C): compare approved analytics/discovery configuration versions (with their rule
revisions) on held-out adjudicated cases or later periods, at a fixed review budget.

    python -m argus.evaluation.compare_configs collect --spec <spec.json> --out <dir> [--session-file F]
    python -m argus.evaluation.compare_configs compare --input <comparison.json> --out <dir>

Site work only (D-011). A deployment holds one discovery configuration at a time and reads the analytics
configuration when a run starts, so each configuration is collected separately: install the approved version,
run (or re-run) the case scopes, then `collect` reads, for the listed runs, the ranked candidate windows, the
analytics parameters each run used, inference usage (07C) and the 09C reconciliation. Collection is read-only:
the client has no write allowlist, and of the model-related routes it may only read the statistics-only candidate
list (never request a model review). Subject references are stored only as keyed digests (HMAC-SHA256 under the
operator's record key, `record_key_file` in the spec and the comparison input: at least 32 random bytes, e.g.
`head -c 32 /dev/urandom`, kept in the store outside the checkout); collections carry the key's id so a comparison
refuses collections made under another key. Without the key the digests cannot be tested against guessed names.

`compare` runs offline over the collections and the operator's adjudicated case list:

    {"comparison_ref": "IVR-<site>-<n>", "selection_description": "<how cases were chosen>",
     "tuning": {"families": ["..."], "periods": [{"start": "...Z", "end": "...Z"}]},
     "unseen_families": ["..."], "min_cases_per_family": null,
     "cases": [{"case_ref": "...", "adjudication_ref": "...", "family": "..." | null,
                "split": "tuning" | "held_out", "selection_method": "...", "label": "positive" | "negative" | null,
                "periods": [{"start": "...", "end": "...", "subject_refs": []}],
                "interval": {"start": "...", "end": "..."}, "job_ids": {"<config label>": ["..."]}}],
     "configurations": [{"label": "...", "collection_file": "/store/..."}],
     "budget": {"kind": "top_k_per_subject" | "top_k_per_case" | "minutes_per_case", "k": 5, "minutes": null},
     "minutes_per_window": null, "tolerance_days": 0, "review_log_file": null}

A window within the budget is relevant when it belongs to a positive case and, widened by `tolerance_days` on
each side, overlaps an adjudicated period (of the listed subjects, when the period lists any; half-open, D-003).
A positive case is missed when no window is relevant (within the budget, and separately at any rank).

Leakage is refused, not reported: every held-out case must start at or after the end of every tuning period
(tuning cases' intervals and declared periods), or belong to a family never used in tuning; a family used in
tuning cannot be flagged unseen; a case cannot sit on both sides. Unknown-pattern discovery is evaluated only on
held-out positive cases of families flagged unseen, else reported `not_evaluable`. Metrics with no labeled input
are `unknown`, never zero. Case and adjudication references, labels and subject references stay in this process;
the record uses case indices. The results describe this sample only.
"""

import argparse
import hashlib
import hmac
import json
import os
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from argus.contracts import config_hash

from .pilot import (
    API,
    Api,
    HarnessError,
    client_from_args,
    now,
    outside_repo,
    read_json,
    reconciliation_summary,
    sha256_file,
    write_record,
)

RESULTS_VERSION = "18C-1"  # record format; bump when a metric definition changes
CANDIDATES = re.compile(rf"^{API}/investigations/[^/]+/candidates$")
BudgetKind = Literal["top_k_per_subject", "top_k_per_case", "minutes_per_case"]
SAMPLE_ONLY = ("Sample only, no generalization: these results describe the listed held-out cases, under the listed "
               "configuration versions, review budget and window tolerance. They are not estimates for other "
               "periods, subjects, families or deployments.")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# Collection -----------------------------------------------------------------------------------------------

class SiteConfigFile(_Strict):
    """Copy of the approved site file (`analytics.json` / `discovery.json` envelope) from the intranet store."""

    approved: bool
    approved_by: str | None = None
    version: str = Field(min_length=1)
    config: dict


class RuleRef(_Strict):
    rule_id: str
    revision: int = Field(ge=1)
    revision_hash: str = Field(min_length=1)


class CollectSpec(_Strict):
    label: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,40}$")
    record_key_file: Path  # operator record key (subject digests)
    analytics_file: Path
    discovery_file: Path
    rules: tuple[RuleRef, ...] = ()
    job_ids: tuple[str, ...] = Field(min_length=1)


class _CollectApi(Api):
    """Read-only; the statistics-only candidate list is the one model-module route it may read."""

    def _send(self, method, path, body=None, headers=None, params=None):
        if method == "GET" and CANDIDATES.match(path):
            return self.client.request(method, path, params=params, headers={**self.headers, **(headers or {})})
        return super()._send(method, path, body, headers, params)


def collect_api(client: httpx.Client, headers: dict | None = None) -> Api:
    return _CollectApi(client, (), headers)


_SUBJECT_DOMAIN = b"argus.compare_configs.subject/1\x00"
_KEY_ID_DOMAIN = b"argus.compare_configs.key_id/1\x00"
MIN_KEY_BYTES = 32


def record_key(path: Path) -> bytes:
    """The operator's record key file (outside the checkout), at least MIN_KEY_BYTES bytes."""
    key = outside_repo(path).read_bytes()
    if len(key) < MIN_KEY_BYTES:
        raise HarnessError("record_key_too_short")
    return key


def key_id(key: bytes) -> str:
    """Identifies the key (not derivable into it) so collections made under different keys are never mixed."""
    return hmac.new(key, _KEY_ID_DOMAIN, hashlib.sha256).hexdigest()[:16]


def subject_hash(subject_ref: str, key: bytes) -> str:
    """Keyed subject digest: HMAC-SHA256 under the record key with a domain prefix."""
    return "s-" + hmac.new(key, _SUBJECT_DOMAIN + subject_ref.encode(), hashlib.sha256).hexdigest()[:32]


def _site_config(path: Path, model: type[BaseModel]) -> tuple[dict, BaseModel]:
    site = SiteConfigFile.model_validate(read_json(path))
    if not site.approved or not site.approved_by:
        raise HarnessError("configuration_not_approved")
    cfg = model.model_validate(site.config)
    return {"version": site.version, "approved_by": site.approved_by,
            "config_hash": config_hash(cfg.model_dump(mode="json")), "file_sha256": sha256_file(path)}, cfg


def analytics_check(run: dict | None, cfg) -> dict:
    """Compare the parameters a run recorded (06A analytics_runs) with the approved configuration."""
    if run is None or run.get("status") != "stored":
        return {"state": "unavailable", "reason": "analytics_" + (run["status"] if run else "not_run")}
    expected = {"lookback_days": cfg.lookback_days, "min_support": cfg.min_support, "comparison": cfg.comparison,
                "command_families_version": cfg.command_families_version,
                "calendar_version": cfg.calendar.version if cfg.calendar else None,
                "changes": cfg.changes.model_dump(mode="json") if cfg.changes else None,
                "cohorts": cfg.cohorts.model_dump(mode="json") if cfg.cohorts else None}
    diff = [k for k, v in expected.items() if run.get(k) != v]
    return {"state": "mismatch", "fields": diff} if diff else {"state": "match"}


def collect(api: Api, spec: CollectSpec) -> dict:
    from argus.analytics import AnalyticsConfig
    from argus.discovery.candidates import DiscoveryConfig

    analytics, a_cfg = _site_config(spec.analytics_file, AnalyticsConfig)
    discovery, d_cfg = _site_config(spec.discovery_file, DiscoveryConfig)
    key = record_key(spec.record_key_file)
    started = now()
    rules = []
    for r in spec.rules:
        stored = api.get(f"{API}/rules/{r.rule_id}/revisions/{r.revision}", optional=True)
        state = ("unavailable" if stored is None else
                 "verified" if stored["content_hash"] == r.revision_hash else "hash_mismatch")
        rules.append({**r.model_dump(), "state": state, "revision_state": stored and stored["state"]})
    jobs = {}
    for job in spec.job_ids:
        base = f"{API}/investigations/{job}"
        devs = api.get(f"{base}/deviations", optional=True, limit=1)
        cands = api.get(f"{base}/candidates", optional=True)
        if cands is None or cands["state"] != "available":
            windows = {"state": "unavailable" if cands is None else cands["state"]}
            discovery_state = {"state": "unavailable"}
        else:
            items = [c["candidate"] for c in cands["candidates"]]
            windows = {"state": "available", "windows": [
                {"rank": c["rank"], "subject": subject_hash(c["subject_ref"], key), "start": c["period"]["start"],
                 "end": c["period"]["end"], "gap_days": len(c["coverage"]["gap_days"])} for c in items]}
            # shortcut: the deployment does not expose its discovery configuration; only these two are checkable
            ok = cands["review"]["top_k"] == d_cfg.review_top_k and len(items) <= d_cfg.max_candidates
            discovery_state = {"state": "consistent" if ok else "inconsistent",
                               "basis": "review_top_k and max_candidates only"}
        usage = api.get(f"{base}/usage", optional=True)
        jobs[job] = {"analytics": analytics_check(devs and devs.get("run"), a_cfg), "discovery": discovery_state,
                     "candidates": windows, "usage": usage and {k: usage["totals"][k] for k in (
                         "input_tokens", "output_tokens", "requests", "unmeasured_requests")},
                     "reconciliation": reconciliation_summary(api.get(f"{base}/reconciliation", optional=True))}
    version = api.get(f"{API}/version")
    return {"kind": "argus.config_collection", "results_version": RESULTS_VERSION, "record_key_id": key_id(key),
            "configuration": {"label": spec.label, "analytics": analytics, "discovery": discovery, "rules": rules},
            "deployment": {"app_version": version["app_version"], "contracts": version["contracts"]},
            "time_start": started, "time_end": now(), "jobs": jobs}


# Comparison input -----------------------------------------------------------------------------------------

class Span(_Strict):
    start: datetime
    end: datetime


class AdjudicatedPeriod(Span):
    subject_refs: tuple[str, ...] = ()  # empty: any subject of the case scope


class EvalCase(_Strict):
    case_ref: str = Field(min_length=1, max_length=128)
    adjudication_ref: str = Field(min_length=1, max_length=128)
    family: str | None = Field(default=None, min_length=1, max_length=64)
    split: Literal["tuning", "held_out"]
    selection_method: str = Field(min_length=1, max_length=64)
    label: Literal["positive", "negative"] | None = None
    periods: tuple[AdjudicatedPeriod, ...] = ()
    interval: Span  # the case scope the runs examine
    job_ids: dict[str, tuple[str, ...]] = Field(default_factory=dict)  # per configuration label


class Budget(_Strict):
    kind: BudgetKind
    k: int | None = Field(default=None, ge=1)
    minutes: float | None = Field(default=None, gt=0)


class ConfigRef(_Strict):
    label: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,40}$")
    collection_file: Path


class Tuning(_Strict):
    """What the compared configurations were tuned on, besides the cases marked `tuning`."""

    families: tuple[str, ...] = ()
    periods: tuple[Span, ...] = ()


class ReviewLogEntry(_Strict):
    """Analyst review of one case scope under one configuration, from analyst timestamps."""

    case_ref: str
    configuration: str
    started_at: datetime
    ended_at: datetime


class ComparisonInput(_Strict):
    comparison_ref: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")
    selection_description: str = Field(min_length=1, max_length=2000)
    tuning: Tuning
    unseen_families: tuple[str, ...] = ()
    min_cases_per_family: int | None = Field(default=None, ge=1)  # reviewer-set; None: not assessed
    cases: tuple[EvalCase, ...]
    configurations: tuple[ConfigRef, ...] = Field(min_length=1)
    budget: Budget
    minutes_per_window: float | None = Field(default=None, gt=0)  # configured fallback for review minutes
    tolerance_days: int = Field(ge=0)  # no default (P-007)
    review_log_file: Path | None = None  # [ReviewLogEntry]
    record_key_file: Path  # the record key the collections were made with

    @model_validator(mode="after")
    def _budget(self):
        if self.budget.kind == "minutes_per_case":
            if self.budget.minutes is None or self.minutes_per_window is None:
                raise ValueError("minutes_per_case needs budget.minutes and minutes_per_window")
            if int(self.budget.minutes // self.minutes_per_window) < 1:
                raise ValueError("budget.minutes is below one window")
        elif self.budget.k is None:
            raise ValueError("top-k budgets need budget.k")
        return self

    def windows_per_unit(self) -> int:
        b = self.budget
        return b.k if b.kind != "minutes_per_case" else int(b.minutes // self.minutes_per_window)

    def budget_kind(self) -> str:
        return "top_k_per_case" if self.budget.kind == "minutes_per_case" else self.budget.kind


def check_split(inp: ComparisonInput) -> dict[int, str]:
    """Held-out basis per case index (1-based), or a refusal naming the leaking case indices."""
    tuning = [c for c in inp.cases if c.split == "tuning"]
    families = set(inp.tuning.families) | {c.family for c in tuning if c.family}
    ends = [p.end for p in inp.tuning.periods] + [c.interval.end for c in tuning] + [
        p.end for c in tuning for p in c.periods]
    tuning_end = max(ends, default=None)
    if not families and tuning_end is None:
        raise HarnessError("tuning_undeclared")
    if used := sorted(set(inp.unseen_families) & families):
        raise HarnessError(f"unseen_family_used_in_tuning: {', '.join(used)}")
    tuning_refs = {c.case_ref for c in tuning}
    basis, leaks = {}, []
    for i, c in enumerate(inp.cases, 1):
        if c.split != "held_out":
            continue
        start = min([c.interval.start, *(p.start for p in c.periods)])
        later = tuning_end is not None and start >= tuning_end
        disjoint = c.family is not None and c.family not in families
        if c.case_ref in tuning_refs or not (later or disjoint):
            leaks.append(i)
        else:
            basis[i] = "later_period" if later else "disjoint_family"
    if leaks:
        raise HarnessError(f"leakage: held-out cases {leaks} overlap tuning periods or families")
    return basis


# Pure metrics (unit tested) -------------------------------------------------------------------------------

@dataclass(frozen=True)
class Window:
    rank: int
    subject: str  # subject_hash
    start: datetime
    end: datetime


@dataclass
class Scope:
    """One held-out case under one configuration, joined locally with its adjudication."""

    case: int
    label: str | None
    family: str | None
    periods: list[tuple[datetime, datetime, frozenset[str]]]
    windows: list[Window]
    measured_minutes: float | None = None


def within_budget(windows: Iterable[Window], kind: str, k: int) -> list[Window]:
    ordered = sorted(windows, key=lambda x: x.rank)  # several runs of one scope interleave by rank
    if kind == "top_k_per_case":
        return ordered[:k]
    taken: Counter = Counter()
    out = []
    for x in ordered:
        if taken[x.subject] < k:
            taken[x.subject] += 1
            out.append(x)
    return out


def relevant(x: Window, periods: list[tuple[datetime, datetime, frozenset[str]]], tolerance_days: int) -> bool:
    tol = timedelta(days=tolerance_days)
    return any(s < x.end + tol and x.start - tol < e and (not subj or x.subject in subj) for s, e, subj in periods)


def _labeled(scopes: Iterable[Scope]) -> tuple[list[Scope], dict]:
    scopes = list(scopes)
    usable = [s for s in scopes if s.label == "negative" or (s.label == "positive" and s.periods)]
    return usable, {"unlabeled": sum(s.label is None for s in scopes),
                    "positive_without_periods": sum(s.label == "positive" and not s.periods for s in scopes)}


def precision_at_budget(scopes: Iterable[Scope], kind: str, k: int, tolerance_days: int) -> dict:
    """Relevant windows within the budget over windows within the budget (and over budget slots)."""
    usable, why = _labeled(scopes)
    if not usable:
        return {"state": "unknown", "reason": "no_labeled_cases", "excluded": why}
    reviewed = relevant_n = 0
    units = 0
    for s in usable:
        ws = within_budget(s.windows, kind, k)
        reviewed += len(ws)
        units += 1 if kind == "top_k_per_case" else len({x.subject for x in s.windows})
        if s.label == "positive":
            relevant_n += sum(relevant(x, s.periods, tolerance_days) for x in ws)
    slots = units * k
    return {"state": "available", "labeled_cases": len(usable), "windows_in_budget": reviewed,
            "relevant": relevant_n, "value": relevant_n / reviewed if reviewed else None,
            "budget_slots": slots, "slots_basis": "case scopes" if kind == "top_k_per_case"
            else "subjects with at least one window", "value_over_slots": relevant_n / slots if slots else None,
            "excluded": why}


def missed_cases(scopes: Iterable[Scope], kind: str, k: int, tolerance_days: int) -> dict:
    """Positive cases with adjudicated periods and no relevant window (within the budget; at any rank)."""
    usable, why = _labeled(scopes)
    pos = [s for s in usable if s.label == "positive"]
    if not pos:
        return {"state": "unknown", "reason": "no_positive_cases_with_periods", "excluded": why}

    def missed(s: Scope, ws: list[Window]) -> bool:
        return not any(relevant(x, s.periods, tolerance_days) for x in ws)

    return {"state": "available", "positive_cases": len(pos),
            "missed_within_budget": sum(missed(s, within_budget(s.windows, kind, k)) for s in pos),
            "missed_any_rank": sum(missed(s, s.windows) for s in pos), "excluded": why}


def review_minutes(scopes: Iterable[Scope], kind: str, k: int, minutes_per_window: float | None) -> dict:
    """Measured analyst minutes per scope, else windows within budget x configured minutes, else unknown."""
    by_basis: Counter = Counter()
    measured = configured = 0.0
    for s in scopes:
        if s.measured_minutes is not None:
            by_basis["measured"] += 1
            measured += s.measured_minutes
        elif minutes_per_window is not None:
            by_basis["configured"] += 1
            configured += len(within_budget(s.windows, kind, k)) * minutes_per_window
        else:
            by_basis["unknown"] += 1
    if not by_basis:
        return {"state": "unknown", "reason": "no_cases"}
    complete = not by_basis["unknown"]
    state = "available" if complete else "unknown" if len(by_basis) == 1 else "partial"
    return {"state": state, "total_minutes": measured + configured if complete else None,
            "measured_minutes": measured, "configured_minutes": configured, "minutes_per_window": minutes_per_window,
            "by_basis": dict(by_basis)}


def token_totals(usages: Iterable[dict | None]) -> dict:
    usages = list(usages)
    missing = sum(u is None for u in usages)
    if not usages or missing:
        return {"state": "unknown", "runs": len(usages), "runs_without_usage": missing}
    t = {k: sum(u[k] for u in usages) for k in ("input_tokens", "output_tokens", "requests", "unmeasured_requests")}
    return {"state": "available", "runs": len(usages), "tokens": t["input_tokens"] + t["output_tokens"], **t,
            "note": "lower bound" if t["unmeasured_requests"] else "measured"}


def unseen_discovery(scopes: Iterable[Scope], unseen: tuple[str, ...], kind: str, k: int, tol: int) -> dict:
    if not unseen:
        return {"state": "not_evaluable", "reason": "no_unseen_families_flagged"}
    mine = [s for s in scopes if s.family in unseen and s.label == "positive" and s.periods]
    if not mine:
        return {"state": "not_evaluable", "reason": "no_held_out_positive_cases_in_unseen_families"}
    return {"state": "available", "families": sorted({s.family for s in mine}), "cases": len(mine),
            "missed": missed_cases(mine, kind, k, tol), "precision_at_budget": precision_at_budget(mine, kind, k, tol)}


# Comparison -----------------------------------------------------------------------------------------------

def label_counts(cases: Iterable[EvalCase]) -> dict:
    out: dict = {"tuning": defaultdict(Counter), "held_out": defaultdict(Counter)}
    for c in cases:
        out[c.split][c.family or "(none)"][c.label or "unknown"] += 1
    return {split: {f: dict(n) for f, n in fams.items()} for split, fams in out.items()}


def selection_bias(inp: ComparisonInput) -> dict:
    held = [c for c in inp.cases if c.split == "held_out"]
    fams = Counter(c.family for c in held if c.family)
    floor = inp.min_cases_per_family
    return {"description": inp.selection_description,
            "by_method": {s: dict(Counter(c.selection_method for c in inp.cases if c.split == s))
                          for s in ("tuning", "held_out")},
            "held_out_by_family": dict(fams), "min_cases_per_family": floor,
            "underrepresented_families": None if floor is None else sorted(f for f, n in fams.items() if n < floor),
            "tuning_families_without_held_out_cases": sorted(
                {c.family for c in inp.cases if c.split == "tuning" and c.family} - set(fams)),
            "unseen_families_without_held_out_cases": sorted(set(inp.unseen_families) - set(fams))}


def _scope(i: int, c: EvalCase, coll: dict, label: str, measured: dict,
           key: bytes) -> tuple[Scope | None, str | None, list]:
    jobs = c.job_ids.get(label)
    if not jobs or any(j not in coll["jobs"] for j in jobs):
        return None, "not_collected", []
    rows = [coll["jobs"][j] for j in jobs]
    if any(r["analytics"]["state"] != "match" for r in rows):
        return None, "analytics_" + next(r["analytics"]["state"] for r in rows if r["analytics"]["state"] != "match"), rows
    if any(r["candidates"]["state"] != "available" for r in rows):
        return None, "candidates_unavailable", rows
    windows = [Window(w["rank"], w["subject"], datetime.fromisoformat(w["start"]), datetime.fromisoformat(w["end"]))
               for r in rows for w in r["candidates"]["windows"]]
    periods = [(p.start, p.end, frozenset(subject_hash(s, key) for s in p.subject_refs)) for p in c.periods]
    return Scope(i, c.label, c.family, periods, windows, measured.get((c.case_ref, label))), None, rows


def _metrics(scopes: list[Scope], inp: ComparisonInput) -> dict:
    kind, k, tol = inp.budget_kind(), inp.windows_per_unit(), inp.tolerance_days
    return {"cases": len(scopes), "precision_at_budget": precision_at_budget(scopes, kind, k, tol),
            "missed_cases": missed_cases(scopes, kind, k, tol),
            "review_minutes": review_minutes(scopes, kind, k, inp.minutes_per_window),
            "unseen_discovery": unseen_discovery(scopes, inp.unseen_families, kind, k, tol)}


def _coverage(rows: list[dict]) -> dict:
    recs = [r["reconciliation"] for r in rows]
    known = [x for x in recs if x.get("state") != "unavailable"]
    windows = [w for r in rows if r["candidates"]["state"] == "available" for w in r["candidates"]["windows"]]
    return {"runs": len(rows), "runs_without_reconciliation": len(recs) - len(known),
            "by_state": dict(Counter(x["state"] for x in known)),
            "subject_days": sum(x["subject_days"] for x in known) if known else None,
            "omitted_subject_days": sum(x["omitted_subject_days"] for x in known) if known else None,
            "windows": len(windows), "windows_with_gap_days": sum(w["gap_days"] > 0 for w in windows)}


def compare(inp: ComparisonInput, collections: dict[str, dict], review_log: Iterable[ReviewLogEntry] = (),
            input_sha256: str | None = None, *, key: bytes | None = None) -> dict:
    """`key`: the record key (default: read from `inp.record_key_file`); every collection must carry its id."""
    key = record_key(inp.record_key_file) if key is None else key
    if any(collections[ref.label].get("record_key_id") != key_id(key) for ref in inp.configurations):
        raise HarnessError("record_key_mismatch")
    basis = check_split(inp)
    measured: dict = defaultdict(float)
    for e in review_log:
        measured[(e.case_ref, e.configuration)] += (e.ended_at - e.started_at).total_seconds() / 60
    held = [(i, c) for i, c in enumerate(inp.cases, 1) if i in basis]
    per: dict[str, dict] = {}
    for ref in inp.configurations:
        coll = collections[ref.label]
        if coll.get("configuration", {}).get("label") != ref.label:
            raise HarnessError("collection_label_mismatch")
        scopes, excluded, rows = {}, Counter(), []
        for i, c in held:
            s, why, r = _scope(i, c, coll, ref.label, measured, key)
            rows += r
            if s is None:
                excluded[why] += 1
            else:
                scopes[i] = s
        per[ref.label] = {"scopes": scopes, "excluded": excluded, "rows": rows, "coll": coll}
    paired = set.intersection(*(set(p["scopes"]) for p in per.values()))
    configs = []
    for label, p in per.items():
        conf = p["coll"]["configuration"]
        configs.append({
            "label": label,
            "versions": {"analytics_version": conf["analytics"].get("version"),
                         "analytics_config_hash": conf["analytics"].get("config_hash"),
                         "discovery_version": conf["discovery"].get("version"),
                         "discovery_config_hash": conf["discovery"].get("config_hash"),
                         "rules": conf["rules"], "app_version": p["coll"]["deployment"]["app_version"],
                         "contracts": p["coll"]["deployment"]["contracts"],
                         "collection_time": p["coll"].get("time_end")},
            "evaluated_cases": len(p["scopes"]), "excluded_cases": dict(p["excluded"]),
            "metrics": _metrics([p["scopes"][i] for i in sorted(paired)], inp),
            "metrics_unpaired": _metrics(list(p["scopes"].values()), inp),
            "tokens": token_totals(r["usage"] for r in p["rows"]), "coverage": _coverage(p["rows"])})
    apps = {c["versions"]["app_version"] for c in configs}
    return {"kind": "argus.config_comparison", "results_version": RESULTS_VERSION,
            "comparison_ref": inp.comparison_ref, "input_sha256": input_sha256, "time": now(),
            "collection_sha256": {r.label: collections[r.label].get("_sha256") for r in inp.configurations},
            "app_versions_differ": len(apps) > 1,
            "budget": {**inp.budget.model_dump(), "windows_per_unit": inp.windows_per_unit(),
                       "applied_as": inp.budget_kind(), "minutes_per_window": inp.minutes_per_window},
            "tolerance_days": inp.tolerance_days,
            "cases_total": len(inp.cases), "held_out_cases": len(held),
            "held_out_basis": dict(Counter(basis.values())), "paired_cases": len(paired),
            "label_counts": label_counts(inp.cases), "selection_bias": selection_bias(inp),
            "unseen_families": list(inp.unseen_families), "configurations": configs, "statement": SAMPLE_ONLY}


def _fmt(m: dict) -> str:
    if m.get("state") in ("unknown", "not_evaluable"):
        return f"{m['state']} ({m.get('reason', 'see JSON')})"
    return json.dumps({k: v for k, v in m.items() if k != "excluded"}, default=str)


def markdown(rec: dict) -> str:
    b = rec["budget"]
    sb = rec["selection_bias"]
    lines = [f"# Configuration comparison {rec['comparison_ref']}", "", f"**{rec['statement']}**", "",
             "Counts and internal references only. Keep inside the approved intranet store.", "",
             f"- results version {rec['results_version']}; input sha256 {rec['input_sha256']}",
             (f"- held-out cases: {rec['held_out_cases']} of {rec['cases_total']} (basis {rec['held_out_basis']}); "
             f"paired (evaluable under every configuration): {rec['paired_cases']}"),
             (f"- budget: {b['kind']} -> {b['windows_per_unit']} windows per {b['applied_as'].removeprefix('top_k_per_')}"
             f"; window tolerance {rec['tolerance_days']} days"),
             f"- label counts (split -> family -> label): {rec['label_counts']}",
             f"- selection: {sb['description']}; by method {sb['by_method']}",
             (f"- underrepresented families (fewer than {sb['min_cases_per_family']}): "
             f"{'not assessed' if sb['underrepresented_families'] is None else sb['underrepresented_families']}; "
             f"tuning families without held-out cases {sb['tuning_families_without_held_out_cases']}; "
             f"unseen families without held-out cases {sb['unseen_families_without_held_out_cases']}"),
             f"- application versions differ across collections: {rec['app_versions_differ']}", "",
             ("Metric denominators: precision = relevant / windows_in_budget (also / budget_slots); missed = of "
             "positive_cases; review minutes per basis; tokens over runs; coverage over runs. Metrics marked "
             "unknown had no labeled input."), ""]
    for c in rec["configurations"]:
        v = c["versions"]
        lines += [f"## {c['label']}", "",
                  (f"- analytics {v['analytics_version']} ({v['analytics_config_hash']}); discovery "
                  f"{v['discovery_version']} ({v['discovery_config_hash']}); app {v['app_version']}"),
                  f"- rules: {[(r['rule_id'], r['revision'], r['state']) for r in v['rules']] or 'none'}",
                  f"- evaluated cases {c['evaluated_cases']}; excluded {c['excluded_cases'] or 'none'}"]
        for scope_name in ("metrics", "metrics_unpaired"):
            m = c[scope_name]
            lines.append(f"- {scope_name.replace('_', ' ')} ({m['cases']} cases):")
            for key in ("precision_at_budget", "missed_cases", "review_minutes", "unseen_discovery"):
                lines.append(f"  - {key}: {_fmt(m[key])}")
        lines += [f"- tokens: {_fmt(c['tokens'])}", f"- coverage: {_fmt(c['coverage'])}", ""]
    return "\n".join(lines)


# CLI ------------------------------------------------------------------------------------------------------

def _load_collection(path: Path) -> dict:
    coll = read_json(path)
    if coll.get("kind") != "argus.config_collection":
        raise HarnessError("not_a_collection")
    return {**coll, "_sha256": sha256_file(path)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m argus.evaluation.compare_configs",
                                 description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect", help="read one configuration's rankings from the running deployment")
    c.add_argument("--spec", type=Path, required=True, help="collection spec JSON (outside the repo)")
    c.add_argument("--out", type=Path, required=True, help="output directory (outside the repo)")
    c.add_argument("--base-url", default=os.environ.get("ARGUS_BASE_URL", "http://127.0.0.1:8000"))
    c.add_argument("--session-file", type=Path, help="analyst session token file (else $ARGUS_SESSION_TOKEN)")
    c.add_argument("--ca-bundle", type=Path)
    m = sub.add_parser("compare", help="compare collections on held-out adjudicated cases (offline)")
    m.add_argument("--input", type=Path, required=True, help="comparison JSON (outside the repo)")
    m.add_argument("--out", type=Path, required=True, help="output directory (outside the repo)")
    a = ap.parse_args(argv)
    try:
        outside_repo(a.out)
        if a.cmd == "collect":
            spec = CollectSpec.model_validate(read_json(a.spec))
            api = collect_api(client_from_args(a.base_url, a.session_file, a.ca_bundle, "ARGUS_SESSION_TOKEN"))
            rec = collect(api, spec)
            rec["spec_sha256"] = sha256_file(a.spec)
            md = (f"# Collection {spec.label}\n\nRuns {len(rec['jobs'])}; analytics states "
                  f"{dict(Counter(j['analytics']['state'] for j in rec['jobs'].values()))}; rules "
                  f"{[(r['rule_id'], r['revision'], r['state']) for r in rec['configuration']['rules']]}.\n")
            paths = write_record(a.out, f"{spec.label}.collection", rec, md)
        else:
            inp = ComparisonInput.model_validate(read_json(a.input))
            log = [ReviewLogEntry.model_validate(x) for x in read_json(inp.review_log_file)] \
                if inp.review_log_file else []
            colls = {r.label: _load_collection(r.collection_file) for r in inp.configurations}
            rec = compare(inp, colls, log, sha256_file(a.input))
            paths = write_record(a.out, f"{inp.comparison_ref}.comparison", rec, markdown(rec))
    except ValidationError as e:  # field locations only: operator values are not echoed
        fields = sorted({".".join(map(str, x["loc"])) for x in e.errors(include_input=False)})
        print(f"compare_configs: invalid input fields: {', '.join(fields)}", file=sys.stderr)
        return 2
    except (HarnessError, ValueError, OSError, KeyError, httpx.HTTPError) as e:
        print(f"compare_configs: refused or failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    print(f"written: {paths[0]} and {paths[1]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
