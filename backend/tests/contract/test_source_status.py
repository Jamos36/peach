"""04D acceptance over HTTP: a disconnected source stays visible to analysts with its last successful date and the
analyses and investigations that depend on it. Connection tests feed the status; the analyst view carries ids,
kinds and names only (no options, endpoints or secret references). Structural fixtures only."""

import sys
import types
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from argus.app import create_app
from argus.auth import create_session, create_user
from argus.cases import create_case
from argus.contracts import HealthStatus, JobState, RunPlan, SourceHealth
from argus.jobs import create_job, set_state
from argus.registry import MANIFESTS, ModuleRegistry
from argus.registry.manifests import _SRC, _m
from argus.settings import Settings

T0 = datetime(2026, 1, 1, tzinfo=UTC)
SRC = {"id": "src-1", "kind": "probe_src", "name": "source-1", "read_only": True, "secret_ref": "src-1-token",
       "scopes": [], "options": {"url": "https://src.internal/api"}}


@pytest.fixture
def world(tmp_path, monkeypatch):
    probe = types.ModuleType("argus_test_status_probe")
    behaviour = {"health": "ok"}

    class Adapter:
        async def health(self):
            return SourceHealth(source_id="src-1", status=HealthStatus(behaviour["health"]),
                                checked_at=datetime.now(UTC))

    probe.from_source_config = lambda cfg, settings: Adapter()
    monkeypatch.setitem(sys.modules, "argus_test_status_probe", probe)
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "src-1-token").write_text("placeholder-1", encoding="utf-8")
    settings = Settings(state_dir=tmp_path / "state", secrets_dir=secrets, egress_allowlist={"src.internal"},
                        enabled_modules={"probe_src", "dependent"})
    manifests = [m for m in MANIFESTS if m.id == "core"] + [
        _m("probe_src", "argus_test_status_probe", {"source.probe_src"}, ("probe retrieval",), contracts=_SRC),
        _m("dependent", "argus_test_status_probe", {"dependent.analysis"}, ("dependent analysis",),
           requires={"source.probe_src"})]
    app = create_app(settings, ModuleRegistry.resolve(manifests, settings, is_installed=lambda m: True))
    with app.state.db.transaction() as conn:
        admin = create_user(conn, "admin-1", "testpass0001", {"admin"})
        analyst = create_user(conn, "user-a", "testpass0001", {"analyst"})
        other = create_user(conn, "user-b", "testpass0001", {"analyst"})
        h = {u: {"Authorization": f"Bearer {create_session(conn, uid, timedelta(hours=1))}"}
             for u, uid in (("admin", admin), ("analyst", analyst), ("other", other))}
    c = TestClient(app)
    assert c.put("/api/v1/sources/src-1", json=SRC, headers=h["admin"]).status_code == 200
    with app.state.db.transaction() as conn:
        case = create_case(conn, "case-1", owner_id=analyst)
        plan = RunPlan.model_validate({
            "run_id": "run-1", "purpose": "purpose-a", "actor": "user-a", "scope_ref": "scope-1",
            "interval": {"start": T0.isoformat(), "end": (T0 + timedelta(days=2)).isoformat()},
            "source_ids": ["src-1"], "modules": ["core"], "analysis_mode": "deep", "test": True})
        row, _ = create_job(conn, case, plan, analyst, "key-1", kind="investigation.planned")
        for target in (JobState.estimated, JobState.queued):
            set_state(conn, row["id"], target)
    return {"c": c, "h": h, "behaviour": behaviour, "job_id": row["id"]}


def _status(w, who="analyst"):
    r = w["c"].get("/api/v1/sources/status", headers=w["h"][who])
    assert r.status_code == 200
    (s,) = r.json()
    return s


def test_never_contacted_source_is_listed_without_endpoint_or_secret(world):
    s = _status(world)
    assert (s["id"], s["kind"], s["name"], s["state"]) == ("src-1", "probe_src", "source-1", "not_contacted")
    assert s["last_success_at"] is None and s["last_failure_code"] is None
    assert s["affected_analyses"] == ["probe retrieval", "dependent analysis"]
    assert [i["job_id"] for i in s["investigations"]] == [world["job_id"]]
    body = world["c"].get("/api/v1/sources/status", headers=world["h"]["analyst"]).text
    assert "src.internal" not in body and "src-1-token" not in body


def test_disconnected_source_keeps_last_success_date(world):
    c, h = world["c"], world["h"]
    assert c.post("/api/v1/sources/src-1/test", headers=h["admin"]).json()["connection"]["state"] == "connected"
    ok = _status(world)
    assert ok["state"] == "connected" and ok["last_success_at"] is not None
    world["behaviour"]["health"] = "unavailable"
    view = c.post("/api/v1/sources/src-1/test", headers=h["admin"]).json()
    assert view["contact"]["last_failure_code"] == "unavailable"
    assert view["contact"]["last_success_at"] == ok["last_success_at"]
    s = _status(world)
    assert s["state"] == "disconnected" and s["last_failure_code"] == "unavailable"
    assert s["last_success_at"] == ok["last_success_at"]  # a failure never clears the last success
    assert s["affected_analyses"] and s["investigations"]
    admin = c.get("/api/v1/settings/sources", headers=h["admin"]).json()[0]["contact"]
    assert admin["last_success_via"] == admin["last_failure_via"] == "health_test"


def test_investigations_are_limited_to_the_callers_cases(world):
    assert _status(world, "other")["investigations"] == []


def test_status_needs_investigation_read_permission(world):
    assert world["c"].get("/api/v1/sources/status").status_code == 401
