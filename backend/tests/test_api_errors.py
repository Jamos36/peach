from fastapi.testclient import TestClient
from pydantic import BaseModel

from argus.app import create_app
from argus.settings import Settings


def test_openapi_served_under_v1_and_docs_ui_disabled():
    c = TestClient(create_app(Settings()))
    spec = c.get("/api/v1/openapi.json").json()
    assert "/api/v1/modules" in spec["paths"] and "ErrorEnvelope" in spec["components"]["schemas"]
    assert c.get("/docs").status_code == 404


def test_unknown_route_uses_error_envelope():
    r = TestClient(create_app(Settings())).get("/api/v1/nope")
    assert r.status_code == 404 and set(r.json()) == {"code", "message", "detail"}


def test_validation_error_never_echoes_payload():
    app = create_app(Settings())

    class Body(BaseModel):
        n: int

    @app.post("/api/v1/echo")
    def echo(body: Body):
        return body

    marker = "opaque-marker-1"
    r = TestClient(app).post("/api/v1/echo", json={"n": marker})
    assert r.status_code == 422 and r.json()["code"] == "validation_error"
    assert marker not in r.text


def test_unhandled_error_is_opaque():
    app = create_app(Settings())

    @app.get("/api/v1/boom")
    def boom():
        raise RuntimeError("opaque-marker-2")

    r = TestClient(app, raise_server_exceptions=False).get("/api/v1/boom")
    assert r.status_code == 500 and r.json()["code"] == "internal_error"
    assert "opaque-marker-2" not in r.text
