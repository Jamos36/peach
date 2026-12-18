"""20A follow-up: module and capability gates never answer before authentication.

With every optional module disabled, an unauthenticated caller gets 401 on every session route (never 424
capability_unavailable / module_unavailable, which would reveal module enablement). Structural fixtures only.
"""

import logging

import pytest
from fastapi.testclient import TestClient
from test_security_failclosed import LOOPBACK, OPEN_ROUTES, _api_routes, _concrete

from argus.app import create_app
from argus.auth import create_user
from argus.settings import Settings


def test_unauthenticated_callers_get_401_not_module_unavailable(tmp_path):
    settings = Settings(state_dir=tmp_path / "state", config_dir=tmp_path / "config", worker_in_process=False)
    app = create_app(settings)
    with app.state.db.transaction() as conn:
        create_user(conn, "admin-1", "testpass0001", {"admin"})  # configured: past the setup gate
    c = TestClient(app, client=LOOPBACK)
    gated = {"/api/v1/alerts", "/api/v1/rules"}
    seen = set()
    for route in _api_routes(app):
        if route.path in OPEN_ROUTES:
            continue
        seen.add(route.path)
        for method in sorted(route.methods):
            for headers in ({}, {"Authorization": "Bearer not-a-session"}):
                r = c.request(method, _concrete(route.path), headers=headers)
                assert r.status_code == 401, (method, route.path, r.json())
                assert r.json()["code"] == "unauthenticated"
    assert gated <= seen  # the module-gated routers are enumerated


def test_setup_gate_precedes_module_gates(tmp_path):
    settings = Settings(state_dir=tmp_path / "state", config_dir=tmp_path / "config", worker_in_process=False)
    c = TestClient(create_app(settings), client=LOOPBACK)
    for path in ("/api/v1/alerts", "/api/v1/rules"):
        r = c.get(path)
        assert r.status_code == 503 and r.json()["code"] == "setup_required", path


def _startup_warnings(caplog, tmp_path) -> list[str]:
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="argus.startup"):
        create_app(Settings(state_dir=tmp_path / "state", config_dir=tmp_path / "config", worker_in_process=False))
    return [r.getMessage() for r in caplog.records if r.name == "argus.startup"]


def test_trust_all_forwarded_headers_warns_at_startup(monkeypatch, caplog, tmp_path):
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", " * ")
    [message] = _startup_warnings(caplog, tmp_path)
    assert "FORWARDED_ALLOW_IPS" in message and "login throttling" in message


@pytest.mark.parametrize("value", [None, "192.0.2.5", "127.0.0.1,192.0.2.5"])
def test_specific_or_unset_forwarded_allow_ips_does_not_warn(monkeypatch, caplog, tmp_path, value):
    if value is None:
        monkeypatch.delenv("FORWARDED_ALLOW_IPS", raising=False)
    else:
        monkeypatch.setenv("FORWARDED_ALLOW_IPS", value)
    assert _startup_warnings(caplog, tmp_path) == []
