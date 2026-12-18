"""21A shared deployment for the integrated acceptance suites: the real app (all modules enabled), real runners and
a real Worker over a tmp file export, driven through the HTTP API.

Structural fixtures only (AGENTS.md): opaque tokens (subj-a, src-1, res-1), a handful of rows built inline in a
tmp export, test-mode runs, explicit test values for every limit (P-007, not production policy).

Fault injection stays outside the product code:
- `Flaky` wraps the real adapter factory (`app.state.adapter_factory`, the seam the API and runners use) and makes
  the real file-export adapter raise `ConnectionError` while the source is "down" (all days, or chosen days);
- a model provider is configured through the admin API on a loopback port with nothing listening, so every model
  call fails with a genuine transport error (connection refused) on the deployment path;
- scratch quota and restarts use real Settings and new Worker instances with an injected clock.
"""

import json
import socket
import threading
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from _frameworks_support import catalog as framework_catalog
from fastapi.testclient import TestClient

from argus.analytics import AnalyticsConfig
from argus.api.assistant_routes import AssistantConfig
from argus.api.frameworks_routes import MappingConfig
from argus.app import create_app
from argus.auth import create_session, create_user
from argus.commands import CommandConfig, ReviewConfig
from argus.commands import SummaryConfig as CommandSummaryConfig
from argus.correlation import summaries as sm
from argus.correlation.model import CorrelationConfig, KeyRule
from argus.db import SourceConfig, save_source
from argus.discovery import DiscoveryConfig
from argus.discovery.candidates import ChallengeConfig, ConsequentialPolicy
from argus.inference.scoped import SessionLimits
from argus.inference.service import Limits
from argus.jobs.binding import default_factory
from argus.registry import MANIFESTS
from argus.rules.proposal import RulesConfig
from argus.settings import Settings
from argus.worker import Worker

API = "/api/v1"
PW = "testpass0001"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)
DAYS = 8  # run interval: days 0..7
SUBJECTS = ("subj-a", "subj-b", "subj-c", "subj-d")
SPIKE = (5, "subj-a")  # (day, subject) with extra rows so discovery has a candidate window

DEFINITION = {
    "format": {"kind": "csv", "encoding": "utf-8", "delimiter": ",", "quotechar": '"'},
    "mapping": {"id": "map-1", "version": "1", "approved": True, "approved_by": "reviewer-1", "timestamp_field": "ts",
                "subject_field": "subj",
                "fields": {"source_event_id": "eid", "resource": "res", "action": "act", "device_ref": "dev"},
                "timestamp_formats": ["iso8601"], "timestamps_carry_offset": True, "precision": "second"},
    "bounds": {"max_file_bytes": 200_000, "max_rows": 1000, "max_record_bytes": 400, "max_field_chars": 60,
               "max_fields": 10, "max_page_size": 50},
}

# Test values (P-007), not production policy.
MODEL_LIMITS = Limits(requests=4, output_retries=1, tool_calls=6, total_tokens=None, timeout_seconds=5)
SESSION = SessionLimits(model=MODEL_LIMITS, events_per_call=20, events_per_session=60, scope_violations=4,
                        concurrent_sessions=4, field_chars=200, source_timeout_seconds=5)
ANALYTICS = AnalyticsConfig(lookback_days=7, min_support=2, comparison="all_days")
CHALLENGE = ChallengeConfig(session=SESSION, context_days=0, deepen_max_days=1, deepen_max_requests=1,
                            consequential=ConsequentialPolicy(alert_referenced=True, min_severity="high",
                                                              min_evidence_confidence=None))
DISCOVERY = DiscoveryConfig(min_robust_z=2.0, join_gap_days=0, max_candidates=10, review_top_k=2,
                            review_context_days=0, review=SESSION, challenge=CHALLENGE)
SUMMARY = sm.SummaryConfig(session_gap_seconds=600, max_span_seconds=2 * 86400, max_events=50,
                           source_timeout_seconds=5, narrative=sm.NarrativeLimits(model=MODEL_LIMITS,
                                                                                  scope_violations=4))
CORRELATION = CorrelationConfig(
    keys=(KeyRule(name="res", label="resource", column="resource", strength="shared_resource",
                  pattern=r"res-\d+", case_insensitive=False),),
    max_link_seconds=600, max_uncertainty_seconds=120, clock_skew_seconds={"src-1": 0}, copy_tolerance_seconds=1,
    max_before_seconds=86400, max_after_seconds=86400, max_events=100, max_fan_out=5, max_depth=3,
    max_co_occurrences=10, source_timeout_seconds=5)
