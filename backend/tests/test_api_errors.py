import logging

from fastapi.testclient import TestClient
from pydantic import BaseModel

from argus.app import create_app
from argus.auth import create_user
from argus.settings import Settings


def _app(tmp_path):
    app = create_app(Settings(state_dir=tmp_path / "state"))
    with app.state.db.transaction() as conn:
        create_user(conn, "admin-1", "testpass0001", {"admin"})
    return app


def test_openapi_served_under_v1_and_docs_ui_disabled(tmp_path):
    c = TestClient(_app(tmp_path))
    spec = c.get("/api/v1/openapi.json").json()
    assert "/api/v1/modules" in spec["paths"] and "ErrorEnvelope" in spec["components"]["schemas"]
    assert c.get("/docs").status_code == 404


def test_unknown_route_uses_error_envelope(tmp_path):
    r = TestClient(_app(tmp_path)).get("/api/v1/nope")
    assert r.status_code == 404 and set(r.json()) == {"code", "message", "detail"}


def test_validation_error_never_echoes_payload(tmp_path):
    app = _app(tmp_path)

    class Body(BaseModel):
        n: int

    @app.post("/api/v1/echo")
    def echo(body: Body):
        return body

    marker = "opaque-marker-1"
    r = TestClient(app).post("/api/v1/echo", json={"n": marker})
    assert r.status_code == 422 and r.json()["code"] == "validation_error"
    assert marker not in r.text


def test_unhandled_error_is_opaque(tmp_path):
    app = _app(tmp_path)

    @app.get("/api/v1/boom")
    def boom():
        raise RuntimeError("opaque-marker-2")

    r = TestClient(app, raise_server_exceptions=False).get("/api/v1/boom")
    assert r.status_code == 500 and r.json()["code"] == "internal_error"
    assert "opaque-marker-2" not in r.text


def test_unhandled_error_does_not_propagate_to_the_server_log(tmp_path, caplog):
    """Starlette re-raises unhandled errors after the 500 handler, so uvicorn would log message and traceback."""
    app = _app(tmp_path)

    @app.get("/api/v1/boom")
    def boom():
        raise RuntimeError("opaque-marker-3")

    caplog.set_level(logging.DEBUG)
    r = TestClient(app).get("/api/v1/boom")  # raise_server_exceptions=True: an escaping error fails here
    assert r.status_code == 500 and r.json()["code"] == "internal_error"
    assert "opaque-marker-3" not in caplog.text
    assert all(rec.exc_info is None for rec in caplog.records)
    assert any(getattr(rec, "error_type", None) == "RuntimeError" for rec in caplog.records)
