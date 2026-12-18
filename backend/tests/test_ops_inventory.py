"""Structural tests for deploy/inventory/generate_inventory.py (00B). Fake package names only."""

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy/inventory/generate_inventory.py"
spec = importlib.util.spec_from_file_location("generate_inventory", SCRIPT)
gen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gen)

H = "sha256:" + "a" * 64

ARTIFACTS = """
[placement]
wheels = "/supply/wheels/runtime/"
wheels_optional = "/supply/wheels/optional/"
wheels_dev = "/supply/wheels/dev/"
npm = "/supply/npm/"

[target]
python_tag = "cp313"
platform = "linux_x86_64"
also_check = "linux_aarch64"

[modules]
pkg-alpha = "mod-a"

[[artifact]]
kind = "base image"
name = "img-1"
license = ""
sha256 = ""
size = ""
status = "operator to supply"

[[artifact]]
kind = "npm packages"
name = "npm placeholder"
skip_if_exists = "frontend/package-lock.json"
status = "operator to supply"
"""

LOCK = f"""
version = 1

[[package]]
name = "app"
version = "0.1.0"
source = {{ editable = "." }}
dependencies = [{{ name = "pkg-alpha", extra = ["x1"] }}]

[package.optional-dependencies]
opt1 = [{{ name = "pkg-delta" }}]

[package.dev-dependencies]
dev = [{{ name = "pkg-tool" }}]

[[package]]
name = "pkg-alpha"
version = "1.0"
source = {{ registry = "https://example.invalid/simple" }}
dependencies = [{{ name = "pkg-gamma", marker = "sys_platform == 'win32'" }}]
wheels = [
  {{ url = "https://example.invalid/pkg_alpha-1.0-cp313-cp313-macosx_11_0_arm64.whl", hash = "sha256:{"b" * 64}", size = 9 }},
  {{ url = "https://example.invalid/pkg_alpha-1.0-cp313-cp313-manylinux_2_17_x86_64.whl", hash = "{H}", size = 10 }},
]

[package.optional-dependencies]
x1 = [{{ name = "pkg-beta" }}]

[[package]]
name = "pkg-beta"
version = "2.0"
source = {{ registry = "https://example.invalid/simple" }}
sdist = {{ url = "https://example.invalid/pkg_beta-2.0.tar.gz", hash = "{H}", size = 20 }}

[[package]]
name = "pkg-gamma"
version = "3.0"
source = {{ registry = "https://example.invalid/simple" }}
wheels = [{{ url = "https://example.invalid/pkg_gamma-3.0-py3-none-any.whl", hash = "{H}", size = 30 }}]

[[package]]
name = "pkg-delta"
version = "4.0"
source = {{ registry = "https://example.invalid/simple" }}
wheels = [{{ url = "https://example.invalid/pkg_delta-4.0-cp312-abi3-manylinux_2_28_x86_64.whl", hash = "{H}", size = 40 }}]

[[package]]
name = "pkg-tool"
version = "5.0"
source = {{ registry = "https://example.invalid/simple" }}
wheels = [{{ url = "https://example.invalid/pkg_tool-5.0-py3-none-any.whl", hash = "{H}", size = 50 }}]
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "deploy/inventory").mkdir(parents=True)
    (tmp_path / "deploy/inventory/artifacts.toml").write_text(ARTIFACTS)
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend/uv.lock").write_text(LOCK)
    meta = tmp_path / "backend/.venv/lib/python3.13/site-packages/pkg_alpha-1.0.dist-info"
    meta.mkdir(parents=True)
    (meta / "METADATA").write_text("Metadata-Version: 2.4\nName: pkg-alpha\nVersion: 1.0\nLicense-Expression: MIT\n")
    return tmp_path


def by_name(inv: dict) -> dict:
    return {e["name"]: e for e in inv["entries"]}


@pytest.mark.parametrize(
    ("filename", "score"),
    [
        ("p-1-cp313-cp313-manylinux2014_x86_64.manylinux_2_17_x86_64.whl", 3),
        ("p-1-cp311-abi3-manylinux_2_17_x86_64.whl", 2),
        ("p-1-py3-none-any.whl", 1),
        ("p-1-py3-none-manylinux2014_x86_64.whl", 1),
        ("p-1-cp313-cp313-musllinux_1_2_x86_64.whl", 0),
        ("p-1-cp313-cp313-win_amd64.whl", 0),
        ("p-1-cp314-cp314-manylinux_2_17_x86_64.whl", 0),
        ("p-1-cp313-cp313-manylinux_2_17_aarch64.whl", 0),
    ],
)
def test_wheel_score(filename: str, score: int) -> None:
    assert gen.wheel_score(filename, "cp313", "x86_64") == score


def test_python_entries(repo: Path) -> None:
    e = by_name(gen.main(["--root", str(repo)]))

    alpha = e["pkg-alpha"]
    assert (alpha["origin"], alpha["scope"], alpha["module"], alpha["license"]) == ("direct", "runtime", "mod-a", "MIT")
    assert alpha["hash"] == H and alpha["size"] == 10 and alpha["missing"] == []
    assert alpha["placement"] == "/supply/wheels/runtime/pkg_alpha-1.0-cp313-cp313-manylinux_2_17_x86_64.whl"
    assert alpha["linux_aarch64_wheel"] is False

    beta = e["pkg-beta"]  # reached only through the alpha[x1] extra; sdist only; not installed
    assert (beta["origin"], beta["scope"], beta["module"]) == ("transitive", "runtime", "core")
    assert beta["pulled_in_by"] == ["pkg-alpha"]
    assert beta["license"] == gen.UNKNOWN_LICENSE
    assert "no linux_x86_64 cp313 wheel" in beta["missing"]

    assert e["pkg-gamma"]["scope"] == gen.OFF_TARGET and "missing" not in e["pkg-gamma"]
    assert e["pkg-delta"]["scope"] == "optional extra: opt1"
    assert e["pkg-delta"]["placement"].startswith("/supply/wheels/optional/")
    assert e["pkg-tool"]["scope"] == gen.DEV and e["pkg-tool"]["origin"] == "direct"
    assert "app" not in e


def test_outputs_and_missing_section(repo: Path) -> None:
    inv = gen.main(["--root", str(repo)])
    assert inv["counts"]["entries"] == 5 and inv["counts"]["direct"] == 3 and inv["counts"]["dev"] == 1
    assert inv["runtime_wheel_bytes"] == 10 + 20
    saved = json.loads((repo / "deploy/inventory/inventory.json").read_text())
    assert saved["counts"] == inv["counts"]
    md = (repo / "deploy/inventory/REQUIREMENTS_INVENTORY.md").read_text()
    missing = md.split("## Missing or unverified artifacts")[1].split("\n## ")[0]
    assert "pkg-beta" in missing and "base image: img-1" in missing and "npm placeholder" in missing
    assert "pkg-alpha" not in missing
    assert "sha256:" not in json.dumps(inv["artifacts"])  # nothing invented for artifacts


def test_npm_lock_replaces_placeholder(repo: Path) -> None:
    (repo / "frontend").mkdir()
    (repo / "frontend/package-lock.json").write_text(json.dumps({
        "lockfileVersion": 3,
        "packages": {
            "": {"dependencies": {"npm-alpha": "^1"}},
            "node_modules/npm-alpha": {"version": "1.0.0", "integrity": "sha512-xyz", "license": "MIT"},
            "node_modules/npm-beta": {"version": "2.0.0", "dev": True},
            "node_modules/@scope/npm-mac": {"version": "3.0.0", "os": ["darwin"], "integrity": "sha512-q"},
            "node_modules/npm-musl": {"version": "4.0.0", "os": ["linux"], "cpu": ["x64"], "libc": ["musl"]},
            "node_modules/npm-gnu": {"version": "4.0.0", "os": ["linux"], "cpu": ["x64"], "libc": ["glibc"],
                                     "integrity": "sha512-g"},
        },
    }))
    inv = gen.main(["--root", str(repo)])
    e = by_name(inv)
    assert e["npm-alpha"]["origin"] == "direct" and e["npm-alpha"]["missing"] == []
    assert e["npm-alpha"]["placement"] == "/supply/npm/npm-alpha-1.0.0.tgz"
    assert e["npm-beta"]["origin"] == "transitive" and len(e["npm-beta"]["missing"]) == 2
    assert e["@scope/npm-mac"]["scope"] == gen.OFF_TARGET
    assert e["npm-musl"]["scope"] == gen.OFF_TARGET  # build stage is Debian (glibc); npm never installs it
    assert e["npm-gnu"]["scope"] != gen.OFF_TARGET and e["npm-gnu"]["target"].endswith("libc=glibc")
    assert all(a["name"] != "npm placeholder" for a in inv["artifacts"])
