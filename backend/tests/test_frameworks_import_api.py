"""21B: admin import of a supplied ATT&CK/ATLAS snapshot through the API, from the read-only frameworks supply
directory (Settings.frameworks_import_dir) into the catalog store (Settings.frameworks_dir). Checksum first, atomic
activation, no network, audited. Structural STIX-shaped fixture only (test_frameworks_catalog)."""

import os
import socket
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from test_frameworks_catalog import _bundle, _write

from argus.app import create_app
from argus.auth import create_session, create_user
from argus.settings import Settings

API = "/api/v1/frameworks/import"


def _app(tmp_path, modules=frozenset({"frameworks"}), import_dir=True):
    supply = tmp_path / "supply"
    (supply / "attack").mkdir(parents=True)
    s = Settings(state_dir=tmp_path / "state", frameworks_dir=tmp_path / "state" / "frameworks",
                 frameworks_import_dir=supply if import_dir else None, worker_in_process=False,
                 enabled_modules=modules)
    app = create_app(s)
    with app.state.db.transaction() as conn:
        h = {name: {"Authorization": f"Bearer {create_session(conn, create_user(conn, name, 'testpass0001', roles), timedelta(hours=1))}"}
             for name, roles in (("admin-1", {"admin"}), ("user-a", {"analyst"}))}
    return app, TestClient(app), h, supply


@pytest.fixture
def w(tmp_path, monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("network access attempted")

    # The test client's event loop needs local socket pairs; outbound resolution and connections are refused.
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    return _app(tmp_path)


def _audit(app):
    with app.state.db.transaction() as conn:
        return [tuple(r) for r in conn.execute(
            "SELECT object_id, outcome FROM audit WHERE action = 'frameworks.import' ORDER BY id")]


def test_admin_imports_a_supplied_snapshot_and_it_becomes_active(w):
    app, c, h, supply = w
    _, sha = _write(supply / "attack", _bundle("17.1"), "enterprise-attack-17.1.json")
    body = {"framework": "attack", "path": "attack/enterprise-attack-17.1.json", "sha256": sha, "version": "17.1"}
    assert c.post(API, json=body, headers=h["user-a"]).status_code == 403
    r = c.post(API, json=body, headers=h["admin-1"])
    assert r.status_code == 201, r.json()
    assert r.json()["snapshot"] == {"framework": "attack", "version": "17.1", "sha256": sha}
    assert r.json()["counts"]["technique"] == 1
    assert c.get("/api/v1/frameworks", headers=h["user-a"]).json()["attack"]["active"]["version"] == "17.1"
    assert _audit(app) == [("attack:17.1", "imported")]


def test_checksum_mismatch_is_refused_and_nothing_changes(w):
    app, c, h, supply = w
    _write(supply / "attack", _bundle("17.1"), "snap.json")
    r = c.post(API, json={"framework": "attack", "path": "attack/snap.json", "sha256": "0" * 64, "version": "17.1"},
               headers=h["admin-1"])
    assert (r.status_code, r.json()["code"]) == (422, "import_rejected")
    assert "checksum mismatch" in r.json()["message"]
    assert not (app.state.settings.frameworks_dir / "attack" / "active.json").exists()
    assert _audit(app) == [("attack:17.1", "rejected")]


@pytest.mark.parametrize("path", ["../outside.json", "/etc/hostname", "attack/missing.json", "link.json"])
def test_paths_stay_inside_the_supply_directory(w, tmp_path, path):
    app, c, h, supply = w
    p, sha = _write(tmp_path, _bundle("17.1"), "outside.json")
    os.symlink(p, supply / "link.json")
    r = c.post(API, json={"framework": "attack", "path": path, "sha256": sha, "version": "17.1"},
               headers=h["admin-1"])
    assert r.status_code == 422 and r.json()["code"] in ("path_outside_import_dir", "file_missing", "validation_error")
    assert not (app.state.settings.frameworks_dir / "attack").exists()


def test_unset_supply_directory_and_disabled_module_are_refused(tmp_path):
    _, c, h, _ = _app(tmp_path / "a", import_dir=False)
    body = {"framework": "attack", "path": "attack/x.json", "sha256": "0" * 64, "version": "17.1"}
    r = c.post(API, json=body, headers=h["admin-1"])
    assert (r.status_code, r.json()["code"]) == (409, "frameworks_import_dir_unset")
    _, c, h, _ = _app(tmp_path / "b", modules=frozenset())
    r = c.post(API, json=body, headers=h["admin-1"])
    assert (r.status_code, r.json()["code"]) == (424, "module_unavailable")


def test_compose_stores_catalogs_under_state_and_mounts_the_supply_read_only():
    from pathlib import Path
    compose = (Path(__file__).resolve().parents[2] / "compose.yaml").read_text()
    assert "ARGUS_FRAMEWORKS_DIR: /var/argus/state/frameworks" in compose
    assert "ARGUS_FRAMEWORKS_IMPORT_DIR: /var/argus/frameworks-supply" in compose
    assert "target: /var/argus/frameworks-supply, read_only: true}" in compose
