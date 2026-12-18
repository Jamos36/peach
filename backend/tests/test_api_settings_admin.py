from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from argus.app import create_app
from argus.auth import create_session, create_user
from argus.settings import Settings

SECRET_VALUE = "placeholder-secret-value-2"
USERINFO = "u:urlpass-1"  # assembled at runtime so the repository scan sees no credential URL
MODEL = {"id": "model-1", "kind": "openai_compatible", "base_url": "https://model.internal/v1",
         "secret_ref": "model-1-key", "assignments": {"triage": "model-name-1"}, "allowed_data_classes": ["class-a"]}


@pytest.fixture
def w(tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "model-1-key").write_text(SECRET_VALUE, encoding="utf-8")
    (secrets / ".hidden").write_text(SECRET_VALUE, encoding="utf-8")
    settings = Settings(state_dir=tmp_path / "state", secrets_dir=secrets, egress_allowlist={"model.internal"},
                        egress_http_allowlist={"model.internal"}, config_dir=tmp_path / "absent")
    app = create_app(settings)
    with app.state.db.transaction() as conn:
        admin = create_user(conn, "admin-1", "testpass0001", {"admin"})
        analyst = create_user(conn, "user-a", "testpass0001", {"analyst"})
        h = {"Authorization": f"Bearer {create_session(conn, admin, timedelta(hours=1))}"}
        a = {"Authorization": f"Bearer {create_session(conn, analyst, timedelta(hours=1))}"}
    c = TestClient(app)
    yield {"c": c, "h": h, "a": a, "tmp": tmp_path}


def test_model_provider_saved_with_reference_and_checks(w):
    c, h = w["c"], w["h"]
    r = c.put("/api/v1/settings/models/model-1", json=MODEL, headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["config"] | MODEL == body["config"] and body["secret"] == "present"  # 07A adds optional fields
    assert [chk["code"] for chk in body["checks"]] == ["missing_trust_configuration"]
    r = c.put("/api/v1/settings/models/model-1", json={**MODEL, "base_url": "https://other.internal/v1",
                                                         "secret_ref": "absent-1"}, headers=h)
    assert {chk["code"] for chk in r.json()["checks"]} == {"secret_missing", "not_allowlisted",
                                                           "missing_trust_configuration"}
    c.put("/api/v1/settings/models/model-1", json={**MODEL, "base_url": "http://model.internal/v1"}, headers=h)
    listed = c.get("/api/v1/settings/models", headers=h).json()
    assert len(listed) == 1 and listed[0]["checks"] == []  # http on the http allowlist needs no CA bundle
    assert SECRET_VALUE not in r.text + str(listed)


@pytest.mark.parametrize("url", ["https://" + USERINFO + "@model.internal/v1", "https://model.internal/v1?key=urlpass-1",
                                 "ftp://model.internal/", "not a url urlpass-1"])
def test_model_endpoint_rejects_credentials_without_echo(w, url):
    r = w["c"].put("/api/v1/settings/models/model-1", json={**MODEL, "base_url": url}, headers=w["h"])
    assert r.status_code == 422 and r.json()["code"] == "validation_error"
    assert "urlpass-1" not in r.text
    assert w["c"].get("/api/v1/settings/models", headers=w["h"]).json() == []


def test_model_id_mismatch_and_admin_only(w):
    c = w["c"]
    assert c.put("/api/v1/settings/models/model-2", json=MODEL, headers=w["h"]).json()["code"] == "id_mismatch"
    for method, path in [("GET", "/api/v1/settings/models"), ("PUT", "/api/v1/settings/models/model-1"),
                         ("GET", "/api/v1/settings/secrets"), ("GET", "/api/v1/settings/retention"),
                         ("PUT", "/api/v1/settings/retention/findings"), ("GET", "/api/v1/settings/diagnostics")]:
        kw = {"json": MODEL if "models" in path else {"days": 1}} if method == "PUT" else {}
        assert c.request(method, path, headers=w["a"], **kw).status_code == 403, path


def test_secret_references_list_names_never_content(w):
    c, h = w["c"], w["h"]
    c.put("/api/v1/settings/models/model-1", json={**MODEL, "secret_ref": "absent-1"}, headers=h)
    r = c.get("/api/v1/settings/secrets", headers=h)
    assert SECRET_VALUE not in r.text
    assert r.json() == {"directory": "present", "references": [
        {"name": "absent-1", "present": False, "used_by": ["model:model-1"]},
        {"name": "model-1-key", "present": True, "used_by": []}]}


def test_retention_unset_by_default_then_set_and_unset(w):
    c, h = w["c"], w["h"]
    policies = c.get("/api/v1/settings/retention", headers=h).json()
    assert policies and all(p["days"] is None for p in policies)
    assert "sessions" not in {p["object_type"] for p in policies}
    assert c.put("/api/v1/settings/retention/findings", json={"days": 30}, headers=h).json()["days"] == 30
    assert {p["object_type"]: p["days"] for p in c.get("/api/v1/settings/retention", headers=h).json()}["findings"] == 30
    c.put("/api/v1/settings/retention/findings", json={"days": None}, headers=h)
    assert all(p["days"] is None for p in c.get("/api/v1/settings/retention", headers=h).json())
    assert c.put("/api/v1/settings/retention/findings", json={"days": 0}, headers=h).status_code == 422
    assert c.put("/api/v1/settings/retention/users", json={"days": 1}, headers=h).json()["code"] == \
        "unknown_object_type"


def test_diagnostics_and_module_settings(w):
    c, h = w["c"], w["h"]
    d = c.get("/api/v1/settings/diagnostics", headers=h).json()
    assert d["schema_version"] == d["schema_expected"] >= 2
    mounts = {m["name"]: m for m in d["mounts"]}
    assert mounts["state_dir"]["writable"] and not mounts["config_dir"]["exists"]
    assert d["egress_allowlist_entries"] == 1 and d["ca_bundle"] == "not_configured"
    assert d["module_status"]["available"] >= 1
    assert SECRET_VALUE not in str(d)
    m = c.get("/api/v1/settings/modules", headers=w["a"]).json()
    assert m == {"enabled": [], "change_requires_restart": True}
