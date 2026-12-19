"""Request body cap (Sentinel M8): every request body is bounded before any parsing or authentication, by the
declared Content-Length and by the bytes actually streamed (chunked uploads), answering 413 payload_too_large."""

import pytest
from fastapi.testclient import TestClient

from argus.app import create_app
from argus.auth import create_user
from argus.settings import Settings

LOGIN = "/api/v1/auth/login"


@pytest.fixture
def client(tmp_path):
    app = create_app(Settings(state_dir=tmp_path / "state", session_cookie_secure=False, max_request_bytes=1024))
    with app.state.db.transaction() as conn:
        create_user(conn, "admin-1", "testpass0001", {"admin"})
    return TestClient(app)


def _too_large(r):
    assert r.status_code == 413, r.text
    assert r.json()["code"] == "payload_too_large" and r.headers["cache-control"] == "no-store"


def test_default_is_an_engineering_safety_value():
    assert Settings().max_request_bytes == 2 * 1024 * 1024


def test_declared_length_over_the_cap_is_refused_before_parsing_or_auth(client):
    _too_large(client.post(LOGIN, content=b"{" + b" " * 2000 + b"}", headers={"Content-Type": "application/json"}))
    _too_large(client.post("/api/v1/cases", content=b"x" * 2000))  # unauthenticated: still 413, not 401


def test_streamed_body_over_the_cap_is_refused(client):
    def chunks():  # no Content-Length: chunked transfer
        for _ in range(10):
            yield b"x" * 200

    _too_large(client.post(LOGIN, content=chunks(), headers={"Content-Type": "application/json"}))


def test_bodies_within_the_cap_are_untouched(client):
    r = client.post(LOGIN, json={"username": "admin-1", "password": "testpass0001"})
    assert r.status_code == 200, r.json()
    assert client.post(LOGIN, content=b"not json", headers={"Content-Type": "application/json"}).status_code == 422