COMMANDS = ReviewConfig(
    parse=CommandConfig(max_chars=4096, max_tokens=64, max_nesting=2, max_lineage_depth=4,
                        max_parent_age=timedelta(days=1), long_command_chars=1000, min_base64_chars=40,
                        min_obfuscation_hits=2),
    max_scan_events=200, scan_page_size=50,
    summary=CommandSummaryConfig(requests=2, output_retries=1, total_tokens=None, timeout_seconds=5,
                                 field_chars=200))
MAPPING = MappingConfig(max_records=5, model=MODEL_LIMITS)
ASSISTANT = AssistantConfig(plan=MODEL_LIMITS, ask=SESSION)
RULES = RulesConfig(proposal=MODEL_LIMITS)
MODEL_TASKS = ("discovery.context", "discovery.challenge", "commands.summary", "detection.mapping",
               "assistant.plan", "assistant.ask", "rules.proposal")


def at(day: int, hour: int = 0) -> datetime:
    return T0 + day * DAY + timedelta(hours=hour)


def interval(start_day: int = 0, days: int = DAYS) -> dict[str, str]:
    return {"start": at(start_day).isoformat(), "end": at(start_day + days).isoformat()}


def rows() -> list[dict[str, str]]:
    """Two to four rows per subject per day, ten on SPIKE: opaque tokens only."""
    out: list[dict[str, str]] = []
    for day in range(DAYS):
        for subj in SUBJECTS:
            hours = (9, 10, 11, 12, 13, 14, 15, 16, 17, 18) if (day, subj) == SPIKE else (9, 10, 11, 12)[:2 + day % 3]
            for hour in hours:
                n = len(out)
                out.append({"ts": at(day, hour).isoformat(), "subj": subj, "res": f"res-{n % 3}", "act": "act-1",
                            "dev": f"dev-{subj[-1]}", "eid": f"eid-{n}"})
    return out


ROWS = rows()


def expected(subjects, day: int) -> int:
    """Rows of the export for these subjects on this day (what a complete examination must count)."""
    return sum(1 for r in ROWS if r["subj"] in subjects and r["ts"].startswith(at(day).date().isoformat()))


# Fault injection --------------------------------------------------------------------------------------------

class SourceDown(ConnectionError):
    """Raised by the wrapped adapter while its source is disconnected."""


class Crash(BaseException):
    """Stands in for the process dying mid-run: nothing in the product catches it, no outcome is written."""


@dataclass
class Flaky:
    """Real adapter factory with a switch: while `down` (or for requests starting on a day in `down_days`) every
    source call raises SourceDown; a page stream starting on a day in `break_after_pages` delivers that many pages
    and then raises SourceDown. `calls` counts source calls by operation."""

    down: bool = False
    down_days: set[date] = field(default_factory=set)
    # day -> pages delivered before the stream breaks (an outage in the middle of a window)
    break_after_pages: dict[date, int] = field(default_factory=dict)
    crash_days: set[date] = field(default_factory=set)  # a page stream starting on these days kills the process
    # day -> (entered, release): a page stream starting on that day signals `entered`, then waits for `release`
    hold: dict[date, tuple[threading.Event, threading.Event]] = field(default_factory=dict)
    calls: dict[str, int] = field(default_factory=dict)

    def factory(self, cfg, settings, **kw):
        return FlakyAdapter(default_factory(cfg, settings, **kw), self)

    def check(self, op: str, request) -> None:
        self.calls[op] = self.calls.get(op, 0) + 1
        start = getattr(getattr(request, "interval", None), "start", None)
        if self.down or (start is not None and start.date() in self.down_days):
            raise SourceDown("source-down")


class FlakyAdapter:
    def __init__(self, inner, ctl: Flaky):
        self._inner, self._ctl = inner, ctl

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def estimate(self, request):
        self._ctl.check("estimate", request)
        return await self._inner.estimate(request)

    async def aggregate(self, request):
        self._ctl.check("aggregate", request)
        return await self._inner.aggregate(request)

    def stream_pages(self, request):
        self._ctl.check("stream_pages", request)
        day = request.interval.start.date()
        if day in self._ctl.crash_days:
            raise Crash
        if day in self._ctl.hold:
            entered, release = self._ctl.hold[day]
            entered.set()
            assert release.wait(30), "held source call was never released"
        pages = self._inner.stream_pages(request)
        cut = self._ctl.break_after_pages.get(request.interval.start.date())
        return pages if cut is None else _broken(pages, cut)

    async def evidence_lookup(self, ref, request):
        self._ctl.check("evidence_lookup", request)
        return await self._inner.evidence_lookup(ref, request)


