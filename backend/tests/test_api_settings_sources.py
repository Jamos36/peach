import sys
import types
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from argus.app import create_app
from argus.auth import create_session, create_user
from argus.contracts import HealthStatus, SourceHealth
from argus.registry import MANIFESTS, ModuleRegistry
from argus.registry.manifests import _SRC, _m
from argus.settings import Settings

SECRET_VALUE = "placeholder-secret-value-1"
MARKER = "payload-marker-1"
USERINFO = "reader:urlpass-1"  # assembled at runtime so the repository scan sees no credential URL
SRC = {"id": "src-1", "kind": "probe_src", "name": "source-1", "read_only": True, "secret_ref": "src-1-token",
       "scopes": [], "options": {}}


@pytest.fixture
def world(tmp_path, monkeypatch):
    probe = types.ModuleType("argus_test_probe")
    behaviour = {"health": "ok"}

    class Adapter:
        async def health(self):
            if behaviour["health"] == "raise":
                raise RuntimeError(MARKER)
            status = HealthStatus(behaviour["health"])
            return SourceHealth(source_id="src-1", status=status, checked_at=datetime.now(UTC), reason=MARKER)

    probe.from_source_config = lambda cfg, settings: Adapter()
    monkeypatch.setitem(sys.modules, "argus_test_probe", probe)
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "src-1-token").write_text(SECRET_VALUE, encoding="utf-8")
    settings = Settings(state_dir=tmp_path / "state", secrets_dir=secrets, egress_allowlist={"src.internal"},
                        enabled_modules={"probe_src"})
    manifests = [m for m in MANIFESTS if m.id == "core"] + [
        _m("probe_src", "argus_test_probe", {"source.probe_src"}, ("probe retrieval",), contracts=_SRC)]
    registry = ModuleRegistry.resolve(manifests, settings, is_installed=lambda m: True)
    app = create_app(settings, registry)
    with app.state.db.transaction() as conn:
        admin = create_user(conn, "admin-1", "testpass0001", {"admin"})
        analyst = create_user(conn, "user-a", "testpass0001", {"analyst"})
        h = {"admin": {"Authorization": f"Bearer {create_session(conn, admin, timedelta(hours=1))}"},
             "analyst": {"Authorization": f"Bearer {create_session(conn, analyst, timedelta(hours=1))}"}}
    client = TestClient(app)
    seen: list[str] = []
    original = client.request

    def recording(*args, **kwargs):
        r = original(*args, **kwargs)
        seen.append(r.text)
        return r

    client.request = recording  # every response body is checked for secret content at teardown
    yield {"c": client, "h": h["admin"], "analyst": h["analyst"], "behaviour": behaviour, "probe": probe,
           "tmp": tmp_path}
    assert seen and not any(SECRET_VALUE in t or MARKER in t for t in seen)


def _view(w, source_id="src-1"):
    views = w["c"].get("/api/v1/settings/sources", headers=w["h"]).json()
    return next(v for v in views if v["config"]["id"] == source_id)


def test_saved_then_connected_then_saved_again(world):
    c, h = world["c"], world["h"]
    assert c.put("/api/v1/sources/src-1", json=SRC, headers=h).status_code == 200
    v = _view(world)
    assert v["secret"] == "present" and v["connection"] == {"state": "saved", "code": None, "message": None,
                                                            "checked_at": None}
    r = c.post("/api/v1/sources/src-1/test", headers=h)
    assert r.status_code == 200 and r.json()["connection"]["state"] == "connected"
    assert r.json()["connection"]["checked_at"] is not None
    assert _view(world)["connection"]["state"] == "connected"
    c.put("/api/v1/sources/src-1", json={**SRC, "name": "source-1b"}, headers=h)
    assert _view(world)["connection"]["state"] == "saved"  # changed config is untested again


@pytest.mark.parametrize(("health", "code"), [("raise", "health_check_error"), ("unauthorized", "unauthorized"),
                                              ("unavailable", "unavailable")])
def test_failure_reports_code_and_safe_message_only(world, health, code):
    c, h = world["c"], world["h"]
    c.put("/api/v1/sources/src-1", json=SRC, headers=h)
    world["behaviour"]["health"] = health
    conn = c.post("/api/v1/sources/src-1/test", headers=h).json()["connection"]
    assert conn["state"] == "failed" and conn["code"] == code and conn["message"]


def test_missing_secret_fails_without_calling_adapter(world):
    c, h = world["c"], world["h"]
    world["behaviour"]["health"] = "raise"
    c.put("/api/v1/sources/src-1", json={**SRC, "secret_ref": "absent-1"}, headers=h)
    v = _view(world)
    assert v["secret"] == "missing" and {"code": "secret_missing",
                                         "message": "the referenced secret file is not mounted"} in v["checks"]
    assert c.post("/api/v1/sources/src-1/test", headers=h).json()["connection"]["code"] == "secret_missing"


def test_unavailable_module_and_missing_test_hook(world):
    c, h = world["c"], world["h"]
    c.put("/api/v1/sources/src-2", json={**SRC, "id": "src-2", "kind": "file_export"}, headers=h)
    conn = c.post("/api/v1/sources/src-2/test", headers=h).json()["connection"]
    assert conn["state"] == "unavailable" and conn["code"] == "module_unavailable"
    del world["probe"].from_source_config
    c.put("/api/v1/sources/src-1", json=SRC, headers=h)
    conn = c.post("/api/v1/sources/src-1/test", headers=h).json()["connection"]
    assert conn["state"] == "unavailable" and conn["code"] == "test_unsupported"
    assert c.post("/api/v1/sources/src-9/test", headers=h).status_code == 404


def test_endpoint_checks_and_url_credentials_rejected(world):
    c, h = world["c"], world["h"]
    opts = {"url": "https://" + USERINFO + "@src.internal/api", "other": "https://elsewhere.internal/"}
    r = c.put("/api/v1/sources/src-1", json={**SRC, "options": opts}, headers=h)
    assert r.status_code == 422 and "urlpass-1" not in r.text
    c.put("/api/v1/sources/src-1", json={**SRC, "options": {"url": "https://src.internal/api", "other": "https://elsewhere.internal/"}}, headers=h)
    v = c.get("/api/v1/settings/sources", headers=h).json()[0]
    codes = {chk["code"] for chk in v["checks"]}
    assert codes == {"not_allowlisted", "missing_trust_configuration"}


def test_trust_configured_and_allowlisted_reports_no_checks(tmp_path):
    bundle = tmp_path / "ca.pem"
    bundle.write_text("placeholder", encoding="utf-8")
    app = create_app(Settings(state_dir=tmp_path / "state", secrets_dir=tmp_path, egress_allowlist={"src.internal"},
                              ca_bundle=bundle))
    with app.state.db.transaction() as conn:
        admin = create_user(conn, "admin-1", "testpass0001", {"admin"})
        h = {"Authorization": f"Bearer {create_session(conn, admin, timedelta(hours=1))}"}
    c = TestClient(app)
    c.put("/api/v1/sources/src-1", json={**SRC, "kind": "file_export", "secret_ref": None,
                                         "options": {"url": "https://src.internal/api"}}, headers=h)
    v = c.get("/api/v1/settings/sources", headers=h).json()[0]
    assert v["checks"] == [] and v["secret"] is None


def test_source_settings_need_admin(world):
    c, a = world["c"], world["analyst"]
    assert c.get("/api/v1/settings/sources", headers=a).json()["code"] == "forbidden"
    assert c.post("/api/v1/sources/src-1/test", headers=a).status_code == 403
    assert c.get("/api/v1/settings/sources").status_code == 401
