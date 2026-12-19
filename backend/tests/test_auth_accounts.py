"""21B account management (admin): list users without secrets, change roles under D-013, one-time password reset
(must change at next sign-in), disable/enable (login refused, sessions revoked), revoke sessions. Every change is
audited. Also: admins read source status without case data. Structural fixtures only."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from argus.app import create_app
from argus.auth import create_session, create_user
from argus.cases import create_case
from argus.db import SourceConfig, save_source
from argus.settings import Settings

API = "/api/v1"
PW = "testpass0001"
NEW_PW = "testpass0002"


@pytest.fixture
def w(tmp_path):
    app = create_app(Settings(state_dir=tmp_path / "state", session_cookie_secure=False, worker_in_process=False))
    with app.state.db.transaction() as conn:
        ids = {"admin": create_user(conn, "admin-1", PW, {"admin"}),
               "admin2": create_user(conn, "admin-2", PW, {"admin"}),
               "a": create_user(conn, "user-a", PW, {"analyst"}),
               "approver": create_user(conn, "user-c", PW, {"approver"})}
        h = {k: {"Authorization": f"Bearer {create_session(conn, v, timedelta(hours=1))}"} for k, v in ids.items()}
    return type("W", (), {"app": app, "c": TestClient(app), "h": h, "ids": ids})


def _audit(w, action):
    with w.app.state.db.transaction() as conn:
        return [tuple(r) for r in conn.execute(
            "SELECT actor, object_id, outcome FROM audit WHERE action = ? ORDER BY id", (action,))]


def _login(w, username, password=PW):
    return w.c.post(f"{API}/auth/login", json={"username": username, "password": password})


def test_admin_lists_users_without_secrets(w):
    r = w.c.get(f"{API}/admin/users", headers=w.h["admin"])
    assert r.status_code == 200
    users = {u["username"]: u for u in r.json()}
    assert set(users) == {"admin-1", "admin-2", "user-a", "user-c"}
    assert users["user-a"]["roles"] == ["analyst"] and users["user-a"]["disabled"] is False
    assert users["user-a"]["must_change_password"] is False and users["user-a"]["active_sessions"] == 1
    assert "scrypt" not in r.text and "password_hash" not in r.text and "token" not in r.text
    assert w.c.get(f"{API}/admin/users", headers=w.h["a"]).status_code == 403


def test_role_change_applies_d013_and_takes_effect_immediately(w):
    uid = w.ids["a"]
    bad = w.c.put(f"{API}/admin/users/{uid}/roles", json={"roles": ["analyst", "approver"]}, headers=w.h["admin"])
    assert (bad.status_code, bad.json()["code"]) == (422, "role_conflict")
    bad = w.c.put(f"{API}/admin/users/{uid}/roles", json={"roles": ["analyst", "admin"]}, headers=w.h["admin"])
    assert (bad.status_code, bad.json()["code"]) == (422, "role_conflict")
    ok = w.c.put(f"{API}/admin/users/{uid}/roles", json={"roles": ["analyst", "alert_reviewer"]},
                 headers=w.h["admin"])
    assert ok.status_code == 200 and ok.json()["roles"] == ["alert_reviewer", "analyst"]
    me = w.c.get(f"{API}/auth/me", headers=w.h["a"]).json()
    assert "alerts.review" in me["permissions"]  # existing session sees the new grants
    assert w.c.put(f"{API}/admin/users/user-none/roles", json={"roles": ["analyst"]},
                   headers=w.h["admin"]).status_code == 404
    assert w.c.put(f"{API}/admin/users/{uid}/roles", json={"roles": ["analyst"]}, headers=w.h["a"]).status_code == 403
    assert _audit(w, "user.roles") == [(w.ids["admin"], uid, "denied"), (w.ids["admin"], uid, "denied"),
                                        (w.ids["admin"], uid, "changed")]


def test_last_active_admin_keeps_the_admin_role_and_cannot_be_disabled(w):
    assert w.c.post(f"{API}/admin/users/{w.ids['admin2']}/disable", headers=w.h["admin"]).status_code == 200
    r = w.c.put(f"{API}/admin/users/{w.ids['admin']}/roles", json={"roles": ["alert_reviewer"]},
                headers=w.h["admin"])
    assert (r.status_code, r.json()["code"]) == (409, "last_admin")
    r = w.c.post(f"{API}/admin/users/{w.ids['admin']}/disable", headers=w.h["admin"])
    assert r.status_code == 409 and r.json()["code"] in ("last_admin", "cannot_disable_self")


def test_disabled_account_cannot_sign_in_and_its_sessions_end_at_once(w):
    uid = w.ids["a"]
    assert w.c.get(f"{API}/auth/me", headers=w.h["a"]).status_code == 200
    r = w.c.post(f"{API}/admin/users/{uid}/disable", headers=w.h["admin"])
    assert r.status_code == 200 and r.json()["disabled"] is True and r.json()["active_sessions"] == 0
    assert w.c.get(f"{API}/auth/me", headers=w.h["a"]).status_code == 401
    refused = _login(w, "user-a")
    assert (refused.status_code, refused.json()["code"]) == (401, "invalid_credentials")
    assert w.c.post(f"{API}/admin/users/{uid}/enable", headers=w.h["admin"]).json()["disabled"] is False
    assert _login(w, "user-a").status_code == 200
    assert _audit(w, "user.disable") == [(w.ids["admin"], uid, "disabled")]
    assert _audit(w, "user.enable") == [(w.ids["admin"], uid, "enabled")]
    assert ("anonymous", None, "disabled") in _audit(w, "login")


def test_admin_cannot_disable_itself(w):
    r = w.c.post(f"{API}/admin/users/{w.ids['admin']}/disable", headers=w.h["admin"])
    assert (r.status_code, r.json()["code"]) == (409, "cannot_disable_self")


def test_revoking_sessions_is_immediate(w):
    uid = w.ids["a"]
    other = _login(w, "user-a").json()["token"]
    r = w.c.post(f"{API}/admin/users/{uid}/sessions/revoke", headers=w.h["admin"])
    assert r.status_code == 200 and r.json() == {"revoked": 2}
    assert w.c.get(f"{API}/auth/me", headers=w.h["a"]).status_code == 401
    assert w.c.get(f"{API}/auth/me", headers={"Authorization": f"Bearer {other}"}).status_code == 401
    assert _audit(w, "user.sessions_revoke") == [(w.ids["admin"], uid, "revoked")]
    assert _login(w, "user-a").status_code == 200  # the account itself stays usable


def test_password_reset_is_one_time_and_must_be_changed(w):
    uid = w.ids["a"]
    short = w.c.post(f"{API}/admin/users/{uid}/password", json={"password": "short"}, headers=w.h["admin"])
    assert short.status_code == 422
    r = w.c.post(f"{API}/admin/users/{uid}/password", json={"password": NEW_PW}, headers=w.h["admin"])
    assert r.status_code == 200 and r.json()["must_change_password"] is True
    assert w.c.get(f"{API}/auth/me", headers=w.h["a"]).status_code == 401  # reset revokes sessions
    assert _login(w, "user-a").status_code == 401  # the old password no longer works
    login = _login(w, "user-a", NEW_PW)
    assert login.status_code == 200 and login.json()["user"]["must_change_password"] is True
    h = {"Authorization": f"Bearer {login.json()['token']}"}
    blocked = w.c.get(f"{API}/cases", headers=h)
    assert (blocked.status_code, blocked.json()["code"]) == (403, "password_change_required")
    assert w.c.get(f"{API}/auth/me", headers=h).status_code == 200
    same = w.c.post(f"{API}/auth/password", json={"current_password": NEW_PW, "new_password": NEW_PW}, headers=h)
    assert (same.status_code, same.json()["code"]) == (422, "password_unchanged")
    wrong = w.c.post(f"{API}/auth/password", json={"current_password": PW, "new_password": "testpass0003"},
                     headers=h)
    assert (wrong.status_code, wrong.json()["code"]) == (403, "invalid_credentials")
    ok = w.c.post(f"{API}/auth/password", json={"current_password": NEW_PW, "new_password": "testpass0003"},
                  headers=h)
    assert ok.status_code == 200 and ok.json()["must_change_password"] is False
    assert w.c.get(f"{API}/cases", headers=h).status_code == 200
    assert _login(w, "user-a", "testpass0003").status_code == 200
    assert _audit(w, "user.password_reset") == [(w.ids["admin"], uid, "reset")]
    assert [o for _, _, o in _audit(w, "user.password_change")] == ["denied", "denied", "changed"]


def test_admin_reads_source_status_without_case_data(w):
    with w.app.state.db.transaction() as conn:
        save_source(conn, SourceConfig(id="src-1", kind="file_export", name="source-1", read_only=True,
                                       options={"definition": "def-1", "subject_identity": "direct"}))
        create_case(conn, "case-1", owner_id=w.ids["a"])
    r = w.c.get(f"{API}/sources/status", headers=w.h["admin"])
    assert r.status_code == 200, r.json()
    (s,) = r.json()
    assert (s["id"], s["investigations"]) == ("src-1", [])
    assert w.c.get(f"{API}/sources/status", headers=w.h["a"]).status_code == 200
    assert w.c.get(f"{API}/sources/status", headers=w.h["approver"]).status_code == 403


def test_user_names_lookup_is_names_only_for_roles_that_show_authors(w):
    """Browser e2e finding: rule revisions, approvals and pending scopes showed raw user ids. The lookup returns
    usernames only, for the ids asked, to roles whose pages show authors or requesters."""
    ids = [w.ids["a"], w.ids["approver"], "user-unknown"]
    for who in ("a", "approver", "admin"):
        r = w.c.get(f"{API}/users/names", params={"id": ids}, headers=w.h[who])
        assert r.status_code == 200, (who, r.json())
        assert r.json() == {"names": {w.ids["a"]: "user-a", w.ids["approver"]: "user-c"}}
    with w.app.state.db.transaction() as conn:
        rid = create_user(conn, "rev-1", PW, {"alert_reviewer"})
        hr = {"Authorization": f"Bearer {create_session(conn, rid, timedelta(hours=1))}"}
    r = w.c.get(f"{API}/users/names", params={"id": ids}, headers=hr)
    assert (r.status_code, r.json()["code"]) == (403, "forbidden")
    too_many = w.c.get(f"{API}/users/names", params={"id": [f"user-{i}" for i in range(101)]}, headers=w.h["a"])
    assert too_many.status_code == 422
