"""04D cross-connector coverage conformance: the same coverage semantics for every source adapter.

Each kit builds a real adapter (file_export, elastic, splunk, sql, rest) over the fake its unit tests use (tmp
files, httpx.MockTransport fakes, an SQLite stand-in for a DB-API driver) and runs it through the planned
runner (04B) on a real worker. Scenarios: retention boundary, permission gap, late arrival, schema drift and
outage. The invariant checked everywhere: no failed, unauthorized, truncated or otherwise unexamined window has
a count of 0 in features or in the coverage API; unknown stays null.

Where an adapter cannot support a scenario the test is a strict xfail naming why (docs/validation/
coverage_conformance.md has the matrix). Structural fixtures only: opaque tokens, a handful of inline rows.
"""

import asyncio
import json
import os
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import test_adapters_elastic as es_t
import test_adapters_rest as rest_t
import test_adapters_splunk as sp_t
import test_adapters_sql as sql_t
from _worker_support import Clock, job, make_db, requeue
from _worker_support import settings as worker_settings

from argus.adapters.common import FieldMapping
from argus.adapters.elastic import ElasticAdapter
from argus.adapters.file_export import FileExportAdapter, FileFormat, ImportBounds, stage_file
from argus.adapters.rest import RestAdapter
from argus.adapters.splunk import SplunkAdapter
from argus.adapters.sql import SqlViewAdapter, check_view
from argus.api import runs
from argus.auth import Principal, create_user
from argus.cases import create_case
from argus.contracts import CoverageState, Interval, JobState, RunPlan, SourceRequest
from argus.db import SourceConfig, save_source
from argus.db.source_status import load_contacts
from argus.jobs import create_job, set_state
from argus.pipeline import SourceBinding, read_features
from argus.pipeline.planner import KIND
from argus.pipeline.planner import run as planned_run
from argus.registry import MANIFESTS, ModuleRegistry, Probe
from argus.settings import Settings
from argus.worker import Runner, Worker

T0 = datetime(2026, 1, 1, tzinfo=UTC)
DAYS = 4
SRC = "src-1"
SUBJ = ("subj-a",)
FIELDS = ("resource", "action")
Rec = tuple[datetime, str, str | None]  # (timestamp, subject, resource); resource None: the field is missing


def at(day: int, hour: int = 10) -> datetime:
    return T0 + timedelta(days=day, hours=hour)


# The source's history starts well before the plan (another subject's record 30 days earlier).
BASE: list[Rec] = [(at(-30), "subj-b", "res-0")] + [(at(d), "subj-a", f"res-{d}") for d in range(DAYS)] + [
    (at(1, 12), "subj-b", "res-9")]


def _mapping(mid: str, ts: str, subj: str, fields: dict[str, str], precision: str) -> FieldMapping:
    return FieldMapping(id=mid, version="1", approved=True, approved_by="reviewer-1", timestamp_field=ts,
                        subject_field=subj, fields=fields, timestamp_formats=("iso8601",),
                        timestamps_carry_offset=True, precision=precision, required=("res",))


def _z(ts: datetime) -> str:
    return ts.isoformat().replace("+00:00", "Z")


# --- kits: one real adapter per connector over its fake ------------------------------------------------------

class Handle:
    """A source with switchable faults. `bind(ctx)` returns the adapter for a pipeline attempt."""

    def __init__(self) -> None:
        self.denied = False
        self.down = False

    def deny(self) -> None:
        self.denied = True

    def outage(self, on: bool = True) -> None:
        self.down = on

    def bind(self, ctx=None):
        return self.adapter

    def add(self, rec: Rec) -> None:
        raise NotImplementedError

    def declare_retention(self, floor: datetime) -> None:
        """Make the source's history start at `floor` as this connector learns it: queried (sql, elastic: nothing
        to do, the records start there) or declared in the approved definition (splunk, rest: retention days;
        file export: the covered period)."""


# Elasticsearch / OpenSearch ---------------------------------------------------------------------------------

class ConfCluster(es_t.FakeCluster):
    """The 03B fake plus switchable faults and the retention-floor `min` aggregation."""

    def __init__(self, docs, handle: Handle):
        super().__init__(docs)
        self.h = handle

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.h.down:
            raise httpx.ConnectError("source down")
        if self.h.denied:
            return httpx.Response(403, json={"error": {"type": "security_exception"}})
        body = json.loads(request.content) if request.content else None
        if isinstance(body, dict) and "retention_floor" in (body.get("aggs") or {}):
            f = body["aggs"]["retention_floor"]["min"]["field"]
            values = [es_t._ms(d["_source"][f]) for d in self.docs if f in d["_source"]]
            return httpx.Response(200, json={"timed_out": False, "_shards": {"total": 1, "failed": 0},
                                             "aggregations": {"retention_floor": {
                                                 "value": float(min(values)) if values else None}}})
        return super().handle(request)


