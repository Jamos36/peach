"""02C: per-user workspace preferences, saved filtered views and bookmarks. Private to their owner; restoring a
view or opening a bookmark rechecks case membership and drops (or refuses) what is no longer reachable.
Structural fixtures only: opaque tokens and a single inline run plan."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from argus.app import create_app
from argus.auth import create_session, create_user
from argus.cases import create_case, remove_member
from argus.settings import Settings

API = "/api/v1/workspace"
PW = "testpass0001"
T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _plan():
    return {"run_id": "run-1", "purpose": "purpose-a", "actor": "user-a", "scope_ref": "scope-1",
            "subject_ids": ["subj-a"],
            "interval": {"start": T0.isoformat(), "end": (T0 + timedelta(days=2)).isoformat()},
            "source_ids": ["src-1"], "modules": ["core"], "analysis_mode": "survey", "test": True}


@pytest.fixture
def w(tmp_path):
    app = create_app(Settings(state_dir=tmp_path / "state", session_cookie_secure=False))
    with app.state.db.transaction() as conn:
        create_user(conn, "admin-1", PW, {"admin"})
        a = create_user(conn, "user-a", PW, {"analyst"})
        b = create_user(conn, "user-b", PW, {"analyst"})
        case = create_case(conn, "case-1", owner_id=a)
        h = {u: {"Authorization": f"Bearer {create_session(conn, uid, timedelta(hours=1))}"}
             for u, uid in (("a", a), ("b", b))}
    c = TestClient(app)
    r = c.post("/api/v1/investigations", json={"case_id": case, "plan": _plan()},
               headers={**h["a"], "Idempotency-Key": "key-1"})
    assert r.status_code == 201, r.json()
    job = r.json()["job_id"]
    with app.state.db.transaction() as conn:
        conn.execute("INSERT INTO findings (id, version, case_id, job_id, body_json, created_by, created_at) "
                     "VALUES ('fnd-1', 1, ?, ?, '{}', ?, '2026-01-03T00:00:00.000000+00:00')", (case, job, a))
    return {"app": app, "c": c, "h": h, "case": case, "job": job, "a": a}


def _revoke(w):
    with w["app"].state.db.transaction() as conn:
        remove_member(conn, w["case"], w["a"])


def _audit(w, action):
    with w["app"].state.db.transaction() as conn:
        return [tuple(r) for r in conn.execute("SELECT object_type, outcome FROM audit WHERE action = ? ORDER BY id",
                                               (action,)).fetchall()]


def test_preferences_default_update_and_isolation(w):
    c, h = w["c"], w["h"]
    first = c.get(API, headers=h["a"]).json()
    assert first["theme"] == "system" and first["views"] == [] and first["bookmarks"] == []
    assert first["layout"][0] == "my_investigations" and first["active_views"] == {}

    r = c.put(f"{API}/preferences", json={"layout": ["alerts_queue", "bookmarks"], "theme": "high_contrast"},
              headers=h["a"])
    assert r.status_code == 200, r.json()
    assert c.get(API, headers=h["a"]).json()["layout"] == ["alerts_queue", "bookmarks"]
    assert c.get(API, headers=h["b"]).json()["theme"] == "system"  # another user's prefs are not shared

    for bad in ({"layout": ["alerts_queue", "alerts_queue"], "theme": "dark"},
                {"layout": ["event_feed"], "theme": "dark"},
                {"layout": [], "theme": "neon"},
                {"layout": [], "theme": "dark", "events": [{"raw": "x"}]}):
        assert c.put(f"{API}/preferences", json=bad, headers=h["a"]).status_code == 422, bad
    assert c.get(API).status_code == 401


def test_views_are_private_and_hold_filters_only(w):
    c, h = w["c"], w["h"]
    body = {"name": "view-1", "list": "alerts", "filters": {"case_id": w["case"], "status": "open", "assignee": "me"}}
    r = c.post(f"{API}/views", json=body, headers=h["a"])
    assert r.status_code == 201, r.json()
    vid = r.json()["view_id"]
    assert c.get(API, headers=h["a"]).json()["views"][0]["filters"] == {
        "case_id": w["case"], "job_id": None, "status": "open", "state": None, "assignee": "me", "mode": None,
        "text": None}
    # unknown keys (anything but filter values and ids) are refused
    assert c.post(f"{API}/views", json={**body, "filters": {"payload": {"raw": "x"}}},
                  headers=h["a"]).status_code == 422
    # saving never records an id the user cannot reach
    denied = c.post(f"{API}/views", json={**body, "filters": {"case_id": w["case"]}}, headers=h["b"])
    assert denied.status_code == 404

    # another user cannot see, restore, activate or delete it
    assert c.get(API, headers=h["b"]).json()["views"] == []
    assert c.post(f"{API}/views/{vid}/restore", headers=h["b"]).status_code == 404
    assert c.delete(f"{API}/views/{vid}", headers=h["b"]).status_code == 404
    assert c.put(f"{API}/preferences", json={"layout": [], "theme": "dark", "active_views": {"alerts": vid}},
                 headers=h["b"]).status_code == 404

    assert c.put(f"{API}/preferences", json={"layout": [], "theme": "dark", "active_views": {"alerts": vid}},
                 headers=h["a"]).json()["active_views"] == {"alerts": vid}
    assert c.delete(f"{API}/views/{vid}", headers=h["a"]).status_code == 204
    assert c.get(API, headers=h["a"]).json()["active_views"] == {}  # a deleted view is no longer reapplied


def test_restore_rechecks_scope_and_removes_inaccessible_ids_with_reasons(w):
    c, h = w["c"], w["h"]
    vid = c.post(f"{API}/views", json={"name": "view-1", "list": "investigations",
                                       "filters": {"case_id": w["case"], "job_id": w["job"], "state": "paused",
                                                   "text": "subj-a"}}, headers=h["a"]).json()["view_id"]
    ok = c.post(f"{API}/views/{vid}/restore", headers=h["a"]).json()
    assert ok["removed"] == [] and ok["filters"]["case_id"] == w["case"] and ok["filters"]["job_id"] == w["job"]

    _revoke(w)  # the user leaves the case after saving the view
    r = c.post(f"{API}/views/{vid}/restore", headers=h["a"]).json()
    assert r["filters"]["case_id"] is None and r["filters"]["job_id"] is None
    assert (r["filters"]["state"], r["filters"]["text"]) == ("paused", "subj-a")  # non-id filters kept
    assert r["removed"] == [{"field": "case_id", "reason": "not_accessible"},
                            {"field": "job_id", "reason": "not_accessible"}]
    outcomes = _audit(w, "workspace.view_restore")
    assert ("case", "denied") in outcomes and ("job", "denied") in outcomes
    assert outcomes[-1] == ("workspace_view", "removed_2")


def test_restore_refused_without_the_list_permission(w):
    c, h = w["c"], w["h"]
    vid = c.post(f"{API}/views", json={"name": "view-1", "list": "findings", "filters": {}},
                 headers=h["a"]).json()["view_id"]
    with w["app"].state.db.transaction() as conn:
        conn.execute("DELETE FROM user_roles WHERE user_id = ?", (w["a"],))
    r = c.post(f"{API}/views/{vid}/restore", headers=h["a"])
    assert r.status_code == 403 and r.json()["code"] == "forbidden"


def test_bookmarks_recheck_access_on_open(w):
    c, h, job = w["c"], w["h"], w["job"]
    inv = c.post(f"{API}/bookmarks", json={"kind": "investigation", "target_id": job, "label": "run-1"}, headers=h["a"])
    assert inv.status_code == 201, inv.json()
    fnd = c.post(f"{API}/bookmarks", json={"kind": "finding", "target_id": "fnd-1", "label": "finding-1"},
                 headers=h["a"]).json()
    win = c.post(f"{API}/bookmarks", json={"kind": "window", "target_id": job, "label": "window-1", "subject_ref": "subj-a",
                                           "start": "2026-01-01T06:00:00Z", "end": "2026-01-01T07:00:00Z"},
                 headers=h["a"]).json()
    assert (win["start"], win["end"], win["subject_ref"]) == ("2026-01-01T06:00:00Z", "2026-01-01T07:00:00Z", "subj-a")
    assert [b["kind"] for b in c.get(API, headers=h["a"]).json()["bookmarks"]] == ["investigation", "finding", "window"]

    # never wider than the run, never another user's object, never content
    bad = {"kind": "window", "target_id": job, "label": "w", "start": "2025-12-31T00:00:00Z", "end": "2026-01-01T01:00:00Z"}
    assert c.post(f"{API}/bookmarks", json=bad, headers=h["a"]).json()["code"] == "outside_run_interval"
    assert c.post(f"{API}/bookmarks", json={**bad, "start": "2026-01-01T00:00:00Z", "subject_ref": "subj-z"},
                  headers=h["a"]).json()["code"] == "subject_not_in_run"
    assert c.post(f"{API}/bookmarks", json={"kind": "investigation", "target_id": job, "label": "x",
                                            "start": "2026-01-01T00:00:00Z"}, headers=h["a"]).status_code == 422
    assert c.post(f"{API}/bookmarks", json={"kind": "investigation", "target_id": job, "label": "x"},
                  headers=h["b"]).status_code == 404
    assert c.post(f"{API}/bookmarks", json={"kind": "finding", "target_id": "fnd-1", "label": "x", "event": {}},
                  headers=h["a"]).status_code == 422

    for b in (inv.json(), fnd, win):
        opened = c.post(f"{API}/bookmarks/{b['bookmark_id']}/open", headers=h["a"])
        assert opened.status_code == 200 and opened.json()["target_id"] == b["target_id"]
        assert c.post(f"{API}/bookmarks/{b['bookmark_id']}/open", headers=h["b"]).status_code == 404
    assert c.delete(f"{API}/bookmarks/{fnd['bookmark_id']}", headers=h["b"]).status_code == 404

    _revoke(w)
    for b in (inv.json(), win):
        gone = c.post(f"{API}/bookmarks/{b['bookmark_id']}/open", headers=h["a"])
        assert gone.status_code == 404 and gone.json()["code"] == "not_found"
    assert ("job", "denied") in _audit(w, "workspace.bookmark_open")
    assert c.delete(f"{API}/bookmarks/{fnd['bookmark_id']}", headers=h["a"]).status_code == 204
    assert len(c.get(API, headers=h["a"]).json()["bookmarks"]) == 2  # kept so the owner can see and remove them


def test_nothing_but_ids_filters_and_windows_is_stored(w):
    c, h = w["c"], w["h"]
    c.post(f"{API}/views", json={"name": "view-1", "list": "alerts", "filters": {"mode": "test"}}, headers=h["a"])
    c.post(f"{API}/bookmarks", json={"kind": "investigation", "target_id": w["job"], "label": "run-1"}, headers=h["a"])
    with w["app"].state.db.transaction() as conn:
        cols = {t: [r[1] for r in conn.execute(f"PRAGMA table_info({t})")]
                for t in ("workspace_prefs", "workspace_views", "workspace_bookmarks")}
    assert cols["workspace_bookmarks"] == ["id", "user_id", "kind", "target_id", "subject_ref", "start_at", "end_at",
                                           "label", "created_at"]
    assert cols["workspace_views"] == ["id", "user_id", "name", "list", "filters_json", "created_at"]


def test_api_answers_are_never_cached_by_the_browser(w):
    r = w["c"].get(f"/api/v1/investigations/{w['job']}/events", headers=w["h"]["a"])
    assert r.headers["cache-control"] == "no-store"
    assert w["c"].get(API, headers=w["h"]["a"]).headers["cache-control"] == "no-store"
    assert w["c"].get("/api/v1/health").headers["cache-control"] == "no-store"
