"""Internal pilot harness (18A): drive a running ARGUS deployment through a single-account baseline, a small list
and an eligible random sample, then write a counts-only pilot record outside the repository.

    python -m argus.evaluation.pilot --config <pilot.json> --out <dir> [--session-file F] [--admin-session-file F]

Site work only (D-011): this module runs against authorized sources at the site. It never generates subjects,
events or expected results; every input (subject list, roster, native counts, marker strings) is supplied by the
operator from the approved intranet store and must live outside this checkout. The written record holds counts,
codes, dates and internal references only: no subject ids, record values or marker strings.

Steps (docs/validation/pilot_procedure.md): record header -> per step (baseline, small_list, sample) a 05B
selection, an approved scope (given, or requested and awaited), one test-mode launch, wait until the run stops ->
collect coverage, per-day timeline counts against operator-entered native counts, 09C reconciliation (omitted
periods, unresolved identities), budgets and the 19A performance report when those routes exist -> post-cleanup
inspection (run cleanup state, scratch entries, log and database marker scans, browser storage dump, mounts).

The client may only write through an allowlist (selection, scope request, launch); every run is a test run.
"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from argus.evaluation import hygiene

API = "/api/v1"
ENDED = frozenset({"complete", "partial", "cancelled", "failed"})
STOPPED = ENDED | {"paused"}
STEPS = ("baseline", "small_list", "sample")
Status = Literal["pass", "fail", "unavailable", "pending"]
# Model-using routes. The harnesses never call them (tests check this statically and with a request spy).
MODEL_ROUTES = re.compile(r"/(assistant|conversation|conversations|proposals|summary|challenge|candidates|"
                          r"settings/models|inference)(/|$)")
PILOT_WRITES = (re.compile(rf"^{API}/cases/[^/]+/selections$"), re.compile(rf"^{API}/selections/[^/]+/scope$"),
                re.compile(rf"^{API}/selections/[^/]+/launch$"))
# Mirror of frontend/src/workspace/storage.ts (02C): the only browser storage entries a deployment may hold.
BROWSER_ALLOWLIST = {"argus.nav.collapsed": re.compile(r"^[01]$"),
                     "argus.newInvestigation.mode": re.compile(r"^(quick|guided)$"),
                     "argus.theme": re.compile(r"^(system|light|dark|high_contrast)$")}
HEADER_FIELDS = ("reviewer", "approval_reference", "build_image_digest", "build_git_commit", "configuration_hash",
                 "source_scopes", "retention_and_history", "expected_exclusions", "clock_offsets", "model_route",
                 "budgets", "dataset_eligibility", "expected_result_ref")


# Shared plumbing (also used by replay_eval) -----------------------------------------------------------------

class HarnessError(Exception):
    """Refusal or unexpected API answer. Carries a code and the HTTP status only, never response content."""

    def __init__(self, code: str, status: int | None = None):
        super().__init__(code if status is None else f"{code} (HTTP {status})")
        self.code, self.status = code, status


class Api:
    """JSON client over a running deployment (or a TestClient). Writes are limited to `writes` path patterns."""

    def __init__(self, client: httpx.Client, writes: Iterable[re.Pattern] = (), headers: dict | None = None):
        self.client, self.writes, self.headers = client, tuple(writes), headers or {}

    def _send(self, method: str, path: str, body: Any = None, headers: dict | None = None,
              params: dict | None = None) -> httpx.Response:
        if MODEL_ROUTES.search(path):
            raise HarnessError("model_route_refused")
        if method != "GET" and not any(p.match(path) for p in self.writes):
            raise HarnessError("write_not_allowed")
        return self.client.request(method, path, json=body, params=params, headers={**self.headers, **(headers or {})})

    def get(self, path: str, optional: bool = False, **params) -> Any:
        """Optional reads answer None when the route or module is absent or the session lacks permission."""
        r = self._send("GET", path, params=params or None)
        if optional and r.status_code in (403, 404, 405, 409, 424):
            return None
        if r.status_code != 200:
            raise HarnessError(f"GET {_route(path)}", r.status_code)
        return r.json()

    def post(self, path: str, body: Any = None, headers: dict | None = None) -> Any:
        r = self._send("POST", path, body, headers)
        if r.status_code not in (200, 201):
            raise HarnessError(f"POST {_route(path)}: {_code(r)}", r.status_code)
        return r.json()


def _route(path: str) -> str:
    return re.sub(r"/[^/]*[0-9a-f]{8,}[^/]*", "/{id}", path)  # ids out of error text


def _code(r: httpx.Response) -> str:
    try:
        return str(r.json()["error"]["code"])
    except (ValueError, KeyError, TypeError):
        return "error"


def checkout_root() -> Path | None:
    for p in Path(__file__).resolve().parents:
        if (p / ".git").exists() or (p / "AGENTS.md").is_file():
            return p
    return None


def outside_repo(path: Path) -> Path:
    """Refuse operator files (inputs and the record) inside this checkout or any git working tree."""
    p = Path(path).expanduser().resolve()
    root = checkout_root()
    if root is not None and p.is_relative_to(root):
        raise HarnessError("inside_repository")
    if any((a / ".git").exists() for a in (p, *p.parents)):
        raise HarnessError("inside_git_worktree")
    return p


def read_json(path: Path) -> Any:
    return json.loads(outside_repo(path).read_text("utf-8"))


def write_record(out_dir: Path, name: str, record: dict, markdown: str) -> tuple[Path, Path]:
    """Write <name>.json and <name>.md, never overwriting an earlier record."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", name):
        raise HarnessError("invalid_record_name")
    d = outside_repo(out_dir)
    d.mkdir(parents=True, exist_ok=True)
    paths = (d / f"{name}.json", d / f"{name}.md")
    for p, text in zip(paths, (json.dumps(record, indent=2, sort_keys=True, default=str) + "\n", markdown)):
        with open(p, "x", encoding="utf-8") as f:
            f.write(text)
    return paths