async def _broken(pages, cut: int):
    n = 0
    async for page in pages:
        if n == cut:
            raise SourceDown("source-down")
        n += 1
        yield page
    if n <= cut:  # fewer pages than the cut: the stream still breaks before it ends
        raise SourceDown("source-down")


def refused_port() -> int:
    """A loopback port with nothing listening: connecting to it is refused (a real transport error)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# World ------------------------------------------------------------------------------------------------------

@dataclass
class World:
    settings: Settings
    app: Any
    db: Any
    c: TestClient
    flaky: Flaky
    h: dict[str, dict[str, str]]
    users: dict[str, str]
    keys: int = 0
    worker: Worker | None = None

    def open(self) -> None:
        """Create the app on the deployment's state (also used to restart it with changed settings)."""
        app = create_app(self.settings)
        app.state.adapter_factory = self.flaky.factory
        for name, value in (("discovery_config", DISCOVERY), ("summary_config", SUMMARY),
                            ("correlation_config", CORRELATION), ("commands_config", COMMANDS),
                            ("mapping_config", MAPPING), ("assistant_config", ASSISTANT),
                            ("rules_config", RULES)):
            setattr(app.state, name, value)
        framework_catalog(self.settings.frameworks_dir.parent)
        self.app, self.db, self.c, self.worker = app, app.state.db, TestClient(app), None

    def restart(self, *, clean: bool = True, **settings) -> None:
        """Operator restart over the same state, scratch and configuration directories, optionally with changed
        settings. clean: the old worker shuts down and releases its lease; otherwise it is simply dropped (a
        killed process) and its lease must expire before a new worker may start."""
        if clean and self.worker is not None:
            self.worker.release()
        self.settings = self.settings.model_copy(update=settings)
        self.open()

    def login(self) -> None:
        """Fresh sessions for every account (after a purge that expired the old ones)."""
        with self.db.transaction() as conn:
            for name, uid in self.users.items():
                self.h[name] = {"Authorization": f"Bearer {create_session(conn, uid, timedelta(hours=1))}"}

    # HTTP ---------------------------------------------------------------------------------------------------
    def call(self, method: str, path: str, user: str | None, **kw) -> httpx.Response:
        headers = {**(self.h[user] if user else {}), **kw.pop("headers", {})}
        return self.c.request(method, f"{API}{path}", headers=headers, **kw)

    def ok(self, method: str, path: str, user: str | None, *codes: int, **kw) -> dict:
        r = self.call(method, path, user, **kw)
        assert r.status_code in (codes or (200, 201)), (method, path, r.status_code, r.text[:800])
        return r.json() if r.content else {}

    def get(self, path: str, user: str, **params) -> dict:
        return self.ok("GET", path, user, params=params)

    # Case flow ----------------------------------------------------------------------------------------------
    def case(self, user: str, title: str = "case-1") -> str:
        return self.ok("POST", "/cases", user, json={"title": title})["case_id"]

    def scope(self, user: str, case: str, subjects=SUBJECTS[:2], iv=None, approver: str = "approver-1") -> str:
        sid = self.ok("POST", f"/cases/{case}/scopes", user, json={
            "subject_ids": list(subjects), "source_ids": ["src-1"], "interval": iv or interval(),
            "purpose": "purpose-a", "valid_until": (datetime.now(UTC) + DAY).isoformat()})["scope_id"]
        if approver:
            assert self.ok("POST", f"/cases/{case}/scopes/{sid}/approve", approver)["status"] == "approved"
        return sid

    def launch(self, user: str, case: str, scope: str, subjects=SUBJECTS[:2], *, key: str | None = None,
               mode: str = "exhaustive", iv=None, budgets=None) -> tuple[str, int]:
        """Selection (pasted) -> launch over the approved scope. Returns (job_id, HTTP status)."""
        if key is None:
            self.keys += 1
            key = f"k-{user}-{self.keys}"
        sel = self.ok("POST", f"/cases/{case}/selections", user, json={"method": "pasted",
                                                                       "text": " ".join(subjects)})
        return self.launch_selection(user, sel["selection_id"], scope, key=key, mode=mode, iv=iv, budgets=budgets)

    def launch_selection(self, user: str, selection: str, scope: str, *, key: str, mode: str = "exhaustive",
                         iv=None, budgets=None) -> tuple[str, int]:
        r = self.call("POST", f"/selections/{selection}/launch", user, headers={"Idempotency-Key": key}, json={
            "scope_id": scope, "source_ids": ["src-1"], "interval": iv or interval(), "reason": "reason-a",
            "analysis_mode": mode, "budgets": budgets or {}})
        assert r.status_code in (200, 201), r.text[:800]
        return r.json()["job_id"], r.status_code

    def new_worker(self, **kw) -> Worker:
        w = Worker(self.settings, self.db, self.app.state.runners, **kw)
        return w

    def run(self, job: str, worker: Worker | None = None) -> dict:
        """Process exactly this job on a worker (the deployment's single worker by default)."""
        if worker is None:
            if self.worker is None:
                self.worker = self.new_worker()
                assert self.worker.startup()
            worker = self.worker
        assert worker.run_once() == job
        return self.job(job)

    def job(self, job: str) -> dict:
        with self.db.transaction() as conn:
            return dict(conn.execute("SELECT * FROM jobs WHERE id = ?", (job,)).fetchone())

    def resume(self, user: str, job: str) -> dict:
        return self.ok("POST", f"/investigations/{job}/resume", user)

    def count(self, sql: str, *args) -> int:
        with self.db.transaction() as conn:
            return conn.execute(sql, args).fetchone()[0]

    # Model provider -----------------------------------------------------------------------------------------
    def configure_unreachable_model(self, port: int) -> None:
        """Every model task on one approved route whose endpoint refuses connections (provider down)."""
        self.ok("PUT", "/settings/models/prov-1", "admin-1", json={
            "id": "prov-1", "kind": "openai_compatible", "base_url": f"http://127.0.0.1:{port}/v1",
            "assignments": {t: "m-1" for t in MODEL_TASKS},
            "allowed_data_classes": ["metadata", "identity", "event_fields", "command_text", "free_text_content",
                                     "rule_request"],
            "max_concurrent": 2, "max_queued": 4})


