"""Runner wiring (06A into real jobs): both pipeline kinds run analytics when the plan lists it, the approved site
configuration file is the only configuration source, launches freeze the analytics module into the plan, and
the purge removes expired analytics rows. Structural fixtures only: opaque tokens and a few inline rows."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from argus.app import create_app
from argus.auth import create_session, create_user
from argus.db import SourceConfig, purge_expired, save_source, ts
from argus.jobs.runners import ANALYTICS_FILE, load_analytics_config
from argus.pipeline import KIND as SINGLE
from argus.pipeline.planner import KIND as PLANNED
from argus.settings import Settings
from argus.worker import Worker

T0 = datetime(2026, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)
API = "/api/v1"
DEFINITION = {
    "format": {"kind": "csv", "encoding": "utf-8", "delimiter": ",", "quotechar": '"'},
    "mapping": {"id": "map-1", "version": "1", "approved": True, "approved_by": "reviewer-1", "timestamp_field": "ts",
                "subject_field": "subj", "fields": {"resource": "res", "action": "act", "source_event_id": "eid"},
                "timestamp_formats": ["iso8601"], "timestamps_carry_offset": True, "precision": "second"},
    "bounds": {"max_file_bytes": 10_000, "max_rows": 100, "max_record_bytes": 200, "max_field_chars": 60,
               "max_fields": 10, "max_page_size": 50},
}
ANALYTICS = {"approved": True, "approved_by": "approval-1", "version": "cfg-1",
             "config": {"lookback_days": 7, "min_support": 2, "comparison": "all_days"}}


def iv(start_day: int, days: int) -> dict:
    return {"start": (T0 + start_day * DAY).isoformat(), "end": (T0 + (start_day + days) * DAY).isoformat()}


def make_env(tmp_path, modules=frozenset({"file_export", "analytics"})):
    original = tmp_path / "exports" / "export.csv"
    original.parent.mkdir()
    rows = [(d, n) for d in range(5) for n in range(1 + d % 2)]
    original.write_text("ts,subj,res,act,eid\n" + "".join(
        f"{(T0 + d * DAY + timedelta(hours=n)).isoformat()},subj-a,res-1,act-1,ev-{d}-{n}\n" for d, n in rows))
    (tmp_path / "config" / "sources").mkdir(parents=True)
    (tmp_path / "config" / "sources" / "def-1.json").write_text(json.dumps(DEFINITION))
    s = Settings(state_dir=tmp_path / "state", scratch_dir=tmp_path / "scratch", config_dir=tmp_path / "config",
                 import_dir=tmp_path / "exports", worker_in_process=False, enabled_modules=modules,
                 scratch_quota_bytes=1_000_000, scratch_total_bytes=10_000_000, pipeline_memory_bytes=50_000_000,
                 pipeline_batch_rows=50)
    app = create_app(s)
    h = {}
    with app.state.db.transaction() as conn:
        create_user(conn, "admin-1", "testpass0001", {"admin"})
        for name, roles in (("user-a", {"analyst"}), ("approver-1", {"approver"})):
            uid = create_user(conn, name, "testpass0001", roles)
            h[name] = {"Authorization": f"Bearer {create_session(conn, uid, timedelta(hours=1))}"}
        save_source(conn, SourceConfig(id="src-1", kind="file_export", name="source-1", read_only=True, options={
            "path": str(original), "definition": "def-1", "subject_identity": "direct"}))
    c = TestClient(app)
    case = c.post(f"{API}/cases", json={"title": "case-1"}, headers=h["user-a"]).json()["case_id"]
    body = {"subject_ids": ["subj-a"], "source_ids": ["src-1"], "interval": iv(0, 5), "purpose": "purpose-a",
            "valid_until": (datetime.now(UTC) + DAY).isoformat()}
    scope = c.post(f"{API}/cases/{case}/scopes", json=body, headers=h["user-a"]).json()["scope_id"]
    assert c.post(f"{API}/cases/{case}/scopes/{scope}/approve", headers=h["approver-1"]).status_code == 200
    e = type("Env", (), {})()
    e.c, e.app, e.s, e.h, e.case, e.scope = c, app, s, h, case, scope
    return e


@pytest.fixture
def env(tmp_path):
    return make_env(tmp_path)


def write_config(e, doc) -> None:
    (e.s.config_dir / ANALYTICS_FILE).write_text(json.dumps(doc))


def launch(e, key="key-1"):
    body = {"case_id": e.case, "scope_id": e.scope, "subject_id": "subj-a", "source_id": "src-1",
            "reason": "reason-a", "interval": iv(0, 5), "budgets": {}}
    r = e.c.post(f"{API}/investigations/launch", json=body, headers={**e.h["user-a"], "Idempotency-Key": key})
    assert r.status_code in (200, 201), r.json()
    return r.json()


def run_worker(e) -> str | None:
    w = Worker(e.s, e.app.state.db, e.app.state.runners)
    assert w.startup()
    return w.run_once()


def deviations(e, job_id):
    return e.c.get(f"{API}/investigations/{job_id}/deviations", headers=e.h["user-a"]).json()


def test_both_pipeline_kinds_are_wired_with_analysis(env):
    runners = env.app.state.runners
    assert {SINGLE, PLANNED} <= runners.keys()
    assert all(runners[k].needs_scratch for k in (SINGLE, PLANNED))


def test_launch_records_analytics_and_a_run_stores_deviations(env):
    e = env
    write_config(e, ANALYTICS)
    inv = launch(e)
    assert inv["plan"]["modules"] == ["core", "analytics"]
    assert run_worker(e) == inv["job_id"]
    body = deviations(e, inv["job_id"])
    assert body["state"] == "available" and body["run"]["status"] == "stored"
    assert body["run"]["lookback_days"] == 7 and body["total"] > 0
    assert {d["subject_ref"] for d in body["deviations"]} == {"subj-a"}


def test_config_unset_is_recorded_as_config_unset(env):
    e = env
    inv = launch(e)
    run_worker(e)
    body = deviations(e, inv["job_id"])
    assert body["state"] == "config_unset" and body["total"] == 0


@pytest.mark.parametrize("doc", [{**ANALYTICS, "approved": False}, {**ANALYTICS, "approved_by": None},
                                 {**ANALYTICS, "config": {"lookback_days": 0, "min_support": 1}}, "not json"],
                         ids=["unapproved", "no_approver", "invalid", "malformed"])
def test_unapproved_or_invalid_config_is_never_applied(env, doc):
    (env.s.config_dir / ANALYTICS_FILE).write_text(doc if isinstance(doc, str) else json.dumps(doc))
    assert load_analytics_config(env.s) is None


def test_launch_without_the_analytics_module_freezes_core_only(tmp_path):
    e = make_env(tmp_path, modules=frozenset({"file_export"}))
    write_config(e, ANALYTICS)
    inv = launch(e)
    assert inv["plan"]["modules"] == ["core"]
    run_worker(e)
    assert deviations(e, inv["job_id"])["code"] == "module_unavailable"  # 21B-M1: analytics routes gated
    with e.app.state.db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM analytics_runs WHERE job_id = ?",
                            (inv["job_id"],)).fetchone()[0] == 0  # analysis did not run


def test_repeated_launch_key_keeps_the_recorded_modules(env):
    e = env
    first = launch(e)
    e.app.state.registry.states.pop("analytics")  # module no longer available
    again = launch(e)
    assert again["job_id"] == first["job_id"] and again["plan"]["modules"] == ["core", "analytics"]


def test_purge_removes_expired_analytics_rows(env):
    e = env
    write_config(e, ANALYTICS)
    inv = launch(e)
    run_worker(e)
    db = e.app.state.db
    past = ts(datetime.now(UTC) - DAY)
    with db.transaction() as conn:
        for t in ("analytics_runs", "analytics_deviations", "analytics_changes", "analytics_context"):
            conn.execute(f"UPDATE {t} SET expires_at = ?", (past,))
        assert conn.execute("SELECT count(*) FROM analytics_deviations").fetchone()[0] > 0
        counts = purge_expired(conn)
        assert counts["analytics_deviations"] > 0
        assert conn.execute("SELECT count(*) FROM analytics_deviations WHERE job_id = ?",
                            (inv["job_id"],)).fetchone()[0] == 0
        assert "analytics_runs" not in counts  # status row kept so the job reports "expired"
        assert conn.execute("SELECT count(*) FROM analytics_runs WHERE job_id = ?",
                            (inv["job_id"],)).fetchone()[0] == 1


def test_change_inputs_come_from_the_providers_when_available():
    from argus.jobs.runners import change_inputs
    assert change_inputs()() is None
    assert change_inputs(lambda: None, lambda: None)() is None
    marker = object()
    got = change_inputs(lambda: marker)()
    assert got.directory is marker and got.grants is None


def test_site_config_carries_the_optional_change_settings(env):
    changes = {"min_segment_days": 3, "min_support": 2, "min_abs_change": 1.0, "min_effect": 1.0,
               "max_change_points": 1, "max_bridge_gap_days": 1, "context_days": 1, "min_peer_subjects": 2,
               "telemetry_share": 0.5}
    write_config(env, {**ANALYTICS, "config": {**ANALYTICS["config"], "changes": changes}})
    assert load_analytics_config(env.s).changes.min_segment_days == 3


DISCOVERY = {"approved": True, "approved_by": "approval-1", "version": "cfg-1",
             "config": {"min_robust_z": 3.0, "join_gap_days": 1, "max_candidates": 10, "review_top_k": 0,
                        "review_context_days": 0}}


def test_discovery_config_is_loaded_from_the_approved_site_file(tmp_path):
    from argus.jobs.runners import DISCOVERY_FILE, load_discovery_config
    e = make_env(tmp_path)
    assert e.app.state.discovery_config is None  # unset: discovery reports config_unset
    (e.s.config_dir / DISCOVERY_FILE).write_text(json.dumps({**DISCOVERY, "approved": False}))
    assert load_discovery_config(e.s) is None
    (e.s.config_dir / DISCOVERY_FILE).write_text(json.dumps(DISCOVERY))
    assert load_discovery_config(e.s).max_candidates == 10
    assert create_app(e.s).state.discovery_config.min_robust_z == 3.0


def test_launch_freezes_every_available_analysis_module(env):
    states = env.app.state.registry.states
    states["discovery"] = states["discovery"].model_copy(update={"status": states["analytics"].status})
    assert launch(env)["plan"]["modules"] == ["core", "analytics", "discovery"]


def test_pipeline_runners_include_the_background_review_pass(tmp_path, monkeypatch):
    from argus.db import Database
    from argus.discovery import background
    from argus.jobs.runners import build_runners
    from argus.pipeline import KIND as SINGLE
    from argus.pipeline.planner import KIND as PLANNED
    from argus.rules import shadow
    from argus.settings import Settings

    layers = []
    monkeypatch.setattr(background, "with_review", lambda r, *a, **kw: layers.append("review") or r)
    monkeypatch.setattr(shadow, "with_shadow", lambda r, *a, **kw: layers.append("shadow") or r)
    s = Settings(state_dir=tmp_path / "state", config_dir=tmp_path / "config", scratch_dir=tmp_path / "scratch",
                 enabled_modules={"analytics", "rules"})
    db = Database(s.database_path)
    db.migrate()
    runners = build_runners(s, db, binder=lambda ctx, source_id: None)
    assert SINGLE in runners and PLANNED in runners
    # analytics -> 07C background review -> 15B rule shadow (rules enabled, 21B-M3), for both pipeline kinds
    assert layers == ["review", "shadow", "review", "shadow"]