def client_from_args(base_url: str, session_file: Path | None, ca_bundle: Path | None, env: str) -> httpx.Client:
    """Session tokens come from a file or an environment variable, never argv (process listings)."""
    token = session_file.read_text("utf-8").strip() if session_file else os.environ.get(env, "").strip()
    if not token:
        raise HarnessError("session_required")
    return httpx.Client(base_url=base_url, headers={"Authorization": f"Bearer {token}"},
                        verify=str(ca_bundle) if ca_bundle else True, timeout=60.0)


def now() -> str:
    return datetime.now(UTC).isoformat()


def sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# Configuration --------------------------------------------------------------------------------------------

class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ScopeRequest(_Strict):
    purpose: str = Field(min_length=1, max_length=500)
    valid_until: datetime


class StepConfig(_Strict):
    method: Literal["pasted", "random_sample"]
    subjects_file: Path | None = None  # pasted: opaque ids, one per line (outside the repo)
    roster_id: str | None = None
    as_of: date | None = None
    sample_size: int | None = Field(default=None, ge=1)
    seed: int | None = Field(default=None, ge=0, lt=2**63)  # None: the server draws one; it is recorded
    filters: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    scope_id: str | None = None  # an approved scope restricting the selection and authorizing the launch
    scope_request: ScopeRequest | None = None  # else request a scope for the selection and await approval


class PilotConfig(_Strict):
    record_ref: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")  # internal record reference, e.g. IVR-<site>-<n>
    header: dict[str, str] = Field(default_factory=dict)  # operator-entered header fields (HEADER_FIELDS)
    case_id: str
    source_ids: tuple[str, ...] = Field(min_length=1)
    interval: dict[str, datetime]  # {"start", "end"}: the requested period (five years where available)
    budgets: dict[str, int | float | None] = Field(default_factory=dict)
    analysis_mode: Literal["survey", "deep"] = "survey"
    steps: dict[Literal["baseline", "small_list", "sample"], StepConfig]
    native_counts_file: Path | None = None  # {"<step>": {"<source_id>": {"YYYY-MM-DD": count}}}
    markers_file: Path | None = None  # literal strings that must not survive outside the source, one per line
    log_paths: tuple[Path, ...] = ()
    scratch_dir: Path | None = None  # host path of the deployment's scratch mount
    db_path: Path | None = None  # host path of the state database (opened read-only)
    approved_tables: tuple[str, ...] = ()  # tables allowed to hold record text (e.g. preserved excerpts)
    browser_storage_file: Path | None = None  # {"localStorage": {k: v}, "sessionStorage": {...}, "indexedDB": [..]}
    poll_seconds: float = Field(default=30.0, gt=0)
    run_timeout_seconds: float = Field(default=7 * 24 * 3600.0, gt=0)
    approval_timeout_seconds: float = Field(default=24 * 3600.0, ge=0)


# Pure computations (unit tested) --------------------------------------------------------------------------

_AFTER_DEDUP = frozenset({"not_in_scope", "unresolved_identity", "unknown_tenure", "outside_tenure", "ineligible"})


