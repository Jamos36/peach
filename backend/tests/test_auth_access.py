from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from argus.app import create_app
from argus.auth import create_session, create_user, hash_password, verify_password
from argus.cases import add_member, create_case, remove_member
from argus.settings import Settings

PW = "testpass0001"
T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _plan(actor):
    return {"run_id": "run-1", "purpose": "purpose-a", "actor": actor, "scope_ref": "scope-1",
            "interval": {"start": T0.isoformat(), "end": (T0 + timedelta(days=1)).isoformat()},
            "source_ids": ["src-1"], "modules": ["core"], "analysis_mode": "survey", "test": True}


def _bearer(conn, user_id):
    return {"Authorization": f"Bearer {create_session(conn, user_id, timedelta(hours=1))}"}


@pytest.fixture
def world(tmp_path):
    app = create_app(Settings(state_dir=tmp_path / "state", session_cookie_secure=False,
                              enabled_modules=frozenset({"reports"})))  # /exports is module-gated (21B-M2)
    with app.state.db.transaction() as conn:
        admin = create_user(conn, "admin-1", PW, {"admin"})
        a = create_user(conn, "user-a", PW, {"analyst"})
        b = create_user(conn, "user-b", PW, {"analyst"})
        approver = create_user(conn, "user-c", PW, {"approver"})
        case = create_case(conn, "case-1", owner_id=a)
        add_member(conn, case, approver)
        conn.execute("INSERT INTO retained_evidence (id, case_id, ref_json, retained_by, reason, retained_at) "
                     "VALUES ('ev-1', ?, '{}', ?, 'reason-1', '2026-01-01T00:00:00.000000+00:00')", (case, a))
        conn.execute("INSERT INTO exports (id, case_id, created_by, format, created_at) "
                     "VALUES ('ex-1', ?, ?, 'csv', '2026-01-01T00:00:00.000000+00:00')", (case, a))
        h = {"a": _bearer(conn, a), "b": _bearer(conn, b), "admin": _bearer(conn, admin),
             "approver": _bearer(conn, approver)}
    c = TestClient(app)
    r = c.post("/api/v1/investigations", json={"case_id": case, "plan": _plan("user-a")},
               headers={**h["a"], "Idempotency-Key": "key-1"})
    assert r.status_code == 201
    return {"app": app, "client": c, "h": h, "case": case, "job": r.json()["job_id"], "ids": {"a": a, "b": b}}


def _objects(w):
    return [f"/api/v1/investigations/{w['job']}", "/api/v1/evidence/ev-1", "/api/v1/exports/ex-1"]


def test_member_reaches_job_evidence_and_export_by_id(world):
    c, h = world["client"], world["h"]["a"]
    job, evidence, export = (c.get(p, headers=h) for p in _objects(world))
    assert job.status_code == 200 and job.json()["case_id"] == world["case"]
    assert evidence.status_code == 200 and evidence.json()["evidence_id"] == "ev-1"  # 17A retained evidence view
    assert evidence.json()["integrity"]["intact"] is False  # no sha256 was recorded for this row
    assert export.status_code == 410 and export.json()["code"] == "export_unavailable"  # no report version


def test_non_member_gets_404_indistinguishable_from_missing(world):
    c, h = world["client"], world["h"]["b"]
    for path in _objects(world):
        denied = c.get(path, headers=h)
        missing = c.get(path.rsplit("/", 1)[0] + "/absent-1", headers=h)
        assert denied.status_code == 404, path
        assert denied.json() == missing.json() == {"code": "not_found", "message": "not found", "detail": None}


def test_denials_are_audited_without_payload(world):
    c = world["client"]
    for path in _objects(world):
        c.get(path, headers=world["h"]["b"])
    with world["app"].state.db.transaction() as conn:
        rows = conn.execute("SELECT actor, action, object_type, object_id, outcome FROM audit "
                            "WHERE outcome = 'denied' ORDER BY id").fetchall()
    b = world["ids"]["b"]
    assert [tuple(r) for r in rows] == [(b, "read", "job", world["job"], "denied"),
                                        (b, "read", "evidence", "ev-1", "denied"),
                                        (b, "export.download", "export", "ex-1", "denied")]


def test_non_member_cannot_list_transition_or_create_in_case(world):
    c, h = world["client"], world["h"]["b"]
    assert c.get("/api/v1/investigations", headers=h).json() == []
    r = c.post(f"/api/v1/investigations/{world['job']}/transitions", json={"target": "cancelled"}, headers=h)
    assert r.status_code == 404
    r = c.post("/api/v1/investigations", json={"case_id": world["case"], "plan": _plan("user-b")},
               headers={**h, "Idempotency-Key": "key-b"})
    assert r.status_code == 404


def test_removing_membership_blocks_access_immediately(world):
    with world["app"].state.db.transaction() as conn:
        remove_member(conn, world["case"], world["ids"]["a"])
    for path in _objects(world):
        assert world["client"].get(path, headers=world["h"]["a"]).status_code == 404


