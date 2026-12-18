"""05A: approved scope -> read-only estimate -> idempotent launch -> worker run -> coverage and event explorer.
Structural fixtures only: opaque tokens, a handful of inline rows in a tmp file export."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from argus.adapters.file_export import FileExportAdapter
from argus.api.runs import render_link
from argus.app import create_app
from argus.auth import create_session, create_user
from argus.contracts import EventRef
from argus.db import SourceConfig, save_source
from argus.jobs.binding import default_factory
from argus.settings import Settings
from argus.worker import Worker

T0 = datetime(2026, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)
API = "/api/v1"

ROWS = [  # ts, subject, resource
    ("2026-01-01T10:00:00+00:00", "subj-a", "res-1"),
    ("2026-01-01T11:00:00+00:00", "subj-b", "res-1"),
    ("2026-01-02T09:00:00+00:00", "subj-a", "res-2"),
    ("2026-01-02T23:59:59+00:00", "subj-a", "res-3"),
    ("2026-01-03T00:00:00+00:00", "subj-a", "res-1"),
    ("2026-01-05T00:00:00+00:00", "subj-a", "res-1"),  # outside the run interval
]
DEFINITION = {
    "format": {"kind": "csv", "encoding": "utf-8", "delimiter": ",", "quotechar": '"'},
    "mapping": {"id": "map-1", "version": "1", "approved": True, "approved_by": "reviewer-1", "timestamp_field": "ts",
                "subject_field": "subj", "fields": {"resource": "res", "action": "act", "source_event_id": "eid"},
                "timestamp_formats": ["iso8601"], "timestamps_carry_offset": True, "precision": "second"},
    "bounds": {"max_file_bytes": 10_000, "max_rows": 100, "max_record_bytes": 200, "max_field_chars": 60,
               "max_fields": 10, "max_page_size": 50},
}
LINK = "https://viewer.internal/doc/{source_id}?loc={raw_locator}"


def iv(start_day: int, days: int) -> dict:
    return {"start": (T0 + start_day * DAY).isoformat(), "end": (T0 + (start_day + days) * DAY).isoformat()}


class Spy:
    """Adapter factory that records every call; optionally wraps the adapter."""

    def __init__(self, wrap=None):
        self.calls: list[dict] = []
        self.wrap = wrap

    def __call__(self, cfg, settings, **kw):
        self.calls.append({"source": cfg.id, **kw})
        adapter = default_factory(cfg, settings, **kw)
        return self.wrap(adapter) if self.wrap else adapter


@pytest.fixture
def env(tmp_path):
    original = tmp_path / "exports" / "export.csv"
    original.parent.mkdir()
    original.write_text("ts,subj,res,act,eid\n" + "".join(f"{t},{u},{r},act-1,ev-{i}\n"
                                                         for i, (t, u, r) in enumerate(ROWS)))
    (tmp_path / "config" / "sources").mkdir(parents=True)
    (tmp_path / "config" / "sources" / "def-1.json").write_text(json.dumps(DEFINITION))
    s = Settings(state_dir=tmp_path / "state", scratch_dir=tmp_path / "scratch", config_dir=tmp_path / "config",
                 import_dir=tmp_path / "exports", worker_in_process=False, enabled_modules=frozenset({"file_export"}), scratch_quota_bytes=1_000_000,
                 scratch_total_bytes=10_000_000, pipeline_memory_bytes=50_000_000, pipeline_batch_rows=50)
    app = create_app(s)
    spy = Spy()
    app.state.adapter_factory = spy
    tokens = {}
    with app.state.db.transaction() as conn:
        create_user(conn, "admin-1", "testpass0001", {"admin"})
        for name, roles in (("user-a", {"analyst"}), ("user-b", {"analyst"}), ("approver-1", {"approver"})):
            uid = create_user(conn, name, "testpass0001", roles)
            tokens[name] = {"Authorization": f"Bearer {create_session(conn, uid, timedelta(hours=1))}"}
        for sid in ("src-1", "src-2"):
            save_source(conn, SourceConfig(id=sid, kind="file_export", name=f"source-{sid}", read_only=True, options={
                "path": str(original), "definition": "def-1", "subject_identity": "direct", "link_template": LINK}))
    c = TestClient(app)
    case = c.post(f"{API}/cases", json={"title": "case-1"}, headers=tokens["user-a"]).json()["case_id"]
    e = type("Env", (), {})()
    e.c, e.app, e.s, e.spy, e.h, e.case, e.original = c, app, s, spy, tokens, case, original
    e.scope = approved_scope(e)
    return e


def approved_scope(e, subjects=("subj-a",), sources=("src-1",), interval=None) -> str:
    body = {"subject_ids": list(subjects), "source_ids": list(sources), "interval": interval or iv(0, 3),
            "purpose": "purpose-a", "valid_until": (datetime.now(UTC) + DAY).isoformat()}
    r = e.c.post(f"{API}/cases/{e.case}/scopes", json=body, headers=e.h["user-a"])
    assert r.status_code == 201 and r.json()["status"] == "pending"
    scope_id = r.json()["scope_id"]
    r = e.c.post(f"{API}/cases/{e.case}/scopes/{scope_id}/approve", headers=e.h["approver-1"])
    assert r.status_code == 200 and r.json()["status"] == "approved"
    return scope_id


def draft(e, **kw) -> dict:
    return {"case_id": e.case, "scope_id": e.scope, "subject_id": "subj-a", "source_id": "src-1",
            "reason": "reason-a", "interval": iv(0, 3), "budgets": {}, **kw}


def launch(e, key="key-1", user="user-a", **kw):
    return e.c.post(f"{API}/investigations/launch", json=draft(e, **kw), headers={**e.h[user], "Idempotency-Key": key})


def worker(e) -> Worker:
    w = Worker(e.s, e.app.state.db, e.app.state.runners)
    assert w.startup()
    return w


def job_count(e) -> int:
    with e.app.state.db.transaction() as conn:
        return conn.execute("SELECT count(*) FROM jobs").fetchone()[0]


# --- the approved single-account path ----------------------------------------------------------------------

def test_approved_account_estimate_launch_run_and_events(env):
    e = env
    r = e.c.post(f"{API}/investigations/estimate", json=draft(e), headers=e.h["user-a"])
    assert r.status_code == 200, r.json()
    est = r.json()
    assert (est["rows"], est["transfer_bytes"], est["windows"]) == (4, e.original.stat().st_size, 3)
    assert est["unknown"] == ["queries"] and est["queries"] is None and est["test"] is True
    assert e.spy.calls == [{"source": "src-1", "run_id": e.spy.calls[0]["run_id"]}]  # read in place, not staged
    assert not e.s.scratch_dir.exists() or not any(e.s.scratch_dir.iterdir())  # nothing staged for an estimate

    r = launch(e)
    assert r.status_code == 201
    inv = r.json()
    assert (inv["state"], inv["kind"], inv["plan"]["test"], inv["plan"]["subject_ids"]) == (
        "queued", "investigation.single_source", True, ["subj-a"])
    assert inv["plan"]["scope_ref"] == e.scope and inv["plan"]["source_ids"] == ["src-1"]

    w = worker(e)
    assert w.run_once() == inv["job_id"]
    assert callable(e.spy.calls[-1].pop("quota_check"))  # staging copy is checked against the scratch quota
    assert e.spy.calls[-1] == {"source": "src-1", "run_id": inv["run_id"], "stage": True}
    assert not (e.s.scratch_dir / inv["run_id"]).exists()  # staged copy expired with scratch
    assert e.original.exists()

    p = e.c.get(f"{API}/investigations/{inv['job_id']}/progress", headers=e.h["user-a"]).json()
    assert (p["state"], p["windows_committed"], p["windows_total"], p["test"]) == ("complete", 3, 3, True)
    assert p["usage"]["source_requests"] == 3 and p["usage"]["rows"] == 4

    cov = e.c.get(f"{API}/investigations/{inv['job_id']}/coverage", headers=e.h["user-a"]).json()
    assert cov["state"] == "available"
    assert [(w["start"][:10], w["state"], w["events"]) for w in cov["windows"]] == [
        ("2026-01-01", "examined", 1), ("2026-01-02", "examined", 2), ("2026-01-03", "examined", 1)]

    page = e.c.get(f"{API}/investigations/{inv['job_id']}/events", params={"limit": 2},
                   headers=e.h["user-a"]).json()
    assert page["state"] == "available" and page["withheld"] == 0 and page["truncated"] is False
    assert [ev["subject_ref"] for ev in page["events"]] == ["subj-a", "subj-a"]
    first = page["events"][0]
    assert first["link"] == {"source_id": "src-1", "source_event_id": "ev-0", "raw_locator": "row:1",
                             "url": "https://viewer.internal/doc/src-1?loc=row%3A1"}
    assert page["next_cursor"]
    rest = e.c.get(f"{API}/investigations/{inv['job_id']}/events",
                   params={"limit": 50, "cursor": page["next_cursor"]}, headers=e.h["user-a"]).json()
    assert [ev["link"]["source_event_id"] for ev in rest["events"]] == ["ev-3", "ev-4"] and rest["next_cursor"] is None

    day = e.c.get(f"{API}/investigations/{inv['job_id']}/events", params={"window": "2026-01-02"},
                  headers=e.h["user-a"]).json()
    assert [ev["resource"] for ev in day["events"]] == ["res-2", "res-3"]

    ev = e.c.get(f"{API}/investigations/{inv['job_id']}/evidence", params={"locator": "row:3"},
                 headers=e.h["user-a"]).json()
    assert ev["status"] == "found" and ev["event"]["resource"] == "res-2"
    assert ev["link"]["url"] == "https://viewer.internal/doc/src-1?loc=row%3A3"
    other = e.c.get(f"{API}/investigations/{inv['job_id']}/evidence", params={"locator": "row:2"},
                    headers=e.h["user-a"]).json()
    assert other["status"] == "unauthorized" and other["event"] is None  # subj-b's row is outside the scope


def test_events_have_no_link_url_without_a_template(env):
    e = env
    with e.app.state.db.transaction() as conn:
        cfg = SourceConfig(id="src-1", kind="file_export", name="source-1", read_only=True, options={
            "path": str(e.original), "definition": "def-1", "subject_identity": "direct"})
        save_source(conn, cfg)
    job_id = launch(e).json()["job_id"]
    page = e.c.get(f"{API}/investigations/{job_id}/events", headers=e.h["user-a"]).json()
    assert page["events"] and all(ev["link"]["url"] is None and ev["link"]["raw_locator"] for ev in page["events"])


def test_render_link_encodes_values_and_rejects_other_schemes():
    ref = EventRef(source_id="src-1", source_event_id="a/b c", raw_locator=None)
    assert render_link("https://v.internal/{source_id}/{source_event_id}", ref) == "https://v.internal/src-1/a%2Fb%20c"
    assert render_link("https://v.internal/{raw_locator}", ref) is None  # missing value: no half-filled link
    assert render_link("javascript:alert({source_id})", ref) is None
    assert render_link(None, ref) is None


# --- refusals before any query ------------------------------------------------------------------------------

def _expire(e, scope_id):
    with e.app.state.db.transaction() as conn:
        conn.execute("UPDATE scopes SET valid_until = ? WHERE id = ?", ((T0 - DAY).isoformat(), scope_id))


def _pending(e):
    body = {"subject_ids": ["subj-a"], "source_ids": ["src-1"], "interval": iv(0, 3), "purpose": "purpose-a",
            "valid_until": (datetime.now(UTC) + DAY).isoformat()}
    return e.c.post(f"{API}/cases/{e.case}/scopes", json=body, headers=e.h["user-a"]).json()["scope_id"]


REFUSALS = [
    ("subject", lambda e: {"subject_id": "subj-b"}, 403, "subject_out_of_scope"),
    ("source", lambda e: {"source_id": "src-2"}, 403, "source_out_of_scope"),
    ("interval_end", lambda e: {"interval": iv(0, 4)}, 403, "interval_out_of_scope"),
    ("interval_start", lambda e: {"interval": iv(-1, 2)}, 403, "interval_out_of_scope"),
    ("expired", lambda e: (_expire(e, e.scope), {})[1], 403, "scope_expired"),
    ("unapproved", lambda e: {"scope_id": _pending(e)}, 403, "scope_not_approved"),
    ("unknown_scope", lambda e: {"scope_id": "scope-x"}, 404, "scope_not_found"),
]


@pytest.mark.parametrize("endpoint", ["estimate", "launch"])
@pytest.mark.parametrize(("name", "change", "status", "code"), REFUSALS, ids=[r[0] for r in REFUSALS])
def test_out_of_scope_requests_fail_before_any_adapter_is_built(env, endpoint, name, change, status, code):
    e = env
    body = draft(e, **change(e))
    r = e.c.post(f"{API}/investigations/{endpoint}", json=body, headers={**e.h["user-a"], "Idempotency-Key": "k"})
    assert (r.status_code, r.json()["code"]) == (status, code)
    assert e.spy.calls == [] and job_count(e) == 0


@pytest.mark.parametrize("endpoint", ["estimate", "launch"])
def test_non_member_is_refused_before_any_adapter_is_built(env, endpoint):
    e = env
    r = e.c.post(f"{API}/investigations/{endpoint}", json=draft(e), headers={**e.h["user-b"], "Idempotency-Key": "k"})
    assert (r.status_code, r.json()["code"]) == (404, "not_found")
    assert e.spy.calls == [] and job_count(e) == 0


def test_scope_of_another_case_is_not_found(env):
    e = env
    other = e.c.post(f"{API}/cases", json={"title": "case-2"}, headers=e.h["user-a"]).json()["case_id"]
    r = e.c.post(f"{API}/investigations/estimate", json=draft(e, case_id=other), headers=e.h["user-a"])
    assert (r.status_code, r.json()["code"]) == (404, "scope_not_found") and e.spy.calls == []


def test_directory_identity_without_a_directory_is_refused_before_the_adapter(env):
    e = env
    with e.app.state.db.transaction() as conn:
        save_source(conn, SourceConfig(id="src-1", kind="file_export", name="source-1", read_only=True, options={
            "path": str(e.original), "definition": "def-1", "subject_identity": "directory",
            "identity_namespace": "ns-1"}))
    r = e.c.post(f"{API}/investigations/estimate", json=draft(e), headers=e.h["user-a"])
    assert (r.status_code, r.json()["code"]) == (424, "directory_unavailable") and e.spy.calls == []


def test_explorer_refuses_non_members_and_other_sources_and_reports_expired_scope(env):
    e = env
    job_id = launch(e).json()["job_id"]
    r = e.c.get(f"{API}/investigations/{job_id}/events", headers=e.h["user-b"])
    assert r.status_code == 404
    r = e.c.get(f"{API}/investigations/{job_id}/events", params={"source": "src-2"}, headers=e.h["user-a"])
    assert (r.status_code, r.json()["code"]) == (403, "source_out_of_scope")
    r = e.c.get(f"{API}/investigations/{job_id}/events", params={"window": "2026-01-04"}, headers=e.h["user-a"])
    assert (r.status_code, r.json()["code"]) == (403, "interval_out_of_scope")
    _expire(e, e.scope)
    page = e.c.get(f"{API}/investigations/{job_id}/events", headers=e.h["user-a"]).json()
    assert (page["state"], page["reason"], page["events"]) == ("expired", "scope_expired", [])
    ev = e.c.get(f"{API}/investigations/{job_id}/evidence", params={"locator": "row:1"}, headers=e.h["user-a"]).json()
    assert ev["status"] == "expired"
    assert e.spy.calls == []


def test_expired_scope_fails_the_run_before_any_query(env):
    e = env
    job_id = launch(e).json()["job_id"]
    _expire(e, e.scope)
    worker(e).run_once()
    p = e.c.get(f"{API}/investigations/{job_id}/progress", headers=e.h["user-a"]).json()
    assert (p["state"], p["error_code"], p["windows_committed"]) == ("failed", "scope_expired", 0)
    assert e.spy.calls == []


def test_explorer_reports_expired_run_data(env):
    e = env
    job_id = launch(e).json()["job_id"]
    worker(e).run_once()
    with e.app.state.db.transaction() as conn:
        conn.execute("DELETE FROM checkpoints WHERE job_id = ?", (job_id,))  # retention purge
    calls = len(e.spy.calls)
    page = e.c.get(f"{API}/investigations/{job_id}/events", headers=e.h["user-a"]).json()
    assert (page["state"], page["reason"]) == ("expired", "run_data_expired")
    cov = e.c.get(f"{API}/investigations/{job_id}/coverage", headers=e.h["user-a"]).json()
    assert (cov["state"], cov["windows"]) == ("expired", [])
    assert len(e.spy.calls) == calls


# --- idempotency and the test flag --------------------------------------------------------------------------

def test_repeating_a_launch_key_returns_the_same_run(env):
    e = env
    first, again = launch(e), launch(e)
    assert (first.status_code, again.status_code) == (201, 200)
    assert first.json()["job_id"] == again.json()["job_id"] and first.json()["run_id"] == again.json()["run_id"]
    assert job_count(e) == 1
    other = launch(e, key="key-2")
    assert other.status_code == 201 and other.json()["job_id"] != first.json()["job_id"]
    assert e.spy.calls == []  # launching never contacts the source


def test_same_key_with_a_different_body_conflicts(env):
    e = env
    launch(e)
    r = launch(e, reason="reason-b")
    assert (r.status_code, r.json()["code"]) == (409, "idempotency_conflict") and job_count(e) == 1


def test_launch_requires_an_idempotency_key(env):
    e = env
    r = e.c.post(f"{API}/investigations/launch", json=draft(e), headers=e.h["user-a"])
    assert (r.status_code, r.json()["code"]) == (400, "idempotency_key_required")


def test_test_flag_defaults_on_and_is_carried_to_the_run(env):
    e = env
    body = draft(e)
    del body["budgets"]
    assert "test" not in body
    r = e.c.post(f"{API}/investigations/launch", json=body, headers={**e.h["user-a"], "Idempotency-Key": "k"})
    assert r.json()["plan"]["test"] is True
    off = launch(e, key="key-2", test=False).json()
    assert off["plan"]["test"] is False
    with e.app.state.db.transaction() as conn:
        plan = json.loads(conn.execute("SELECT plan_json FROM jobs WHERE id = ?", (off["job_id"],)).fetchone()[0])
    assert plan["test"] is False


# --- resumable run ------------------------------------------------------------------------------------------

class StopAfterFirstWindow:
    """Delegates to the real adapter; asks the worker to stop when the second window is requested."""

    def __init__(self, adapter: FileExportAdapter, requested: list, stop):
        self._a, self.requested, self.stop = adapter, requested, stop

    def __getattr__(self, name):
        return getattr(self._a, name)

    def stream_pages(self, request):
        self.requested.append(request.interval.start.date().isoformat())
        if len(self.requested) == 2 and self.stop:
            self.stop()
        return self._a.stream_pages(request)


def test_pause_and_resume_skip_committed_windows(env):
    e = env
    requested: list[str] = []
    w = worker(e)
    e.spy.wrap = lambda a: StopAfterFirstWindow(a, requested, w._stop.set)
    job_id = launch(e).json()["job_id"]
    w.run_once()
    p = e.c.get(f"{API}/investigations/{job_id}/progress", headers=e.h["user-a"]).json()
    assert (p["state"], p["error_code"], p["windows_committed"], p["windows_total"]) == (
        "paused", "worker_stopped", 1, 3)
    w.release()

    r = e.c.post(f"{API}/investigations/{job_id}/transitions", json={"target": "queued"}, headers=e.h["user-a"])
    assert r.status_code == 200 and r.json()["state"] == "queued"
    requested.clear()
    e.spy.wrap = lambda a: StopAfterFirstWindow(a, requested, None)
    worker(e).run_once()
    p = e.c.get(f"{API}/investigations/{job_id}/progress", headers=e.h["user-a"]).json()
    assert (p["state"], p["windows_committed"], p["test"]) == ("complete", 3, True)
    assert requested == ["2026-01-02", "2026-01-03"]  # the committed first day was not requested again
    cov = e.c.get(f"{API}/investigations/{job_id}/coverage", headers=e.h["user-a"]).json()
    assert [w["events"] for w in cov["windows"]] == [1, 2, 1]


def test_cancel_a_queued_run(env):
    e = env
    job_id = launch(e).json()["job_id"]
    r = e.c.post(f"{API}/investigations/{job_id}/cancel", headers=e.h["user-a"])
    assert r.status_code == 200 and r.json()["state"] == "cancelled"
    assert worker(e).run_once() is None and e.spy.calls == []


def test_coverage_lists_uncommitted_days_as_gaps(env):
    e = env
    job_id = launch(e).json()["job_id"]
    cov = e.c.get(f"{API}/investigations/{job_id}/coverage", headers=e.h["user-a"]).json()
    assert [(w["state"], w["events"]) for w in cov["windows"]] == [("not_committed", None)] * 3


def test_analyst_source_list_has_no_options(env):
    e = env
    r = e.c.get(f"{API}/investigations/sources", headers=e.h["user-a"])
    assert r.status_code == 200
    assert r.json() == [{"id": "src-1", "kind": "file_export", "name": "source-src-1", "module_available": True},
                        {"id": "src-2", "kind": "file_export", "name": "source-src-2", "module_available": True}]


# --- analysis depth (21B) -----------------------------------------------------------------------------------

@pytest.mark.parametrize("mode", ["survey", "deep", "exhaustive"])
def test_a_chosen_analysis_depth_runs_under_the_planner(env, mode):
    """An explicit depth queues the aggregate-first planner (the runner that implements the policies) with that
    mode; the run completes over the same approved scope."""
    e = env
    inv = launch(e, analysis_mode=mode).json()
    assert (inv["kind"], inv["plan"]["analysis_mode"]) == ("investigation.planned", mode)
    w = worker(e)
    assert w.run_once() == inv["job_id"]
    p = e.c.get(f"{API}/investigations/{inv['job_id']}/progress", headers=e.h["user-a"]).json()
    assert p["state"] == "complete" and p["windows_committed"] == 3


def test_without_a_depth_the_single_source_runner_is_kept(env):
    inv = launch(env).json()
    assert (inv["kind"], inv["plan"]["analysis_mode"]) == ("investigation.single_source", "survey")


def test_unknown_depth_is_refused(env):
    r = launch(env, analysis_mode="everything")
    assert r.status_code == 422