def selection_summary(sel: dict) -> dict:
    """Counts of a 05B selection (imported, unique, resolved, eligible); subject ids are never copied. `resolved`
    is unknown when no roster was consulted."""
    exclusions = {x["reason"]: x["count"] for x in sel.get("exclusions", ())}
    sample = sel.get("eligible_count") is not None
    out = {"selection_id": sel["selection_id"], "method": sel["method"], "imported": sel["raw_count"],
           "raw_count": sel["raw_count"], "unique_count": sel["unique_count"],
           "duplicates_removed": sel["duplicates_removed"], "excluded_by_reason": exclusions,
           "resolved": sel["unique_count"] - exclusions.get("unresolved_identity", 0) if sel.get("roster") else None,
           "eligible": sel["eligible_count"] if sample else len(sel["subject_ids"]),
           "selected": len(sel["subject_ids"]), "unresolved_identities": exclusions.get("unresolved_identity", 0)}
    if sel["method"] in ("random_sample", "template") and sel.get("sample_size") is not None:
        shortage = sel.get("shortage")
        out.update(sample_size=sel["sample_size"], seed=sel.get("seed"), as_of=sel.get("as_of"),
                   eligible_count=sel.get("eligible_count"), shortage=shortage,
                   underfilled=None if shortage is None else shortage > 0,
                   roster=sel.get("roster"), filters=sorted(sel.get("filters") or {}))
    return out


def subject_outcomes(subjects_view: dict | None, ended: bool) -> dict:
    """Completed / partial / failed subjects of a stopped run (05C view). Unknown while the run is active."""
    if subjects_view is None or not ended or subjects_view.get("expired"):
        return {"state": "unknown"}
    counts: Counter = Counter()
    for s in subjects_view["subjects"]:
        total = s["windows_total"]
        if s["windows_examined"] == 0:
            counts["failed"] += 1
        elif total is not None and s["windows_examined"] == total and s["windows_incomplete"] == 0:
            counts["completed"] += 1
        else:
            counts["partial"] += 1
    return {"state": "available", "subjects": len(subjects_view["subjects"]),
            **{k: counts[k] for k in ("completed", "partial", "failed")}}


def timeline_summary(timeline: dict | None, interval: dict) -> dict:
    """Per source: days by state, measured events and visible history against the requested days."""
    if timeline is None:
        return {"state": "unavailable"}
    if timeline["state"] != "available":
        return {"state": timeline["state"]}
    start, end = (datetime.fromisoformat(str(interval[k])) for k in ("start", "end"))
    requested = (end - start + timedelta(days=1) - timedelta(microseconds=1)).days
    per: dict[str, dict] = {}
    for src in timeline["source_ids"]:
        days = [d for d in timeline["days"] if d["source_id"] == src]
        examined = [d for d in days if d["state"] == "examined"]
        per[src] = {"days_by_state": dict(Counter(d["state"] for d in days)),
                    "events_examined": sum(d["events"] or 0 for d in examined),
                    "examined_days_without_count": sum(d["events"] is None for d in examined),
                    "first_examined_day": min((d["day"] for d in examined), default=None),
                    "last_examined_day": max((d["day"] for d in examined), default=None),
                    "requested_days": requested, "missing_history_days": requested - len(examined)}
    return {"state": "available", "sources": per}


def reconcile_counts(timeline: dict | None, native: dict[str, dict[str, int]] | None) -> dict:
    """Compare ARGUS per source x UTC day counts with operator-entered native counts (same subjects, same days).

    Every difference is listed with both counts; a day ARGUS did not examine is never compared as zero.
    Status: pass only when native counts were entered and nothing differs; otherwise pending (each discrepancy
    needs a written explanation in the internal record)."""
    if native is None:
        return {"status": "pending", "reason": "native_counts_not_entered"}
    if timeline is None or timeline.get("state") != "available":
        return {"status": "unavailable", "reason": "timeline_unavailable"}
    ours = {(d["source_id"], str(d["day"])): d for d in timeline["days"]}
    per: dict[str, dict] = {}
    for src, days in native.items():
        r = per[src] = {"compared": 0, "equal": 0, "differences": [], "not_examined": [], "native_missing": 0,
                        "native_total": sum(days.values()), "argus_total_compared": 0}
        for day, n in sorted(days.items()):
            d = ours.get((src, day))
            if d is None or d["state"] != "examined" or d["events"] is None:
                r["not_examined"].append({"day": day, "native": n, "argus_state": d["state"] if d else "absent"})
                continue
            r["compared"] += 1
            r["argus_total_compared"] += d["events"]
            if d["events"] == n:
                r["equal"] += 1
            else:
                r["differences"].append({"day": day, "argus": d["events"], "native": n, "delta": d["events"] - n})
        r["native_missing"] = sum(1 for (s, day), d in ours.items()
                                  if s == src and d["state"] == "examined" and day not in days)
    for src in sorted({s for s, _ in ours} - set(native)):
        per[src] = {"compared": 0, "reason": "no_native_counts"}
    clean = all(not r.get("differences") and not r.get("not_examined") and not r.get("native_missing")
                and r.get("compared", 0) > 0 for r in per.values())
    return {"status": "pass" if clean and per else "pending", "sources": per}