def test_roles_stay_distinct(world):
    c = world["client"]
    # Administration grants no investigation access; an approver who is a case member still lacks it.
    for who in ("admin", "approver"):
        r = c.get(f"/api/v1/investigations/{world['job']}", headers=world["h"][who])
        assert r.status_code == 403 and r.json()["code"] == "forbidden"
    assert c.get("/api/v1/sources", headers=world["h"]["a"]).status_code == 403


def test_unauthenticated_and_bad_token_rejected(world):
    c = world["client"]
    assert c.get(_objects(world)[0]).status_code == 401
    assert c.get(_objects(world)[0], headers={"Authorization": "Bearer nope"}).status_code == 401


def test_expired_session_rejected(world):
    with world["app"].state.db.transaction() as conn:
        token = create_session(conn, world["ids"]["a"], timedelta(hours=1), now=T0)
    r = world["client"].get(_objects(world)[0], headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401


def test_cookie_login_and_logout(world):
    c = world["client"]
    r = c.post("/api/v1/auth/login", json={"username": "user-a", "password": PW})
    assert r.status_code == 200 and "httponly" in r.headers["set-cookie"].lower()
    assert c.get("/api/v1/auth/me").json()["username"] == "user-a"
    assert c.get(_objects(world)[0]).status_code == 200
    assert c.post("/api/v1/auth/logout").status_code == 204
    c.cookies.clear()
    assert c.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {r.json()['token']}"}).status_code == 401


def test_failed_login_is_uniform_and_audited(world):
    c = world["client"]
    wrong = c.post("/api/v1/auth/login", json={"username": "user-a", "password": "testwrong0001"})
    unknown = c.post("/api/v1/auth/login", json={"username": "user-z", "password": "testwrong0001"})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()
    with world["app"].state.db.transaction() as conn:
        n = conn.execute("SELECT count(*) FROM audit WHERE action = 'login' AND outcome = 'denied'").fetchone()[0]
    assert n == 2


def test_password_hash_is_salted_and_verifies():
    h1, h2 = hash_password(PW), hash_password(PW)
    assert h1 != h2 and PW not in h1
    assert verify_password(PW, h1) and not verify_password("testother0001", h1)


def test_admin_creates_users_with_roles(world):
    c = world["client"]
    body = {"username": "user-d", "password": PW, "roles": ["alert_reviewer"]}
    assert c.post("/api/v1/admin/users", json=body, headers=world["h"]["a"]).status_code == 403
    r = c.post("/api/v1/admin/users", json=body, headers=world["h"]["admin"])
    assert r.status_code == 201 and r.json()["roles"] == ["alert_reviewer"]
    # Sentinel L1: the admin chose this password, so it is one-time: the user must replace it before anything else
    assert r.json()["must_change_password"] is True
    login = c.post("/api/v1/auth/login", json={"username": "user-d", "password": PW})
    assert login.status_code == 200 and login.json()["user"]["must_change_password"] is True
    blocked = c.get("/api/v1/cases", headers={"Authorization": f"Bearer {login.json()['token']}"})
    assert (blocked.status_code, blocked.json()["code"]) == (403, "password_change_required")
    bad = c.post("/api/v1/admin/users", json={**body, "username": "user-e", "roles": ["root"]},
                 headers=world["h"]["admin"])
    assert bad.status_code == 422


@pytest.mark.parametrize("roles", [["approver", "analyst"], ["approver", "admin"], ["approver", "alert_reviewer"],
                                   ["admin", "analyst"]])
def test_conflicting_role_combinations_are_refused(world, roles):
    """D-013: approver stands alone (no self-approval); admin and analyst stay separate."""
    c = world["client"]
    r = c.post("/api/v1/admin/users", json={"username": "user-x", "password": PW, "roles": roles},
               headers=world["h"]["admin"])
    assert r.status_code == 422 and r.json()["code"] == "role_conflict"
    with world["app"].state.db.transaction() as conn:
        assert conn.execute("SELECT 1 FROM users WHERE username = 'user-x'").fetchone() is None
        with pytest.raises(ValueError):
            create_user(conn, "user-y", PW, set(roles))


@pytest.mark.parametrize("roles", [["analyst", "alert_reviewer"], ["admin", "alert_reviewer"]])
def test_compatible_role_combinations_are_allowed(world, roles):
    r = world["client"].post("/api/v1/admin/users", json={"username": "user-x", "password": PW, "roles": roles},
                             headers=world["h"]["admin"])
    assert r.status_code == 201 and r.json()["roles"] == sorted(roles)


def test_me_lists_the_permissions_of_the_user_roles(world):
    """21B: the interface hides controls a role cannot use; /auth/me reports the role permissions (server still
    enforces every route)."""
    c, h = world["client"], world["h"]
    analyst = c.get("/api/v1/auth/me", headers=h["a"]).json()
    approver = c.get("/api/v1/auth/me", headers=h["approver"]).json()
    assert "investigations.write" in analyst["permissions"] and "scopes.approve" not in analyst["permissions"]
    assert {"scopes.approve", "rules.rollout"} <= set(approver["permissions"])
    assert "investigations.read" not in approver["permissions"]
    assert analyst["permissions"] == sorted(analyst["permissions"])
