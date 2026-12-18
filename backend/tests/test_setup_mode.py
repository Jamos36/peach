from fastapi.testclient import TestClient

from argus.app import create_app
from argus.settings import Settings

LOOPBACK = ("127.0.0.1", 50000)
ADMIN = {"username": "admin-1", "password": "testpass0001"}


def _app(tmp_path):
    return create_app(Settings(state_dir=tmp_path / "state"))


def test_unconfigured_exposes_only_health_version_and_setup(tmp_path):
    c = TestClient(_app(tmp_path), client=LOOPBACK)
    assert c.get("/api/v1/health").status_code == 200
    assert c.get("/api/v1/version").status_code == 200
    assert c.get("/api/v1/setup/status").json() == {"configured": False}
    for method, path in [("GET", "/api/v1/modules"), ("GET", "/api/v1/capabilities"),
                         ("GET", "/api/v1/openapi.json"), ("POST", "/api/v1/auth/login"),
                         ("GET", "/api/v1/investigations"), ("GET", "/api/v1/investigations/job-1"),
                         ("GET", "/api/v1/evidence/ev-1"), ("GET", "/api/v1/exports/ex-1"),
                         ("GET", "/api/v1/sources"), ("GET", "/api/v1/nope")]:
        r = c.request(method, path)
        assert r.status_code == 503, path
        assert r.json()["code"] == "setup_required", path


def test_setup_refused_from_non_loopback_client(tmp_path):
    app = _app(tmp_path)
    r = TestClient(app, client=("198.51.100.9", 50000)).post("/api/v1/setup/admin", json=ADMIN)
    assert r.status_code == 403 and r.json()["code"] == "setup_local_only"
    assert TestClient(app).get("/api/v1/setup/status").json() == {"configured": False}


def test_setup_creates_first_admin_once(tmp_path):
    app = _app(tmp_path)
    c = TestClient(app, client=LOOPBACK)
    r = c.post("/api/v1/setup/admin", json=ADMIN)
    assert r.status_code == 201 and r.json()["username"] == "admin-1"
    assert c.get("/api/v1/setup/status").json() == {"configured": True}

    again = c.post("/api/v1/setup/admin", json={"username": "admin-2", "password": "testpass0002"})
    assert again.status_code == 409 and again.json()["code"] == "already_configured"

    with app.state.db.transaction() as conn:
        rows = conn.execute("SELECT action, outcome FROM audit ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [("setup.admin", "created"), ("setup.admin", "refused")]


def test_setup_rejects_short_password(tmp_path):
    r = TestClient(_app(tmp_path), client=LOOPBACK).post("/api/v1/setup/admin",
                                                         json={"username": "admin-1", "password": "short"})
    assert r.status_code == 422


def test_configured_api_requires_authentication(tmp_path):
    c = TestClient(_app(tmp_path), client=LOOPBACK)
    c.post("/api/v1/setup/admin", json=ADMIN)
    r = c.get("/api/v1/modules")
    assert r.status_code == 401 and r.json()["code"] == "unauthenticated"

    token = c.post("/api/v1/auth/login", json=ADMIN).json()["token"]
    assert c.get("/api/v1/modules", headers={"Authorization": f"Bearer {token}"}).status_code == 200