def reconciliation_summary(rec: dict | None) -> dict:
    """09C run reconciliation reduced to counts (omitted periods by cause, unresolved identities)."""
    if rec is None:
        return {"state": "unavailable"}
    periods = rec["omitted_periods"]
    return {"state": rec["coverage_state"], "subject_days": rec["subject_days"],
            "omitted_subject_days": rec["omitted_subject_days"],
            "complete_gap_subject_days": rec["complete_gap_subject_days"],
            "omitted_periods": len(periods),
            "omitted_periods_by_cause": dict(Counter(p["cause"] for p in periods)),
            "sources": [{k: s[k] for k in ("source_id", "subject_days", "examined", "omitted", "omitted_by_cause",
                                            "events_examined", "rows_rejected", "invalid_rows", "queries_spent",
                                            "queries_limit", "transfer_bytes_spent", "transfer_bytes_limit")}
                        for s in rec["sources"]],
            "unresolved_identities": {k: rec["unresolved_identities"][k]
                                      for k in ("state", "total", "by_reason", "subjects_affected",
                                                "row_attribution")},
            "needs_acknowledgement": rec["needs_acknowledgement"]}


def perf_summary(report: dict | None) -> dict:
    """19A report: limits against actuals. Status pass/fail only where both sides were measured or set."""
    if report is None:
        return {"status": "unavailable", "reason": "performance_report_unavailable"}
    metrics = [{k: m[k] for k in ("name", "scope", "unit", "limit", "limit_state", "actual", "actual_state",
                                  "within_limit")} for m in report["metrics"]]
    over = [m for m in metrics if m["within_limit"] is False]
    stopped = report["checkpoint"]["stopped"]
    if over and not stopped:
        status = "fail"
    elif any(m["within_limit"] is None for m in metrics) or not report["measured"]:
        status = "pending"  # unset limits or unmeasured actuals: the reviewer decides; nothing is assumed
    else:
        status = "pass"
    return {"status": status, "measured": report["measured"], "metrics": metrics, "over_limit": len(over),
            "stopped_with_checkpoint": stopped, "windows_remaining": report["checkpoint"]["windows_remaining"],
            "throughput": report["throughput"]}


def scan_text(text: str, markers: list[str]) -> Counter:
    """Hit counts per rule: marker.<n> for operator markers (never echoed), plus the hygiene secret/PII rules."""
    hits: Counter = Counter()
    for i, m in enumerate(markers, 1):
        if m:
            hits[f"marker.{i}"] += text.count(m)
    hits.update(f.rule for f in hygiene.scan_text("scan", text))
    return +hits


def scan_files(paths: Iterable[Path], markers: list[str]) -> dict:
    """Per file under the given paths: hit counts by rule. Unreadable files are counted, not skipped silently."""
    out: dict[str, dict] = {}
    unreadable = 0
    for root in paths:
        root = Path(root)
        files = sorted(p for p in root.rglob("*") if p.is_file()) if root.is_dir() else [root]
        for f in files:
            try:
                hits = scan_text(f.read_bytes().decode("utf-8", "replace"), markers)
            except OSError:
                unreadable += 1
                continue
            if hits:
                out[str(f)] = dict(hits)
    return {"files_with_hits": out, "unreadable_files": unreadable}


def scan_db(path: Path, markers: list[str]) -> dict[str, dict]:
    """Per table: hit counts by rule over every text value. Opened read-only; values are never returned."""
    conn = sqlite3.connect(f"file:{Path(path).resolve()}?mode=ro", uri=True)
    try:
        out: dict[str, Counter] = defaultdict(Counter)
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        for t in tables:
            for row in conn.execute(f'SELECT * FROM "{t}"'):
                for v in row:
                    if isinstance(v, (str, bytes)):
                        out[t].update(scan_text(v if isinstance(v, str) else v.decode("utf-8", "replace"), markers))
        return {t: dict(c) for t, c in out.items() if c}
    finally:
        conn.close()