class ElasticHandle(Handle):
    MAPPING = _mapping("map-es", "ts", "subj", {"resource": "res", "action": "act"}, "millisecond")

    def __init__(self, tmp_path: Path, recs: list[Rec], filter_drift: bool):
        super().__init__()
        tmp_path.mkdir(parents=True, exist_ok=True)
        self.filter_drift = filter_drift
        self.fake = ConfCluster([], self)
        for r in recs:
            self.add(r)
        src = SourceConfig(id=SRC, kind="elastic", name="es-1", read_only=True, secret_ref="es-key",
                           options=es_t.OPTS)
        self.fake.mappings = {"uam-1": {"ts", "subj_v2" if filter_drift else "subj", "res", "act", "uid"}}
        self.adapter = ElasticAdapter(src, self.MAPPING, es_t._settings(tmp_path), transport=self.fake.transport())

    def add(self, rec: Rec) -> None:
        ts, subj, res = rec
        n = len(self.fake.docs)
        doc = {"ts": _z(ts), "subj_v2" if self.filter_drift else "subj": subj, "act": "act-1", "uid": f"u-{n:03d}"}
        doc["res" if res is not None else "res_v2"] = res or "res-x"
        self.fake.docs.append({"_index": "uam-1", "_id": f"id-{n}", "_source": doc})


# Splunk -----------------------------------------------------------------------------------------------------

