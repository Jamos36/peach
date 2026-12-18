"""20B: deploy/supply/verify_supply.py against tiny fake artifacts (opaque bytes, fake names)."""

import base64
import hashlib
import importlib.util
import json
import re
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "supply" / "verify_supply.py"
spec = importlib.util.spec_from_file_location("verify_supply", SCRIPT)
vs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vs)

ROOT = "/opt/argus-supply/"
WHEEL, TGZ, CACHED, IMAGE, SNAP = b"wheel-1", b"tgz-1", b"tgz-2", b"image-1", b"snap-1"


def sri(data: bytes) -> str:
    return "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def supply(tmp_path):
    s = tmp_path / "supply"
    (s / "wheels" / "runtime").mkdir(parents=True)
    (s / "wheels" / "runtime" / "pkg_a-1.0-py3-none-any.whl").write_bytes(WHEEL)
    (s / "npm").mkdir()
    (s / "npm" / "npm-a-1.0.0.tgz").write_bytes(TGZ)
    h = hashlib.sha512(CACHED).hexdigest()
    cached = s / "npm" / "_cacache" / "content-v2" / "sha512" / h[:2] / h[2:4] / h[4:]
    cached.parent.mkdir(parents=True)
    cached.write_bytes(CACHED)
    (s / "images").mkdir()
    (s / "images" / "img-1.tar").write_bytes(IMAGE)
    (s / "frameworks" / "fw-1").mkdir(parents=True)
    (s / "frameworks" / "fw-1" / "fw-1-v1.json").write_bytes(SNAP)
    return s


def inventory(**over) -> dict:
    inv = {
        "entries": [
            {"ecosystem": "python", "name": "pkg-a", "version": "1.0", "scope": "runtime", "hash": "sha256:" + sha(WHEEL),
             "size": len(WHEEL), "placement": ROOT + "wheels/runtime/pkg_a-1.0-py3-none-any.whl"},
            {"ecosystem": "python", "name": "pkg-dev", "version": "1.0", "scope": "dev — not in image",
             "hash": "sha256:" + "0" * 64, "size": 1, "placement": ROOT + "wheels/dev/pkg_dev-1.0-py3-none-any.whl"},
            {"ecosystem": "python", "name": "pkg-mac", "version": "1.0", "scope": "not needed on linux target",
             "hash": "", "size": None, "placement": "not supplied"},
            {"ecosystem": "npm", "name": "npm-a", "version": "1.0.0", "scope": "build", "hash": sri(TGZ),
             "size": None, "placement": ROOT + "npm/npm-a-1.0.0.tgz"},
            {"ecosystem": "npm", "name": "@s/npm-b", "version": "2.0.0", "scope": "dev — build only",
             "hash": sri(CACHED) + " sha1-AAAA", "size": None, "placement": ROOT + "npm/s-npm-b-2.0.0.tgz"},
        ],
        "artifacts": [
            {"kind": "base image", "name": "img-1", "sha256": "sha256:" + sha(IMAGE), "size": str(len(IMAGE)),
             "placement": ROOT + "images/img-1.tar (docker load -i)"},
            {"kind": "framework snapshot", "name": "fw-1", "sha256": sha(SNAP), "size": "",
             "placement": ROOT + "frameworks/fw-1/"},
            {"kind": "site file", "name": "ca-1", "sha256": "", "size": "", "placement": "/etc/argus/ca/ca.pem"},
        ],
    }
    inv.update(over)
    return inv


def statuses(results) -> dict[str, str]:
    return {r["name"]: r["status"] for r in results}


def test_complete_supply_passes(supply):
    results = vs.verify(supply, inventory())
    assert statuses(results) == {"pkg-a 1.0": "ok", "npm-a 1.0.0": "ok", "@s/npm-b 2.0.0": "ok", "img-1": "ok",
                                 "fw-1": "ok"}
    assert vs.failed(results) == []


def test_mismatch_missing_and_extra_are_reported(supply):
    (supply / "wheels" / "runtime" / "pkg_a-1.0-py3-none-any.whl").write_bytes(b"wheel-X")
    (supply / "npm" / "npm-a-1.0.0.tgz").unlink()
    (supply / "images" / "img-1.tar").write_bytes(IMAGE + b"!")
    (supply / "wheels" / "runtime" / "stale-9.9-py3-none-any.whl").write_bytes(b"old")
    results = vs.verify(supply, inventory())
    got = statuses(results)
    assert got["pkg-a 1.0"] == "MISMATCH" and got["npm-a 1.0.0"] == "MISSING" and got["img-1"] == "MISMATCH"
    assert got["stale-9.9-py3-none-any.whl"] == "extra" and got["@s/npm-b 2.0.0"] == "ok"
    assert len(vs.failed(results)) == 3


def test_size_is_checked_with_the_hash(supply):
    inv = inventory()
    inv["entries"][0]["size"] = len(WHEEL) + 1
    assert statuses(vs.verify(supply, inv))["pkg-a 1.0"] == "MISMATCH"


def test_unrecorded_artifact_fails_unless_allowed_and_prints_the_observed_hash(supply):
    inv = inventory()
    inv["artifacts"][1]["sha256"] = ""
    results = vs.verify(supply, inv)
    fw = next(r for r in results if r["name"] == "fw-1")
    assert fw["status"] == "UNRECORDED" and sha(SNAP) in fw["detail"]
    assert vs.failed(results) == [fw] and vs.failed(results, allow_unrecorded=True) == []


def test_optional_and_dev_scopes_only_on_request(supply):
    assert "pkg-dev 1.0" not in statuses(vs.verify(supply, inventory()))
    assert statuses(vs.verify(supply, inventory(), python_dev=True))["pkg-dev 1.0"] == "MISSING"
    assert statuses(vs.verify(supply, inventory(), optional=True))["ca-1"] == "SKIPPED"  # outside the supply root


def test_cli_exit_codes(supply, tmp_path, capsys):
    path = tmp_path / "inventory.json"
    path.write_text(json.dumps(inventory()))
    assert vs.main([str(supply), "--inventory", str(path)]) == 0
    (supply / "images" / "img-1.tar").unlink()
    assert vs.main([str(supply), "--inventory", str(path)]) == 1
    assert "MISSING    base image: img-1" in capsys.readouterr().out
    assert vs.main([str(supply), "--inventory", str(path), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["failed"] == 1


def test_repository_inventory_has_a_verifiable_entry_for_every_build_input():
    inv = json.loads((Path(__file__).resolve().parents[2] / "deploy/inventory/inventory.json").read_text())
    needed = [e for e in inv["entries"] if e["scope"] in ("runtime", *vs.NPM_SCOPES)]
    assert needed and all(e["hash"] and e["placement"].startswith(ROOT) for e in needed)
    assert all(e["size"] for e in needed if e["ecosystem"] == "python")
    requirements = (Path(__file__).resolve().parents[2] / "deploy/requirements-runtime.txt").read_text()
    # pip skips lines whose marker excludes linux (e.g. sys_platform == 'emscripten'); the inventory lists them
    # as not needed on the target.
    pinned = {line.split("==")[0] for line in requirements.splitlines()
              if "==" in line and not re.search(r"sys_platform == '(?!linux)", line)}
    assert pinned == {e["name"] for e in needed if e["ecosystem"] == "python"}