def browser_storage_check(dump: dict | None) -> dict:
    """Operator's dump of the ARGUS origin's browser storage after logout: entries outside the 02C allowlist."""
    if dump is None:
        return {"status": "pending", "reason": "browser_storage_not_inspected"}
    bad = 0
    for area in ("localStorage", "sessionStorage"):
        for k, v in (dump.get(area) or {}).items():
            rule = BROWSER_ALLOWLIST.get(k) if area == "localStorage" else None
            bad += not (rule and isinstance(v, str) and rule.match(v))
    extra = len(dump.get("indexedDB") or ()) + len(dump.get("cacheStorage") or ())
    return {"status": "pass" if bad + extra == 0 else "fail", "disallowed_entries": bad,
            "indexeddb_or_cache_stores": extra}


def scratch_check(scratch_dir: Path | None, active_run_ids: set[str]) -> dict:
    """Entries left in the scratch mount: only directories of still-active runs may remain."""
    if scratch_dir is None:
        return {"status": "pending", "reason": "scratch_dir_not_given"}
    if not Path(scratch_dir).is_dir():
        return {"status": "unavailable", "reason": "scratch_dir_not_found"}
    names = [p.name for p in Path(scratch_dir).iterdir()]
    unexpected = sorted(n for n in names if n not in active_run_ids)
    return {"status": "pass" if not unexpected else "fail", "entries": len(names),
            "active_run_entries": len(names) - len(unexpected), "unexpected_entries": len(unexpected)}


def worst(statuses: Iterable[str]) -> Status:
    order = ("fail", "unavailable", "pending", "pass")
    found = set(statuses)
    return next((s for s in order if s in found), "pending")


def subjects_accounted(sel: dict, plan_subjects: Iterable[str]) -> bool:
    """No widening and no silent loss: the run names exactly the selected subjects, and every unique input is
    either eligible or counted under an exclusion reason."""
    sample = sel.get("eligible_count") is not None
    excluded = sum(x["count"] for x in sel["exclusions"] if x["reason"] in _AFTER_DEDUP)
    kept = sel["eligible_count"] if sample else len(sel["subject_ids"])
    return set(plan_subjects) == set(sel["subject_ids"]) and sel["unique_count"] == kept + excluded


# Orchestration --------------------------------------------------------------------------------------------

