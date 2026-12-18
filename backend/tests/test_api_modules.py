from datetime import timedelta

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient

from argus.api import require_capabilities
from argus.app import create_app
from argus.auth import create_session, create_user
from argus.contracts import ModuleManifest
from argus.registry import ModuleRegistry
from argus.settings import Settings


def _m(id, kind="optional", provides=(), requires=()):
    return ModuleManifest(id=id, version="0.1.0", kind=kind, package=f"pkg.{id}", provides=frozenset(provides),
                          requires=frozenset(requires), contracts={}, ui_routes=(f"/{id}",),
                          analyses=(f"analysis-{id}",))


@pytest.fixture
def make_client(tmp_path):
    return lambda installed, enabled=frozenset(): _client(tmp_path, installed, enabled)


def _client(tmp_path, installed, enabled):
    settings = Settings(enabled_modules=frozenset(enabled), state_dir=tmp_path / "state")
    manifests = [_m("core", "mandatory", {"cap.core"}), _m("mod-a", provides={"cap.a"}),
                 _m("mod-b", provides={"cap.b"}, requires={"cap.a"})]
    reg = ModuleRegistry.resolve(manifests, settings, is_installed=lambda m: m.id in installed)
    app = create_app(settings, registry=reg)

    @app.post("/api/v1/guarded", dependencies=[Depends(require_capabilities("cap.b", analysis="analysis-x"))])
    def guarded():
        return {"ok": True}

    with app.state.db.transaction() as conn:
        token = create_session(conn, create_user(conn, "admin-1", "testpass0001", {"admin"}), timedelta(hours=1))
    return TestClient(app, headers={"Authorization": f"Bearer {token}"})


def test_health_and_version(make_client):
    c = make_client({"core"})
    assert c.get("/api/v1/health").json() == {"status": "ok"}
    v = c.get("/api/v1/version").json()
    assert v["api_version"] == "v1" and v["contracts"]["run_plan"] == 1


def test_modules_lists_absent_optional_module_hidden_with_analyses(make_client):
    body = make_client({"core"}, enabled={"mod-a"}).get("/api/v1/modules").json()
    by_id = {m["id"]: m for m in body["modules"]}
    a = by_id["mod-a"]
    assert a["status"] == "absent" and a["ui_visible"] is False
    assert a["ui_routes"] == ["/mod-a"] and a["analyses"] == ["analysis-mod-a"]
    assert by_id["core"]["ui_visible"] is True
    assert "/mod-a" in body["hidden_ui_routes"]
    assert "analysis-mod-a" in body["unavailable_analyses"]


def test_capabilities_endpoint(make_client):
    body = make_client({"core", "mod-a"}, enabled={"mod-a"}).get("/api/v1/capabilities").json()
    assert body["available"] == ["cap.a", "cap.core"]
    assert body["unavailable"] == {"cap.b": ["mod-b"]}


def test_missing_capability_rejects_request_explicitly(make_client):
    r = make_client({"core", "mod-a"}).post("/api/v1/guarded")
    assert r.status_code == 424
    body = r.json()
    assert body["code"] == "capability_unavailable"
    assert body["detail"]["missing_capabilities"] == ["cap.b"]
    assert body["detail"]["analysis"] == "analysis-x"
    assert body["detail"]["providers"] == {"cap.b": [{"module": "mod-b", "status": "absent"}]}


def test_available_capability_allows_request(make_client):
    r = make_client({"core", "mod-a", "mod-b"}, enabled={"mod-a", "mod-b"}).post("/api/v1/guarded")
    assert r.status_code == 200 and r.json() == {"ok": True}
