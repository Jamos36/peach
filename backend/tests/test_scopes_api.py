"""05A approved scopes: request by a case member, approval by a distinct approver, immutability and listing."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from argus.app import create_app
from argus.auth import create_session, create_user
from argus.cases.scopes import ScopeDenied, check_scope, get_scope
from argus.contracts import Interval, RunPlan
from argus.settings import Settings

T0 = datetime(2026, 1, 1, tzinfo=UTC)
API = "/api/v1"


@pytest.fixture
def env(tmp_path):
    app = create_app(Settings(state_dir=tmp_path / "state", worker_in_process=False))
    h = {}
    with app.state.db.transaction() as conn:
        create_user(conn, "admin-1", "testpass0001", {"admin"})
        for name, roles in (("user-a", {"analyst"}), ("user-b", {"analyst"}), ("approver-1", {"approver"}),
                            ("both-1", {"analyst"})):
            uid = create_user(conn, name, "testpass0001", roles)
            h[name] = {"Authorization": f"Bearer {create_session(conn, uid, timedelta(hours=1))}"}
        # A combined analyst+approver account predating D-013 (create_user now refuses the combination).
        conn.execute("INSERT INTO user_roles (user_id, role) SELECT id, 'approver' FROM users WHERE username = 'both-1'")
    c = TestClient(app)
    case = c.post(f"{API}/cases", json={"title": "case-1"}, headers=h["user-a"]).json()["case_id"]
    return c, h, case, app


def body(**kw):
    return {"subject_ids": ["subj-a", "subj-a", "subj-b"], "source_ids": ["src-1"],
            "interval": {"start": T0.isoformat(), "end": (T0 + timedelta(days=3)).isoformat()},
            "purpose": "purpose-a", "valid_until": (datetime.now(UTC) + timedelta(days=1)).isoformat(), **kw}


def test_request_approve_and_list(env):
    c, h, case, _ = env
    r = c.post(f"{API}/cases/{case}/scopes", json=body(), headers=h["user-a"])
    assert r.status_code == 201
    scope = r.json()
    assert scope["status"] == "pending" and scope["subject_ids"] == ["subj-a", "subj-b"] and scope["approved_by"] is None
    pending = c.get(f"{API}/scopes/pending", headers=h["approver-1"]).json()
    assert [s["scope_id"] for s in pending] == [scope["scope_id"]]
    r = c.post(f"{API}/cases/{case}/scopes/{scope['scope_id']}/approve", headers=h["approver-1"])
    assert r.status_code == 200 and r.json()["status"] == "approved" and r.json()["approved_by"]
    again = c.post(f"{API}/cases/{case}/scopes/{scope['scope_id']}/approve", headers=h["approver-1"])
    assert (again.status_code, again.json()["code"]) == (409, "already_approved")
    listed = c.get(f"{API}/cases/{case}/scopes", headers=h["user-a"]).json()
    assert [s["status"] for s in listed] == ["approved"]
    assert c.get(f"{API}/scopes/pending", headers=h["approver-1"]).json() == []


def test_analyst_cannot_approve_and_approver_cannot_approve_own_request(env):
    c, h, case, app = env
    scope_id = c.post(f"{API}/cases/{case}/scopes", json=body(), headers=h["user-a"]).json()["scope_id"]
    r = c.post(f"{API}/cases/{case}/scopes/{scope_id}/approve", headers=h["user-a"])
    assert (r.status_code, r.json()["code"]) == (403, "forbidden")
    with app.state.db.transaction() as conn:  # a principal holding both roles and case membership
        conn.execute("INSERT INTO case_members (case_id, user_id) SELECT ?, id FROM users WHERE username = 'both-1'",
                     (case,))
    own = c.post(f"{API}/cases/{case}/scopes", json=body(), headers=h["both-1"]).json()["scope_id"]
    assert own not in [s["scope_id"] for s in c.get(f"{API}/scopes/pending", headers=h["both-1"]).json()]
    r = c.post(f"{API}/cases/{case}/scopes/{own}/approve", headers=h["both-1"])
    assert (r.status_code, r.json()["code"]) == (403, "self_approval")
    with app.state.db.transaction() as conn:
        assert get_scope(conn, own).status == "pending"


def test_non_members_cannot_request_or_list_and_wrong_case_is_not_found(env):
    c, h, case, _ = env
    assert c.post(f"{API}/cases/{case}/scopes", json=body(), headers=h["user-b"]).status_code == 404
    assert c.get(f"{API}/cases/{case}/scopes", headers=h["user-b"]).status_code == 404
    scope_id = c.post(f"{API}/cases/{case}/scopes", json=body(), headers=h["user-a"]).json()["scope_id"]
    other = c.post(f"{API}/cases", json={"title": "case-2"}, headers=h["user-b"]).json()["case_id"]
    r = c.post(f"{API}/cases/{other}/scopes/{scope_id}/approve", headers=h["approver-1"])
    assert r.status_code == 404


def test_expired_request_cannot_be_approved(env):
    c, h, case, _ = env
    scope_id = c.post(f"{API}/cases/{case}/scopes", json=body(valid_until=(T0 - timedelta(days=1)).isoformat()),
                      headers=h["user-a"]).json()["scope_id"]
    r = c.post(f"{API}/cases/{case}/scopes/{scope_id}/approve", headers=h["approver-1"])
    assert (r.status_code, r.json()["code"]) == (409, "scope_expired")


@pytest.mark.parametrize("bad", [{"subject_ids": []}, {"subject_ids": ["subj a"]}, {"source_ids": []},
                                 {"interval": {"start": T0.isoformat(), "end": T0.isoformat()}},
                                 {"purpose": ""}, {"valid_until": "2026-01-01T00:00:00"}])
def test_invalid_scope_requests_are_rejected(env, bad):
    c, h, case, _ = env
    assert c.post(f"{API}/cases/{case}/scopes", json=body(**bad), headers=h["user-a"]).status_code == 422


def test_check_scope_covers_whole_request_only(env):
    c, h, case, app = env
    scope_id = c.post(f"{API}/cases/{case}/scopes", json=body(), headers=h["user-a"]).json()["scope_id"]
    c.post(f"{API}/cases/{case}/scopes/{scope_id}/approve", headers=h["approver-1"])
    inside = Interval(start=T0 + timedelta(hours=1), end=T0 + timedelta(days=2))
    with app.state.db.transaction() as conn:
        ok = check_scope(conn, scope_id, case_id=case, subject_ids=("subj-b",), source_ids=("src-1",), interval=inside)
        assert ok.scope_id == scope_id
        for subjects, sources, code in ((("subj-a", "subj-x"), ("src-1",), "subject_out_of_scope"),
                                        ((), ("src-1",), "subject_out_of_scope"),
                                        (("subj-a",), ("src-1", "src-2"), "source_out_of_scope")):
            with pytest.raises(ScopeDenied) as err:
                check_scope(conn, scope_id, case_id=case, subject_ids=subjects, source_ids=sources, interval=inside)
            assert err.value.code == code


def test_run_plan_hash_is_unchanged_without_subject_ids():
    plan = {"run_id": "run-1", "purpose": "purpose-a", "actor": "user-a", "scope_ref": "scope-1",
            "interval": {"start": T0.isoformat(), "end": (T0 + timedelta(days=1)).isoformat()},
            "source_ids": ["src-1"], "modules": ["core"], "analysis_mode": "survey", "test": True}
    legacy = RunPlan.model_validate(plan)
    from argus.contracts import config_hash
    legacy_dump = legacy.model_dump(mode="json", exclude={"budgets": {"max_model_requests"}})  # unset: not hashed
    assert legacy.config_hash == config_hash({k: v for k, v in legacy_dump.items()
                                              if k not in {"run_id", "config_hash", "subject_ids"}})
    with_subject = RunPlan.model_validate({**plan, "subject_ids": ["subj-a"]})
    assert with_subject.config_hash != legacy.config_hash
    assert RunPlan.model_validate_json(with_subject.model_dump_json()).subject_ids == ("subj-a",)