class Pilot:
    def __init__(self, api: Api, cfg: PilotConfig, admin: Api | None = None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic):
        self.api, self.cfg, self.admin, self.sleep, self.clock = api, cfg, admin, sleep, clock

    def _wait(self, timeout: float, done: Callable[[], Any]) -> Any:
        deadline = self.clock() + timeout
        while True:
            got = done()
            if got or self.clock() >= deadline:
                return got
            self.sleep(self.cfg.poll_seconds)

    def _selection_body(self, step: StepConfig) -> dict:
        if step.method == "pasted":
            if step.subjects_file is None:
                raise HarnessError("subjects_file_required")
            text = outside_repo(step.subjects_file).read_text("utf-8")
            body = {"method": "pasted", "text": text}
            if step.roster_id:  # resolve and check eligibility against the authoritative roster
                body.update(roster_id=step.roster_id, as_of=step.as_of.isoformat() if step.as_of else None)
        else:
            if step.roster_id is None or step.as_of is None or step.sample_size is None:
                raise HarnessError("random_sample_incomplete")
            body = {"method": "random_sample", "roster_id": step.roster_id, "as_of": step.as_of.isoformat(),
                    "sample_size": step.sample_size, "seed": step.seed, "filters": step.filters}
        if step.scope_id:
            body["scope_id"] = step.scope_id
        return body

    def _scope(self, sel: dict, step: StepConfig) -> tuple[str | None, str]:
        if step.scope_id:
            return step.scope_id, "given"
        if step.scope_request is None:
            raise HarnessError("scope_id_or_scope_request_required")
        c = self.cfg
        scope = self.api.post(f"{API}/selections/{sel['selection_id']}/scope", {
            "source_ids": list(c.source_ids), "interval": {k: v.isoformat() for k, v in c.interval.items()},
            "purpose": step.scope_request.purpose, "valid_until": step.scope_request.valid_until.isoformat()})
        sid = scope["scope_id"]

        def approved():
            rows = self.api.get(f"{API}/cases/{c.case_id}/scopes")
            return any(s["scope_id"] == sid and s["status"] == "approved" for s in rows)
        return (sid, "approved") if self._wait(c.approval_timeout_seconds, approved) else (None, "approval_pending")

    def run_step(self, name: str, step: StepConfig) -> dict:
        c = self.cfg
        sel = self.api.post(f"{API}/cases/{c.case_id}/selections", self._selection_body(step))
        out: dict[str, Any] = {"selection": selection_summary(sel)}
        if not sel["subject_ids"]:
            return {**out, "run": {"state": "not_launched", "reason": "selection_empty"}}
        scope_id, scope_state = self._scope(sel, step)
        out["scope"] = {"scope_id": scope_id, "state": scope_state}
        if scope_id is None:
            return {**out, "run": {"state": "not_launched", "reason": scope_state}}
        inv = self.api.post(f"{API}/selections/{sel['selection_id']}/launch", {
            "scope_id": scope_id, "source_ids": list(c.source_ids),
            "interval": {k: v.isoformat() for k, v in c.interval.items()},
            "reason": f"internal pilot {c.record_ref} {name}", "budgets": c.budgets,
            "analysis_mode": c.analysis_mode, "test": True},
            headers={"Idempotency-Key": f"pilot-{c.record_ref}-{name}"})
        job = inv["job_id"]
        progress = self._wait(c.run_timeout_seconds, lambda: (
            p if (p := self.api.get(f"{API}/investigations/{job}/progress"))["state"] in STOPPED else None))
        progress = progress or self.api.get(f"{API}/investigations/{job}/progress")
        ended = progress["state"] in ENDED
        plan = inv["plan"]
        out["run"] = {"job_id": job, "run_id": inv["run_id"], "config_hash": plan["config_hash"],
                      "plan_subjects": len(plan["subject_ids"]), "test": plan["test"], "state": progress["state"],
                      "ended": ended, "timed_out": progress["state"] not in STOPPED,
                      "error_code": progress["error_code"], "windows_committed": progress["windows_committed"],
                      "windows_total": progress["windows_total"], "usage": progress["usage"]}
        out["subjects_accounted"] = subjects_accounted(sel, plan["subject_ids"])
        out["subject_outcomes"] = subject_outcomes(
            self.api.get(f"{API}/investigations/{job}/subjects", optional=True), ended)
        timeline = self.api.get(f"{API}/investigations/{job}/timeline", optional=True)
        out["coverage"] = timeline_summary(timeline, plan["interval"])
        coverage = self.api.get(f"{API}/investigations/{job}/coverage", optional=True)
        out["source_status"] = [{k: s[k] for k in ("id", "kind", "state", "last_success_at", "last_failure_at",
                                                    "last_failure_code")} for s in (coverage or {}).get("sources", ())]
        out["reconciliation"] = reconciliation_summary(
            self.api.get(f"{API}/investigations/{job}/reconciliation", optional=True))
        budgets = self.api.get(f"{API}/investigations/{job}/budgets", optional=True)
        out["budgets"] = None if budgets is None else {k: budgets[k] for k in (
            "original", "current", "revision", "rows_spent", "tokens_spent", "model_requests_spent", "sources")}
        out["performance"] = perf_summary(self.api.get(f"{API}/investigations/{job}/performance", optional=True))
        out["_timeline"] = timeline  # for native reconciliation; dropped before writing
        return out

    def cleanup(self, jobs: list[str]) -> dict:
        c = self.cfg
        per_job = []
        for job in jobs:
            v = self.api.get(f"{API}/investigations/{job}/cleanup", optional=True)
            per_job.append({"job_id": job, "state": "unavailable"} if v is None else {
                "job_id": job, "ended": v["ended"], "scratch": v["scratch"], "findings": v["findings"],
                "derived_rows": sum(d["rows"] for d in v["derived"]),
                "derived_rows_without_expiry": sum(d["without_expiry"] for d in v["derived"])})
        markers = ([ln.strip() for ln in outside_repo(c.markers_file).read_text("utf-8").splitlines() if ln.strip()]
                   if c.markers_file else [])
        active = {j["run_id"] for j in self.api.get(f"{API}/investigations") if j["state"] not in ENDED}
        logs = scan_files(c.log_paths, markers) if c.log_paths else None
        db_found = c.db_path is not None and Path(c.db_path).is_file()
        db = scan_db(c.db_path, markers) if db_found else None
        db_marker_tables = sorted(t for t, h in (db or {}).items() if t not in c.approved_tables
                                  and any(k.startswith("marker.") for k in h))
        diag = self.admin.get(f"{API}/settings/diagnostics", optional=True) if self.admin else None
        browser = browser_storage_check(read_json(c.browser_storage_file) if c.browser_storage_file else None)

        def scan_status(found: dict | None, marker_hits: bool) -> Status:
            if found is None:
                return "pending"
            return "fail" if marker_hits else "pending" if found else "pass"  # pattern hits: reviewer decides
        log_markers = any(k.startswith("marker.") for h in (logs or {}).get("files_with_hits", {}).values()
                          for k in h)
        checks = {
            "run_scratch": "pass" if all(j.get("scratch", {}).get("state") == "absent" for j in per_job)
            and per_job else "fail" if per_job else "pending",
            "scratch_mount": scratch_check(c.scratch_dir, active)["status"],
            "logs": "pending" if not markers else scan_status(None if logs is None else logs["files_with_hits"],
                                                              log_markers),
            "database": "unavailable" if c.db_path and not db_found else "pending" if not markers
            else scan_status(db, bool(db_marker_tables)),
            "browser_storage": browser["status"],
            "mounts": "pending",  # listed for the reviewer (and inspected on the host); never a pass by itself
        }
        return {"checks": checks, "jobs": per_job, "scratch_mount": scratch_check(c.scratch_dir, active),
                "markers_configured": len(markers),
                "logs": logs, "database": None if db is None else {"tables_with_hits": db,
                                                                    "marker_tables_not_approved": db_marker_tables},
                "browser_storage": browser,
                "mounts": None if diag is None else {"mounts": diag["mounts"], "schema_version": diag["schema_version"],
                                                     "schema_expected": diag["schema_expected"]}}

    def run(self, config_sha256: str | None = None) -> dict:
        c = self.cfg
        started = now()
        version = self.api.get(f"{API}/version")
        native = read_json(c.native_counts_file) if c.native_counts_file else {}
        steps: dict[str, dict] = {}
        for name in STEPS:
            if name not in c.steps:
                steps[name] = {"status": "pending", "reason": "step_not_configured"}
                continue
            try:
                steps[name] = self.run_step(name, c.steps[name])
            except HarnessError as e:
                steps[name] = {"status": "fail", "error": str(e)}
                continue
            steps[name]["native_reconciliation"] = reconcile_counts(
                steps[name].pop("_timeline"), native.get(name) if c.native_counts_file else None)
        jobs = [s["run"]["job_id"] for s in steps.values() if s.get("run", {}).get("job_id")]
        cleanup = self.cleanup(jobs)
        record = {
            "kind": "argus.internal_pilot_record", "record_ref": c.record_ref,
            "header": {**{f: c.header.get(f, "pending") for f in HEADER_FIELDS},
                       "app_version": version.get("app_version"), "contracts": version.get("contracts"),
                       "pilot_config_sha256": config_sha256, "run_ids": [s["run"]["run_id"] for s in steps.values()
                                                                        if s.get("run", {}).get("run_id")],
                       "plan_config_hashes": sorted({s["run"]["config_hash"] for s in steps.values()
                                                     if s.get("run", {}).get("config_hash")}),
                       "requested_interval": {k: v.isoformat() for k, v in c.interval.items()},
                       "time_start": started, "time_end": now()},
            "steps": steps, "cleanup": cleanup}
        record["checks"] = checks(record)
        return record