def build(tmp: Path, *, scratch_quota_bytes: int = 2_000_000, retention_days: int | None = None,
          background_review: bool = False, model_port: int | None = None, page_rows: int | None = None) -> World:
    """The deployment. `background_review` writes an approved discovery.json so the worker's 07C review pass
    runs after each pipeline run; `model_port` allowlists loopback for a provider configured later."""
    imports = tmp / "imports"
    imports.mkdir()
    lines = ["ts,subj,res,act,dev,eid"] + [",".join(r.values()) for r in ROWS]
    (imports / "export.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    config = tmp / "config"
    (config / "sources").mkdir(parents=True)
    (config / "sources" / "def-1.json").write_text(json.dumps(DEFINITION))
    envelope = {"approved": True, "approved_by": "ref-1", "version": "v-1"}
    (config / "analytics.json").write_text(json.dumps({**envelope, "config": ANALYTICS.model_dump(mode="json")}))
    if background_review:
        (config / "discovery.json").write_text(json.dumps({**envelope, "config": DISCOVERY.model_dump(mode="json")}))
    loopback = frozenset({f"127.0.0.1:{model_port}"}) if model_port else frozenset()
    settings = Settings(state_dir=tmp / "state", scratch_dir=tmp / "scratch", config_dir=config, import_dir=imports,
                        frameworks_dir=tmp / "fw" / "frameworks", secrets_dir=tmp / "secrets", worker_in_process=False,
                        enabled_modules={m.id for m in MANIFESTS}, scratch_quota_bytes=scratch_quota_bytes,
                        scratch_total_bytes=max(scratch_quota_bytes * 10, 20_000_000),
                        pipeline_memory_bytes=50_000_000, pipeline_batch_rows=50,
                        pipeline_page_rows=page_rows, worker_poll_seconds=0.02, worker_lease_seconds=30.0,
                        egress_allowlist=loopback, egress_http_allowlist=loopback)
    w = World(settings=settings, app=None, db=None, c=None, flaky=Flaky(), h={}, users={})
    w.open()
    with w.db.transaction() as conn:
        for name, roles in (("admin-1", {"admin"}), ("approver-1", {"approver"}), ("user-a", {"analyst"}),
                            ("user-b", {"analyst"})):
            w.users[name] = create_user(conn, name, PW, roles)
        save_source(conn, SourceConfig(id="src-1", kind="file_export", name="source-1", read_only=True, options={
            "path": str(imports / "export.csv"), "definition": "def-1", "subject_identity": "direct",
            "link_template": "https://viewer.internal/doc/{source_id}?loc={raw_locator}"}))
    w.login()
    if retention_days is not None:
        w.ok("PUT", "/settings/retention/checkpoints", "admin-1", json={"days": retention_days})
    return w
