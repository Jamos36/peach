from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from argus.app import create_app
from argus.auth import create_session, create_user
from argus.contracts import RunPlan
from argus.settings import Settings

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _plan(**overrides):
    plan = {"run_id": "run-1", "purpose": "purpose-a", "actor": "user-a", "scope_ref": "scope-1",
            "interval": {"start": T0.isoformat(), "end": (T0 + timedelta(days=1)).isoformat()},
            "source_ids": ["src-1"], "modules": ["core"], "analysis_mode": "survey", "test": True}
    return {**plan, **overrides}


@pytest.fixture
def env(tmp_path):
    app = create_app(Settings(state_dir=tmp_path / "state"))
    with app.state.db.transaction() as conn:
        create_user(conn, "admin-1", "testpass0001", {"admin"})
        a = create_user(conn, "user-a", "testpass0001", {"analyst"})
        h = {"Authorization": f"Bearer {create_session(conn, a, timedelta(hours=1))}"}
    c = TestClient(app)
    r = c.post("/api/v1/cases", json={"title": "case-1"}, headers=h)
    assert r.status_code == 201
    return c, h, r.json()["case_id"]


def _launch(c, h, case, key="key-1", **plan):
    headers = {**h, "Idempotency-Key": key} if key else h
    return c.post("/api/v1/investigations", json={"case_id": case, "plan": _plan(**plan)}, headers=headers)


def test_cases_listed_for_member(env):
    c, h, case = env
    assert [x["case_id"] for x in c.get("/api/v1/cases", headers=h).json()] == [case]


def test_launch_requires_idempotency_key(env):
    r = _launch(*env, key=None)
    assert r.status_code == 400 and r.json()["code"] == "idempotency_key_required"


def test_repeated_key_with_same_body_returns_same_job(env):
    first, again = _launch(*env), _launch(*env)
    assert first.status_code == 201 and again.status_code == 200
    assert first.json() == again.json()
    c, h, _ = env
    assert len(c.get("/api/v1/investigations", headers=h).json()) == 1


def test_repeated_key_with_different_body_conflicts(env):
    _launch(*env)
    r = _launch(*env, purpose="purpose-b")
    assert r.status_code == 409 and r.json()["code"] == "idempotency_conflict"


def test_new_job_is_draft_with_plan_hash(env):
    body = _launch(*env).json()
    assert body["state"] == "draft" and body["attempt"] == 1
    assert body["plan_hash"] == RunPlan.model_validate(_plan()).config_hash
    assert body["run_id"] != "run-1" and body["run_id"].startswith("run-")  # client run_id is ignored
    assert body["plan"]["run_id"] == body["run_id"]


def test_actor_must_be_caller(env):
    r = _launch(*env, actor="user-b")
    assert r.status_code == 422 and r.json()["code"] == "actor_mismatch"


def test_state_transitions_follow_contract(env):
    c, h, _ = env
    job = _launch(*env).json()["job_id"]
    url = f"/api/v1/investigations/{job}/transitions"
    r = c.post(url, json={"target": "estimated"}, headers=h)
    assert r.status_code == 200 and r.json()["state"] == "estimated"
    assert c.get(f"/api/v1/investigations/{job}", headers=h).json()["state"] == "estimated"
    r = c.post(url, json={"target": "complete"}, headers=h)
    assert r.status_code == 409 and r.json()["code"] == "illegal_transition"