class ConfSplunk(sp_t.FakeSplunk):
    """The 03C fake answering each job from its own time range, subjects and `stats count` tail."""

    def __init__(self, rows: list[dict], handle: Handle):
        super().__init__([], polls_until_done=1)
        self.source_rows, self.h = rows, handle

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.h.down:
            raise httpx.ConnectError("source down")
        if self.h.denied:
            return httpx.Response(401, json={"messages": [{"type": "WARN", "text": "not authenticated"}]})
        sid = request.url.path.removeprefix(sp_t.JOBS + "/").split("/")[0]
        if sid in self.jobs:
            form = self.jobs[sid]["form"]
            if "argus_total" in form["search"]:  # the adapter's mapping validation job
                self.jobs[sid]["rows"] = sp_t.field_check(self.source_rows, form)
            else:
                self.rows = self._answer(form)
        return super().handle(request)

    def _answer(self, form: dict) -> list[dict]:
        lo, hi = float(form["earliest_time"]), float(form["latest_time"])
        subjects = set(re.findall(r"'user'=\"([^\"]*)\"", form["search"]))
        hits = [r for r in self.source_rows if r.get("user") in subjects
                and lo <= datetime.fromisoformat(r["_time"]).timestamp() < hi]
        step = re.search(r"floor\(_time/(\d+)\)\*", form["search"])
        if step is None:
            return hits
        s = int(step[1])
        counts = Counter((int(datetime.fromisoformat(r["_time"]).timestamp()) // s * s, r["user"]) for r in hits)
        return [{"argus_bucket": str(b), "user": u, "count": str(n)} for (b, u), n in sorted(counts.items())]


class SplunkHandle(Handle):
    MAPPING = _mapping("map-sp", "_time", "user", {"resource": "res", "action": "act"}, "millisecond")

    def __init__(self, tmp_path: Path, recs: list[Rec], filter_drift: bool):
        super().__init__()
        tmp_path.mkdir(parents=True, exist_ok=True)
        self.filter_drift = filter_drift
        self.fake = ConfSplunk([], self)
        for r in recs:
            self.add(r)
        self.src, self.settings = SourceConfig(id=SRC, kind="splunk", name="sp-1", read_only=True,
                                               secret_ref="sp-token", options=sp_t.OPTS), sp_t._settings(tmp_path)
        self.adapter = SplunkAdapter(self.src, self.MAPPING, sp_t.TEMPLATE, self.settings,
                                     transport=self.fake.transport())

    def declare_retention(self, floor: datetime) -> None:
        self.adapter = SplunkAdapter(self.src, self.MAPPING, sp_t.TEMPLATE, self.settings,
                                     transport=self.fake.transport(), retention_days=30,
                                     now=lambda: floor + timedelta(days=30))

    def add(self, rec: Rec) -> None:
        ts, subj, res = rec
        row = {"_time": ts.isoformat(timespec="milliseconds"), "user_v2" if self.filter_drift else "user": subj,
               "act": "act-1"}
        row["res" if res is not None else "res_v2"] = res or "res-x"
        self.fake.source_rows.append(row)


# Internal REST ----------------------------------------------------------------------------------------------

class RestHandle(Handle):
    """Token-paged events endpoint filtering by its own subject/from/to parameters (server side, like a real API),
    so a renamed response field reaches the adapter as unmappable records."""

    MAPPING = FieldMapping(id="rest-map", version="1", approved=True, approved_by="reviewer-1", timestamp_field="ts",
                           subject_field="subject.id", fields={"resource": "res", "source_event_id": "id",
                                                               "action": "act"},
                           timestamp_formats=("iso8601",), timestamps_carry_offset=True, precision="second",
                           required=("res",))

    def __init__(self, tmp_path: Path, recs: list[Rec], filter_drift: bool):
        super().__init__()
        tmp_path.mkdir(parents=True, exist_ok=True)
        self.recs, self.filter_drift = list(recs), filter_drift

        async def no_sleep(_):
            return None

        self.settings, self.no_sleep = rest_t._settings(tmp_path), no_sleep
        self.adapter = RestAdapter(rest_t.SRC, rest_t._connector(mapping=self.MAPPING), self.settings,
                                   transport=httpx.MockTransport(self.serve), sleep=no_sleep)

    def declare_retention(self, floor: datetime) -> None:
        self.adapter = RestAdapter(rest_t.SRC, rest_t._connector(mapping=self.MAPPING, retention_days=30),
                                   self.settings, transport=httpx.MockTransport(self.serve), sleep=self.no_sleep,
                                   now=lambda: floor + timedelta(days=30))

    def add(self, rec: Rec) -> None:
        self.recs.append(rec)

    def _item(self, n: int, rec: Rec) -> dict:
        ts, subj, res = rec
        item = {"id": f"ev-{n}", "ts": _z(ts), "principal" if self.filter_drift else "subject": {"id": subj},
                "act": "act-1"}
        item["res" if res is not None else "res_v2"] = res or "res-x"
        return item

    def serve(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("source down")
        if self.denied:
            return httpx.Response(403, json={})
        if not request.url.path.endswith("/events"):
            return httpx.Response(404, json={})
        p = request.url.params
        subjects = set(p.get_list("subject"))
        lo, hi = datetime.fromisoformat(p["from"]), datetime.fromisoformat(p["to"])
        items = [self._item(n, r) for n, r in enumerate(self.recs) if r[1] in subjects and lo <= r[0] < hi]
        start, size = int(p.get("page_token") or 0), int(p["limit"])
        nxt = str(start + size) if start + size < len(items) else None
        return httpx.Response(200, json={"data": {"items": items[start:start + size], "next": nxt,
                                                  "total": len(items)}})


# SQL view (SQLite stand-in for the DB-API driver) ------------------------------------------------------------

class InsufficientPrivilege(Exception):  # psycopg.errors.InsufficientPrivilege: SQLSTATE 42501
    sqlstate = "42501"


class _DeniedCursor:
    description = None

    def execute(self, sql, params=()):
        raise InsufficientPrivilege("permission denied")


class SqlHandle(Handle):
    def __init__(self, tmp_path: Path, recs: list[Rec], filter_drift: bool):
        super().__init__()
        tmp_path.mkdir(parents=True, exist_ok=True)
        self.path = tmp_path / "view.sqlite"
        self.subj_col = "subj_v2" if filter_drift else "subj"
        with sqlite3.connect(self.path) as c:
            c.execute(f"CREATE TABLE activity (id INTEGER, ts TSTEXT, {self.subj_col} TEXT, res TEXT, act TEXT)")
        for r in recs:
            self.add(r)
        self.view = sql_t._view(relation="activity", mapping=sql_t._mapping(required=("res",)))
        self.adapter = SqlViewAdapter(sql_t.SRC, self.view, Settings(state_dir=tmp_path / "state"),
                                      connect=self.connect, dialect=sql_t.SQLITE)

    def connect(self):
        if self.down:
            raise ConnectionRefusedError("source down")
        conn = sql_t._Conn(self.path, [])
        # like the real dialects, an unknown quoted column is an error, not a string literal (SQLite DQS quirk)
        conn.c.setconfig(sqlite3.SQLITE_DBCONFIG_DQS_DML, False)
        if self.denied:
            conn.cursor = _DeniedCursor
        return conn

    def add(self, rec: Rec) -> None:
        ts, subj, res = rec
        with sqlite3.connect(self.path) as c:
            n = c.execute("SELECT count(*) FROM activity").fetchone()[0]
            c.execute("INSERT INTO activity VALUES (?, ?, ?, ?, ?)", (n + 1, ts.isoformat(" "), subj, res, "act-1"))


# File export ----------------------------------------------------------------------------------------------

BOUNDS = ImportBounds(max_file_bytes=100_000, max_rows=1000, max_record_bytes=500, max_field_chars=100,
                      max_fields=10, max_page_size=2)
CSV = FileFormat(kind="csv", encoding="utf-8", delimiter=",", quotechar='"')


class FileHandle(Handle):
    """A designated CSV export, staged into the run's scratch at bind time (a resume re-stages it)."""

    MAPPING = _mapping("map-file", "ts", "subj", {"resource": "res", "action": "act"}, "second")

    def __init__(self, tmp_path: Path, recs: list[Rec], filter_drift: bool):
        super().__init__()
        (tmp_path / "orig").mkdir(parents=True, exist_ok=True)
        self.original, self.scratch = tmp_path / "orig" / "export.csv", tmp_path / "scratch"
        self.state = tmp_path / "state"
        self.covered: dict[str, datetime] = {}
        self.original.write_text(f"ts,{'subj_v2' if filter_drift else 'subj'},res,act\n", encoding="utf-8")
        for r in recs:
            self.add(r)
        self.adapter = self._stage(Settings(scratch_dir=self.scratch))

    def _stage(self, settings: Settings, quota=None) -> FileExportAdapter:
        staged = stage_file(self.original, settings=settings, run_id="run-1", source_id=SRC, bounds=BOUNDS,
                            quota_check=quota)
        return FileExportAdapter(staged, CSV, self.MAPPING, BOUNDS, settings=Settings(state_dir=self.state),
                                 **self.covered)

    def declare_retention(self, floor: datetime) -> None:
        self.covered = {"covered_from": floor, "covered_to": T0 + timedelta(days=DAYS)}
        self.adapter = self._stage(Settings(scratch_dir=self.scratch))

    def bind(self, ctx=None):
        settings = Settings(scratch_dir=ctx.scratch_dir.parent) if ctx is not None else Settings(
            scratch_dir=self.scratch)
        self.adapter = self._stage(settings, ctx.check_scratch if ctx is not None else None)
        return self.adapter

    def deny(self) -> None:
        super().deny()
        self.original.chmod(0)  # the designated export is no longer readable by the service account
        if self.adapter is not None:
            self.adapter.staged.path.chmod(0)

    def outage(self, on: bool = True) -> None:
        super().outage(on)
        if on:  # the staged copy disappears mid-run (scratch cleaned, volume lost)
            self.adapter.staged.path.unlink(missing_ok=True)

    def add(self, rec: Rec) -> None:
        ts, subj, res = rec
        with self.original.open("a", encoding="utf-8") as f:
            f.write(f"{ts.isoformat()},{subj},{res or ''},act-1\n")


@dataclass(frozen=True)
class Kit:
    kind: str
    make: type
    snapshot: bool  # late arrivals detected by snapshot markers (04B)
    retention_floor: bool  # implements the optional retention_floor
    unauthorized_state: bool  # reports permission denial as `unauthorized` (not just `failed`)
    filter_drift_detected: bool  # a renamed subject field cannot yield examined zero
    cursor_resumable_after_outage: bool  # the failed page carries a resumable cursor
    xfail: dict[str, str] = field(default_factory=dict)


KITS = [
    Kit("file_export", FileHandle, snapshot=True, retention_floor=False, unauthorized_state=True,
        filter_drift_detected=True, cursor_resumable_after_outage=False),
    Kit("elastic", ElasticHandle, snapshot=False, retention_floor=True, unauthorized_state=True,
        filter_drift_detected=True, cursor_resumable_after_outage=True),
    Kit("splunk", SplunkHandle, snapshot=False, retention_floor=False, unauthorized_state=True,
        filter_drift_detected=True, cursor_resumable_after_outage=True),
    Kit("sql", SqlHandle, snapshot=True, retention_floor=True, unauthorized_state=True,
        filter_drift_detected=True, cursor_resumable_after_outage=True),
    Kit("rest", RestHandle, snapshot=False, retention_floor=False, unauthorized_state=True,
        filter_drift_detected=True, cursor_resumable_after_outage=True),
]


def kits(scenario: str | None = None):
    """Parameters over every kit; a kit that cannot support `scenario` is a strict xfail with its reason."""
    return [pytest.param(k, id=k.kind, marks=[pytest.mark.xfail(strict=True, reason=k.xfail[scenario])]
                         if scenario in k.xfail else []) for k in KITS]


# --- pipeline harness ------------------------------------------------------------------------------------------

REGISTRY = ModuleRegistry.resolve(MANIFESTS, Settings(enabled_modules=frozenset(k.kind for k in KITS)),
                                  is_installed=lambda m: True, probe=lambda m: Probe(True))


@dataclass
class World:
    kit: Kit
    handle: Handle
    s: Settings
    db: object
    job_id: str
    user_id: str
    worker: Worker


def world(tmp_path: Path, kit: Kit, recs: list[Rec] = BASE, filter_drift: bool = False,
          mode: str = "exhaustive") -> World:
    s = worker_settings(tmp_path / "w", scratch_quota_bytes=10_000_000, scratch_total_bytes=20_000_000,
                        pipeline_memory_bytes=50_000_000, pipeline_batch_rows=2)
    db = make_db(s)
    plan = RunPlan.model_validate({
        "run_id": "run-1", "purpose": "purpose-a", "actor": "user-a", "scope_ref": "scope-1",
        "interval": {"start": T0.isoformat(), "end": (T0 + timedelta(days=DAYS)).isoformat()},
        "source_ids": [SRC], "modules": ["core"], "analysis_mode": mode, "test": True})
    with db.transaction() as conn:
        user = create_user(conn, "user-a", "testpass0001", {"analyst"})
        save_source(conn, SourceConfig(id=SRC, kind=kit.kind, name="source-1", read_only=True))
        case = create_case(conn, "case-1", owner_id=user)
        row, _ = create_job(conn, case, plan, user, "key-1", kind=KIND)
        for target in (JobState.estimated, JobState.queued):
            set_state(conn, row["id"], target)
    w = Worker(s, db, runners={}, clock=Clock())
    assert w.startup()
    return World(kit, kit.make(tmp_path / "src", recs, filter_drift), s, db, row["id"], user, w)


def attempt(wd: World, after_first_commit=None):
    """One worker attempt of the planned runner; returns this attempt's features."""
    out = []

    def go(ctx):
        if after_first_commit is not None:
            commit = ctx.commit_window

            def hooked(*args, **kwargs):
                done = commit(*args, **kwargs)
                after_first_commit()
                return done

            ctx.commit_window = hooked
        try:
            return planned_run(ctx, wd.s, lambda c, src: SourceBinding(wd.handle.bind(c), SUBJ, FIELDS),
                               clock=lambda: 0.0, sleep=lambda sec: None)
        finally:
            out.append(read_features(ctx))

    wd.worker.runners = {KIND: Runner(run=go)}
    wd.worker.run_once()
    return out[0]


def coverage_view(wd: World) -> runs.CoverageView:
    who = Principal(wd.user_id, "user-a", frozenset({"analyst"}), frozenset())
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(registry=REGISTRY)))
    with wd.db.transaction() as conn:
        return runs.coverage(wd.job_id, request, conn, who)


def checkpoints(wd: World) -> dict[str, dict]:
    with wd.db.transaction() as conn:
        rows = conn.execute("SELECT window_start, cursor, meta_json FROM checkpoints WHERE job_id = ? "
                            "ORDER BY window_start", (wd.job_id,)).fetchall()
    return {r[0][:19]: {**json.loads(r[2]), "cursor": r[1]} for r in rows}


def subject_days(features, subject: str = "subj-a") -> dict[str, dict]:
    return {r["window_start"].isoformat()[:19]: r for r in features.subject_days.iter_rows(named=True)
            if r["subject_ref"] == subject}


def day(i: int, hour: int = 0) -> str:
    return at(i, hour).isoformat()[:19]


def assert_no_false_zero(features, view: runs.CoverageView) -> None:
    """The 04D acceptance invariant: a window that was not fully examined never reports a count (0 or other)."""
    for r in features.subject_days.iter_rows(named=True):
        if r["coverage_state"] != CoverageState.examined:
            assert r["events"] is None and r["unique_resources"] is None, r
    for w in view.windows:
        if w.state != "examined":
            assert w.events is None, w


def status(wd: World):
    (st,) = view_sources(wd)
    return st


def view_sources(wd: World):
    return coverage_view(wd).sources


def _req(interval: Interval | None = None) -> SourceRequest:
    return SourceRequest(run_id="run-1", source_id=SRC, subject_refs=SUBJ, fields=FIELDS,
                         interval=interval or Interval(start=T0, end=T0 + timedelta(days=DAYS)), page_size=2)


def _pages(adapter, request: SourceRequest, between=None):
    async def go():
        out = []
        async for p in adapter.stream_pages(request):
            out.append(p)
            if between is not None and len(out) == 1:
                between()
        return out

    return asyncio.run(go())


# --- baseline: every kit examines a healthy source with exact counts ------------------------------------------

@pytest.mark.parametrize("kit", kits())
def test_healthy_source_is_examined_with_exact_counts_and_status_connected(tmp_path, kit):
    wd = world(tmp_path, kit)
    f = attempt(wd)
    assert job(wd.db, wd.job_id)["state"] == JobState.complete
    days = subject_days(f)
    assert [(d["coverage_state"], d["events"]) for d in days.values()] == [("examined", 1)] * DAYS
    view = coverage_view(wd)
    assert [(w.state, w.events) for w in view.windows] == [("examined", 1)] * DAYS
    assert_no_false_zero(f, view)
    (st,) = view.sources
    assert (st.id, st.kind, st.state, st.last_failure_code) == (SRC, kit.kind, "connected", None)
    assert st.last_success_at is not None


# --- retention boundary ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("kit", kits("retention"))
def test_days_before_retention_floor_are_absent_never_zero(tmp_path, kit):
    """The source holds records from day 2 10:00 only: earlier days are absent (before_retention), not zero.
    sql and elastic query the floor; splunk and rest declare retention days in the approved definition; a file
    export declares its covered period (reason outside_export_period: the day straddling the start is not a
    complete count either)."""
    wd = world(tmp_path, kit, [r for r in BASE if r[0] >= at(2)])
    wd.handle.declare_retention(at(2))
    if kit.retention_floor:
        assert asyncio.run(wd.handle.adapter.retention_floor(_req())) == at(2)
    elif kit.kind in ("splunk", "rest"):
        assert wd.handle.adapter.capabilities().retention_start == at(2)
    f = attempt(wd)
    days = subject_days(f)
    if kit.kind == "file_export":
        out = ("absent", "outside_export_period", None)
        assert [(k, d["coverage_state"], d["coverage_reason"], d["events"]) for k, d in days.items()] == [
            (day(0), *out), (day(1), *out), (day(2), *out), (day(3), "examined", None, 1)]
        view = coverage_view(wd)
        assert [(w.state, w.reason, w.events, w.events_observed) for w in view.windows] == [
            ("incomplete", "outside_export_period", None, 0), ("incomplete", "outside_export_period", None, 0),
            ("incomplete", "outside_export_period", None, 1), ("examined", None, 1, None)]
        assert_no_false_zero(f, view)
        assert job(wd.db, wd.job_id)["state"] == JobState.partial
        return
    assert [(k, d["coverage_state"], d["coverage_reason"], d["events"]) for k, d in days.items()] == [
        (day(0), "absent", "before_retention", None), (day(1), "absent", "before_retention", None),
        (day(2), "absent", "before_retention", None), (day(2, 10), "examined", None, 1),
        (day(3), "examined", None, 1)]
    view = coverage_view(wd)
    before = [w for w in view.windows if w.start < at(2)]
    assert [(w.state, w.reason, w.events) for w in before] == [("incomplete", "before_retention", None)] * 3
    assert_no_false_zero(f, view)
    row = job(wd.db, wd.job_id)
    assert row["state"] == JobState.partial and "3 periods before the source's retention floor" in row["reason"]


def test_retention_floor_failure_is_unknown_and_recorded(tmp_path):
    """An unreadable floor is unknown retention (no period marked absent) and a recorded contact failure."""
    kit = next(k for k in KITS if k.kind == "sql")
    wd = world(tmp_path, kit)
    real = wd.handle.adapter.retention_floor

    async def broken(request):
        await real(request)
        raise ConnectionResetError("dropped")

    wd.handle.adapter.retention_floor = broken
    f = attempt(wd)
    assert {d["coverage_state"] for d in subject_days(f).values()} == {"examined"}
    with wd.db.transaction() as conn:
        contact = load_contacts(conn)[SRC]
    assert contact.last_failure_code == "ConnectionResetError" and contact.last_success_at is not None


# --- permission gaps ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("kit", kits())
def test_permission_denied_is_a_gap_never_zero_and_source_stays_listed(tmp_path, kit):
    wd = world(tmp_path, kit)
    wd.handle.deny()
    f = attempt(wd)
    assert job(wd.db, wd.job_id)["state"] in (JobState.paused, JobState.failed)  # nothing committed
    assert {d["coverage_state"] for d in subject_days(f).values()} <= {"unauthorized", "failed"}
    view = coverage_view(wd)
    assert [(w.state, w.events) for w in view.windows] == [("not_committed", None)] * DAYS
    assert_no_false_zero(f, view)
    (st,) = view.sources
    assert st.state == "disconnected" and st.last_failure_code and st.last_success_at is None
    assert st.affected_analyses and st.investigations[0].job_id == wd.job_id


@pytest.mark.parametrize("kit", kits("unauthorized"))
def test_permission_denied_reports_unauthorized(tmp_path, kit):
    wd = world(tmp_path, kit)
    wd.handle.deny()
    f = attempt(wd)
    assert {d["coverage_state"] for d in subject_days(f).values()} == {"unauthorized"}
    assert status(wd).last_failure_code == "unauthorized"


@pytest.mark.parametrize("kit", kits("unauthorized"))
def test_adapter_page_reports_unauthorized_on_denial(tmp_path, kit):
    h = kit.make(tmp_path, BASE, False)
    h.deny()
    try:
        pages = _pages(h.adapter, _req())
    except Exception as e:  # noqa: BLE001 - an adapter that raises reports no coverage state at all
        pytest.fail(f"adapter raised {type(e).__name__} instead of reporting coverage")
    states = {c.state for p in pages for c in p.coverage}
    assert states == {CoverageState.unauthorized} and not any(p.events for p in pages)


# --- late arrivals -----------------------------------------------------------------------------------------------

def _interrupted_after_first_window(wd: World):
    f = attempt(wd, after_first_commit=lambda: wd.handle.outage())
    assert job(wd.db, wd.job_id)["state"] == JobState.partial
    wd.handle.outage(False)
    requeue(wd.db, wd.job_id)
    wd.worker.clock.advance(1)
    return f


@pytest.mark.parametrize("kit", kits())
def test_late_arrival_in_committed_window_is_recomputed_or_labeled_unknown(tmp_path, kit):
    wd = world(tmp_path, kit)
    _interrupted_after_first_window(wd)
    assert checkpoints(wd)[day(0)]["events"] == 1
    wd.handle.add((at(0, 15), "subj-a", "res-late"))  # arrives after day 0 was committed
    f = attempt(wd)
    row, cps = job(wd.db, wd.job_id), checkpoints(wd)
    assert row["state"] == JobState.complete
    if kit.snapshot:
        assert "source changed for src-1: 1 committed windows recomputed" in row["reason"]
        assert subject_days(f)[day(0)]["snapshot"] == "changed" and cps[day(0)]["events"] == 2
        assert cps[day(0)]["recomputed_after_change"] and cps[day(0)]["cursor"].startswith("snapshot:")
    else:  # cannot tell: the stale count is kept, labeled unknown and reported
        assert cps[day(0)]["events"] == 1 and cps[day(0)]["snapshot_known"] is False
        assert "src-1: snapshot unknown for" in row["reason"]
        # not recomputed: the earlier attempt's committed features are kept (durable for the job, 21A-D1)
        kept = subject_days(f)[day(0)]
        assert (kept["events"], kept["snapshot"]) == (1, "unknown")


# --- schema drift ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("kit", kits())
def test_record_missing_mapped_field_is_rejected_by_reason_never_zero(tmp_path, kit):
    """Day 1 holds only a record whose required mapped field is missing (renamed or emptied at the source)."""
    recs = [r for r in BASE if r[0].day != 2] + [(at(1, 11), "subj-a", None)]
    recs = [r for r in recs if r[:2] != (at(1), "subj-a")]
    h = kit.make(tmp_path / "adapter", recs, False)
    pages = _pages(h.adapter, _req(Interval(start=at(1, 0), end=at(2, 0))))
    assert sum(p.counts.rejected or 0 for p in pages) == 1
    assert any(n.code == "rows_rejected" and "missing_required" in n.message for p in pages for n in p.warnings) \
        or (kit.kind == "file_export" and asyncio.run(h.adapter.account(_req())).rejected_by_reason
            == {"missing_required": 1})
    wd = world(tmp_path / "run", kit, recs)
    f = attempt(wd)
    d1 = subject_days(f)[day(1)]
    assert (d1["coverage_state"], d1["coverage_reason"], d1["events"]) == ("unknown", "source_rejected_rows", None)
    view = coverage_view(wd)
    w1 = next(w for w in view.windows if w.start == at(1, 0))
    assert (w1.state, w1.events, w1.events_observed, w1.source_rejected) == ("incomplete", None, 0, 1)
    assert_no_false_zero(f, view)
    assert job(wd.db, wd.job_id)["state"] == JobState.partial


@pytest.mark.parametrize("kit", kits("filter_drift"))
def test_renamed_subject_field_never_yields_examined_zero(tmp_path, kit):
    wd = world(tmp_path, kit, filter_drift=True)
    f = attempt(wd)
    view = coverage_view(wd)
    assert_no_false_zero(f, view)
    assert not [w for w in view.windows if w.state == "examined"], "renamed field read as zero activity"


def test_sql_mapping_validator_detects_renamed_column(tmp_path):
    h = SqlHandle(tmp_path, BASE, filter_drift=True)
    check = check_view(h.view, h.adapter.session)
    assert not check.ok and check.missing == ("subj",)
    assert asyncio.run(h.adapter.health()).status.value == "degraded"


# --- outages -----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("kit", kits())
def test_outage_mid_stream_fails_the_page_never_zero(tmp_path, kit):
    h = kit.make(tmp_path, BASE + [(at(0, 11), "subj-a", "res-x"), (at(0, 12), "subj-a", "res-y")], False)
    pages = _pages(h.adapter, _req(), between=h.outage)
    assert len(pages) == 2 and pages[0].events and not pages[1].events
    assert {c.state for c in pages[1].coverage} == {CoverageState.failed}
    assert pages[1].resumable is kit.cursor_resumable_after_outage


@pytest.mark.parametrize("kit", kits())
def test_outage_mid_run_is_a_resumable_gap_and_source_stays_visible(tmp_path, kit):
    wd = world(tmp_path, kit)
    f = _interrupted_after_first_window(wd)
    days = subject_days(f)
    assert [(k, d["coverage_state"], d["events"]) for k, d in days.items()] == [
        (day(0), "examined", 1), (day(1), "failed", None), (day(2), "failed", None), (day(3), "failed", None)]
    view = coverage_view(wd)
    assert [(w.state, w.events) for w in view.windows] == [("examined", 1)] + [("not_committed", None)] * 3
    assert_no_false_zero(f, view)
    (st,) = view.sources  # disconnected, still listed with its last successful contact and what depends on it
    assert st.state == "disconnected" and st.last_failure_code and st.last_success_at == T0
    assert st.affected_analyses and [i.job_id for i in st.investigations] == [wd.job_id]
    attempt(wd)  # the source is back: the resume retries only the gaps
    assert job(wd.db, wd.job_id)["state"] == JobState.complete
    assert [(w.state, w.events) for w in coverage_view(wd).windows] == [("examined", 1)] * DAYS
    st = status(wd)
    assert st.state == "connected" and st.last_success_at > T0 and st.investigations == ()


def test_unavailable_module_keeps_source_listed_with_last_success(tmp_path):
    kit = next(k for k in KITS if k.kind == "rest")
    wd = world(tmp_path, kit)
    attempt(wd)
    registry = ModuleRegistry.resolve(MANIFESTS, Settings(), is_installed=lambda m: m.id != "rest",
                                      probe=lambda m: Probe(True))
    from argus.api.settings_routes import source_statuses

    with wd.db.transaction() as conn:
        (st,) = source_statuses(conn, registry, wd.user_id)
    assert (st.state, st.module_status) == ("unavailable", "absent") and st.last_success_at == T0
    assert st.affected_analyses == ("Internal REST retrieval",)


def test_file_permission_gap_at_staging_is_recorded(tmp_path):
    """An export the service account cannot read binds (nothing staged) and every window is `unauthorized`."""
    kit = next(k for k in KITS if k.kind == "file_export")
    wd = world(tmp_path, kit)
    wd.handle.deny()
    if os.access(wd.handle.original, os.R_OK):
        pytest.skip("running with privileges that bypass file permissions")
    f = attempt(wd)
    assert {d["coverage_state"] for d in subject_days(f).values()} == {"unauthorized"}
    assert job(wd.db, wd.job_id)["state"] in (JobState.paused, JobState.failed)
    assert status(wd).last_failure_code == "unauthorized"