def _step_status(s: dict, key: str) -> Status:
    if "run" not in s:
        return s.get("status", "pending")
    if not s["run"].get("ended"):
        return "pending"
    return s.get(key, {}).get("status", "pending")


def checks(record: dict) -> dict[str, dict]:
    """Status per internal checklist check covered by 18A. Nothing is aggregated into a pass while any is open."""
    st = record["steps"]
    lists = [st[n] for n in ("small_list", "sample")]

    def pilot_list() -> Status:
        if any("run" not in s for s in lists):
            return worst(s.get("status", "pending") for s in lists if "run" not in s)
        if not all(s["run"].get("ended") for s in lists):
            return "pending"
        return "pass" if all(s.get("subjects_accounted") for s in lists) else "fail"
    out = {
        "1_single_subject": _step_status(st["baseline"], "native_reconciliation"),
        "2_pilot_list": pilot_list(),
        "3_coverage": "pending",  # needs the reviewer to confirm incomplete analyses are marked in UI and report
        "7_resource_use": worst(_step_status(s, "performance") for s in st.values()),
        "8_cleanup": worst(record["cleanup"]["checks"].values()),
    }
    out["aggregate"] = "pass" if all(v == "pass" for v in out.values()) else worst(out.values())
    return {k: {"status": v} for k, v in out.items()}


# Markdown summary (counts only) -----------------------------------------------------------------------------

