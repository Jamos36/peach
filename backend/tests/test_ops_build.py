"""Static checks on the image build and compose file (task 01A). No Docker needed."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
DOCKERFILE = (REPO / "Dockerfile").read_text()
DOCKERIGNORE = (REPO / ".dockerignore").read_text()
COMPOSE = (REPO / "compose.yaml").read_text()


def _instructions() -> list[str]:
    """Dockerfile instructions with line continuations joined and comments dropped."""
    text = re.sub(r"\\\n", " ", DOCKERFILE)
    return [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]


def test_build_installs_only_from_supplied_packages():
    runs = [i for i in _instructions() if i.startswith("RUN")]
    pip = [r for r in runs if "pip install" in r]
    npm = [r for r in runs if re.search(r"\bnpm (ci|install)\b", r)]
    assert pip and npm
    assert all("--no-index" in r and "--require-hashes" in r for r in pip)
    assert all("npm ci --offline" in r for r in npm)
    for tool in ("curl", "wget", "apt-get", "apk", "git clone", "uv "):
        assert not any(tool in r for r in runs), tool
    assert not DOCKERFILE.startswith("# syntax=")  # would pull a frontend image from a public registry


def test_build_runs_hygiene_gate_and_runtime_is_non_root():
    ins = _instructions()
    assert any("argus.evaluation.hygiene /src" in i for i in ins)
    runtime = ins[max(n for n, i in enumerate(ins) if i.startswith("FROM")):]
    users = [i for i in runtime if i.startswith("USER")]
    assert users and users[-1].split()[1].split(":")[0] not in {"root", "0"}
    assert any(i.startswith("HEALTHCHECK") and "/api/v1/health" in i for i in runtime)
    assert not any(i.startswith("VOLUME") for i in ins)


def test_dockerignore_is_an_allowlist_without_dev_or_test_content():
    lines = [ln.strip() for ln in DOCKERIGNORE.splitlines() if ln.strip() and not ln.startswith("#")]
    assert lines[0] == "*"
    included = {ln[1:] for ln in lines if ln.startswith("!")}
    assert included == {
        "backend/pyproject.toml", "backend/src/", "frontend/",
        "deploy/requirements-runtime.txt", "deploy/inventory/inventory.json",
    }
    for excluded in ("frontend/node_modules", "frontend/dist", "**/*.sqlite", "**/.env"):
        assert excluded in lines


def test_compose_mounts_and_exposure():
    assert re.search(r"target: /var/argus/config, read_only: true", COMPOSE)
    assert re.search(r"target: /var/argus/secrets, read_only: true", COMPOSE)
    assert re.search(r"target: /var/argus/findings\}", COMPOSE)
    assert re.search(r"/var/argus/scratch:size=\$\{ARGUS_SCRATCH_SIZE:\?", COMPOSE)
    assert "${ARGUS_BIND:-127.0.0.1}" in COMPOSE
    assert "read_only: true\n" in COMPOSE and "pull_policy: never" in COMPOSE
    assert "watchtower" not in COMPOSE.lower()


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv not installed")
def test_requirements_export_matches_lock():
    out = subprocess.run(
        ["uv", "export", "--frozen", "--no-dev", "--no-emit-project", "--no-header", "--quiet"],
        cwd=REPO / "backend", check=True, capture_output=True, text=True,
    ).stdout
    assert (REPO / "deploy/requirements-runtime.txt").read_text() == out, "re-export: see docs/ops/deploy.md"
