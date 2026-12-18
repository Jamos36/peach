from datetime import timedelta

from fastapi.testclient import TestClient

from argus.app import create_app
from argus.auth import create_session, create_user
from argus.settings import Settings

SRC = {"id": "src-1", "kind": "file_export", "name": "source-1", "read_only": True, "secret_ref": None,
       "scopes": [], "options": {"path": "exports/src-1"}}


def _app(tmp_path, **kw):
    app = create_app(Settings(state_dir=tmp_path / "state", **kw))
    with app.state.db.transaction() as conn:
        admin = create_user(conn, "admin-1", "testpass0001", {"admin"})
        h = {"Authorization": f"Bearer {create_session(conn, admin, timedelta(hours=1))}"}
    return app, h


def test_sources_api_accepts_read_only_and_rejects_writable(tmp_path):
    app, h = _app(tmp_path)
    c = TestClient(app)
    assert c.put("/api/v1/sources/src-1", json=SRC, headers=h).status_code == 200
    assert c.get("/api/v1/sources", headers=h).json() == [SRC]
    r = c.put("/api/v1/sources/src-1", json={**SRC, "read_only": False}, headers=h)
    assert r.status_code == 422
    r = c.put("/api/v1/sources/src-2", json=SRC, headers=h)
    assert r.status_code == 422 and r.json()["code"] == "id_mismatch"


def _dist(tmp_path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>index-marker</html>")
    (dist / "assets" / "app.js").write_text("js-marker")
    (tmp_path / "outside.txt").write_text("outside-marker")
    return dist


def test_spa_served_with_fallback_and_api_precedence(tmp_path):
    app, h = _app(tmp_path, frontend_dist=_dist(tmp_path))
    c = TestClient(app)
    assert "index-marker" in c.get("/").text
    assert "index-marker" in c.get("/investigations/job-1").text
    assert c.get("/assets/app.js").text == "js-marker"
    assert c.get("/api/v1/health").json() == {"status": "ok"}
    r = c.get("/api/v1/nope", headers=h)
    assert r.status_code == 404 and r.json()["code"] == "http_404"
    assert "outside-marker" not in c.get("/%2e%2e/outside.txt").text
    assert "outside-marker" not in c.get("/assets/%2e%2e/%2e%2e/outside.txt").text


def test_spa_shell_reachable_while_unconfigured(tmp_path):
    app = create_app(Settings(state_dir=tmp_path / "state", frontend_dist=_dist(tmp_path)))
    c = TestClient(app)
    assert "index-marker" in c.get("/setup").text
    assert c.get("/api/v1/modules").json()["code"] == "setup_required"


def test_no_spa_without_frontend_dist(tmp_path):
    app, _ = _app(tmp_path)
    assert TestClient(app).get("/").status_code == 404