def markdown(record: dict) -> str:
    h = record["header"]
    lines = [f"# Internal pilot record {record['record_ref']}", "",
             "Counts, codes, dates and internal references only. Keep inside the approved intranet store.", "",
             "## Header", "", "| Field | Value |", "|---|---|"]
    lines += [f"| {k} | {h[k]} |" for k in (*HEADER_FIELDS, "app_version", "pilot_config_sha256", "time_start",
                                             "time_end")]
    lines += [f"| run_ids | {', '.join(h['run_ids']) or 'none'} |",
              f"| requested_interval | {h['requested_interval']['start']} to {h['requested_interval']['end']} |",
              "", "## Checks", "", "| Check | Status |", "|---|---|"]
    lines += [f"| {k} | {v['status']} |" for k, v in record["checks"].items()]
    for name, s in record["steps"].items():
        lines += ["", f"## {name}", ""]
        if "selection" not in s:
            lines.append(f"- status: {s.get('status')} ({s.get('reason') or s.get('error')})")
            continue
        sel = s["selection"]
        lines.append(f"- selection: raw {sel['raw_count']}, unique {sel['unique_count']}, selected {sel['selected']}, "
                     f"excluded {sel['excluded_by_reason'] or 'none'}")
        if "sample_size" in sel:
            lines.append(f"- sample: requested {sel['sample_size']}, eligible {sel['eligible_count']}, "
                         f"shortage {sel['shortage']} (underfilled: {sel['underfilled']}), seed {sel['seed']}")
        r = s["run"]
        lines.append(f"- run: {r.get('job_id', '-')} state {r['state']}"
                     + (f", windows {r['windows_committed']} of {r['windows_total'] if r['windows_total'] is not None else 'unknown'}"
                        if "windows_committed" in r else ""))
        if "subject_outcomes" in s:
            lines.append(f"- subjects: {s['subject_outcomes']}")
        for src, c in (s.get("coverage", {}).get("sources") or {}).items():
            lines.append(f"- {src}: examined days {c['days_by_state'].get('examined', 0)} of requested "
                         f"{c['requested_days']} (missing history {c['missing_history_days']}), events "
                         f"{c['events_examined']}, first {c['first_examined_day']}")
        rec = s.get("reconciliation", {})
        if rec.get("state") not in (None, "unavailable"):
            lines.append(f"- omitted periods by cause: {rec['omitted_periods_by_cause'] or 'none'}; unresolved "
                         f"identities: {rec['unresolved_identities']['total']}")
        nat = s.get("native_reconciliation", {})
        lines.append(f"- native reconciliation: {nat.get('status')}"
                     + "".join(f"; {src}: compared {v.get('compared')}, differences {len(v.get('differences', ()))}, "
                               f"not examined {len(v.get('not_examined', ()))}"
                               for src, v in (nat.get("sources") or {}).items()))
        lines.append(f"- performance: {s.get('performance', {}).get('status')}")
    cl = record["cleanup"]
    lines += ["", "## Cleanup", "", "| Item | Status |", "|---|---|"]
    lines += [f"| {k} | {v} |" for k, v in cl["checks"].items()]
    lines += ["", "Every check not `pass` needs an owner, a reviewer and a follow-up in the internal record.", ""]
    return "\n".join(lines)


# CLI --------------------------------------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m argus.evaluation.pilot", description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", type=Path, required=True, help="pilot configuration JSON (outside the repo)")
    ap.add_argument("--out", type=Path, required=True, help="output directory for the record (outside the repo)")
    ap.add_argument("--base-url", default=os.environ.get("ARGUS_BASE_URL", "http://127.0.0.1:8000"))
    ap.add_argument("--session-file", type=Path, help="analyst session token file (else $ARGUS_SESSION_TOKEN)")
    ap.add_argument("--admin-session-file", type=Path, help="settings admin token file, for the mounts listing")
    ap.add_argument("--ca-bundle", type=Path)
    a = ap.parse_args(argv)
    try:
        outside_repo(a.out)
        cfg = PilotConfig.model_validate(read_json(a.config))
        api = Api(client_from_args(a.base_url, a.session_file, a.ca_bundle, "ARGUS_SESSION_TOKEN"), PILOT_WRITES)
        admin = Api(client_from_args(a.base_url, a.admin_session_file, a.ca_bundle, "")) \
            if a.admin_session_file else None
        record = Pilot(api, cfg, admin).run(sha256_file(a.config))
        paths = write_record(a.out, f"{cfg.record_ref}.pilot", record, markdown(record))
    except ValidationError as e:  # field locations only: operator values are not echoed
        fields = sorted({".".join(map(str, x["loc"])) for x in e.errors(include_input=False)})
        print(f"pilot: invalid input fields: {', '.join(fields)}", file=sys.stderr)
        return 2
    except (HarnessError, ValueError, OSError, httpx.HTTPError) as e:
        print(f"pilot: refused or failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    print(f"pilot record written: {paths[0]} and {paths[1]}; aggregate {record['checks']['aggregate']['status']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
