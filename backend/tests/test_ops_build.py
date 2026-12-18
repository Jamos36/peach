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


# 20A: secrets stay out of the build context, the image and the compose environment ------------------------

def _dockerignore_excludes(path: str) -> bool:
    """Docker's rule: the last matching pattern wins; a pattern matching a directory covers everything below."""
    excluded = False
    for raw in (ln.strip() for ln in DOCKERIGNORE.splitlines()):
        if not raw or raw.startswith("#"):
            continue
        negate, pattern = raw.startswith("!"), raw.lstrip("!").strip("/")
        regex = "".join(".*" if part == "**" else re.escape(part).replace(r"\*", "[^/]*").replace(r"\?", "[^/]")
                        for part in re.split(r"(\*\*)", pattern))
        parts = path.split("/")
        if any(re.fullmatch(regex, "/".join(parts[:n])) for n in range(1, len(parts) + 1)):
            excluded = not negate
    return excluded


@pytest.mark.parametrize("path", [
    "secrets/src-token", "state/argus.sqlite3", "state/cursor.key", "state/setup-token", "findings/f.json",
    "config/ca-bundle.pem", "imports/export.csv", ".claude/skills/x/SKILL.md", ".claude/settings.local.json",
    "backend/tests/test_ops_build.py", "backend/tests/contract/allowlist.txt", "backend/.venv/bin/python",
    "backend/src/argus/local.sqlite", "backend/src/argus/x.sqlite3", "backend/src/argus/x.db", "frontend/.env",
    "backend/src/.env", "frontend/node_modules/a/index.js", "deploy/supply/fetch_dev_wheelhouse.sh", ".git/config",
    "docs/ops/deploy.md", "progress.json", "backend/src/argus/__pycache__/app.cpython-313.pyc",
])
def test_dockerignore_excludes_secrets_state_dev_and_tests(path):
    assert _dockerignore_excludes(path), path


def test_dockerignore_keeps_build_inputs():
    for path in ("backend/src/argus/app.py", "backend/pyproject.toml", "frontend/package.json",
                 "deploy/requirements-runtime.txt", "deploy/inventory/inventory.json"):
        assert not _dockerignore_excludes(path), path


_SECRETISH = re.compile(r"(?i)(pass(word|wd)?|secret|token|api[_-]?key|credential|private[_-]?key)")


def test_dockerfile_bakes_no_secrets_or_state():
    ins = _instructions()
    for i in ins:
        if i.startswith(("ENV", "ARG", "LABEL")):
            names = re.findall(r"(?:^(?:ENV|ARG|LABEL)\s+|\s)([A-Za-z_][A-Za-z0-9_.]*)=", i)
            names += re.findall(r"^(?:ENV|ARG)\s+([A-Za-z_][A-Za-z0-9_]*)\s*$", i)
            assert not any(_SECRETISH.search(n) for n in names), i
    copies = [i for i in ins if i.startswith(("COPY", "ADD"))]
    assert not any(i.startswith("ADD") for i in copies)  # ADD can fetch URLs and unpack archives
    for i in copies:
        sources = [w for w in i.split()[1:-1] if not w.startswith("--")]
        assert not any(re.search(r"(?i)secret|state|\.sqlite|\.env|\.pem|\.key", s) for s in sources), i
    # The runtime stage creates the mount points empty; nothing is written into secrets or state at build time.
    runtime = ins[max(n for n, i in enumerate(ins) if i.startswith("FROM")):]
    assert not any("/var/argus/secrets" in i or "/var/argus/state" in i for i in runtime if i.startswith("COPY"))


def test_compose_keeps_secrets_out_of_environment_and_fails_closed():
    assert re.search(r"target: /var/argus/secrets, read_only: true", COMPOSE)
    assert re.search(r"target: /var/argus/imports, read_only: true", COMPOSE)
    assert "env_file" not in COMPOSE and "secrets:" not in COMPOSE.split("services:", 1)[1].split("networks:")[0]
    env_block = COMPOSE.split("environment:", 1)[1].split("volumes:", 1)[0]
    keys = re.findall(r"^\s+([A-Z][A-Z0-9_]*):", env_block, re.MULTILINE)
    assert keys and not any(_SECRETISH.search(k) for k in keys), keys
    assert 'ARGUS_ALERTS_PRODUCTION_ENABLED: "false"' in env_block
    assert "ARGUS_EGRESS_ALLOWLIST: ${ARGUS_EGRESS_ALLOWLIST:-[]}" in env_block
    assert "ARGUS_EGRESS_HTTP_ALLOWLIST: ${ARGUS_EGRESS_HTTP_ALLOWLIST:-[]}" in env_block
    assert "privileged" not in COMPOSE and "cap_drop: [ALL]" in COMPOSE and "no-new-privileges:true" in COMPOSE
    assert not re.search(r"(?im)^\s+ARGUS_SESSION_COOKIE_SECURE:\s*\"?false", COMPOSE)


def test_security_doc_role_matrix_matches_migrations():
    import importlib.util

    spec = importlib.util.spec_from_file_location("role_matrix", REPO / "deploy" / "tools" / "role_matrix.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    matrix = module.markdown(*module.seeded_grants())
    assert "`scopes.approve`" in matrix
    assert matrix in (REPO / "docs" / "ops" / "security_configuration.md").read_text(), \
        "regenerate: python deploy/tools/role_matrix.py"
