"""Typed settings from ARGUS_* environment variables. Secrets are referenced by name, never held here."""

import re
from pathlib import Path

from pydantic import PositiveInt, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

_SECRET_NAME = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*$")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ARGUS_", frozen=True, extra="forbid")

    # Persistent mounts (outside the image). Ops aligns these with the deployment layout.
    config_dir: Path = Path("/var/argus/config")
    secrets_dir: Path = Path("/var/argus/secrets")
    findings_dir: Path = Path("/var/argus/findings")
    scratch_dir: Path = Path("/var/argus/scratch")
    frameworks_dir: Path = Path("/var/argus/frameworks")  # supplied ATT&CK/ATLAS snapshots
    state_dir: Path = Path("/var/argus/state")  # SQLite durable state (argus.sqlite3)

    # Built SPA (directory containing index.html). None: API only.
    frontend_dist: Path | None = None

    # Outbound allowlist for every adapter and model client (argus.net). Entries are exact hosts or IP literals;
    # a leading dot (".corp.internal") matches subdomains. Empty denies all egress. Plain http only for hosts in
    # egress_http_allowlist.
    egress_allowlist: frozenset[str] = frozenset()
    egress_http_allowlist: frozenset[str] = frozenset()

    # Client addresses allowed to create the first admin (local operator). Behind a container port mapping the
    # operator either runs setup inside the container or Ops lists the host-side address here.
    setup_clients: frozenset[str] = frozenset({"127.0.0.1", "::1"})
    session_ttl_seconds: PositiveInt = 8 * 3600
    session_cookie_secure: bool = True

    # Optional modules the operator has enabled (JSON list in ARGUS_ENABLED_MODULES). Mandatory modules are
    # always enabled.
    enabled_modules: frozenset[str] = frozenset()

    @property
    def database_path(self) -> Path:
        return self.state_dir / "argus.sqlite3"

    def read_secret(self, name: str) -> SecretStr:
        """Read a mounted secret file by reference name. The value never enters settings or logs."""
        if not _SECRET_NAME.match(name):
            raise ValueError("invalid secret reference name")
        return SecretStr((self.secrets_dir / name).read_text(encoding="utf-8").strip())
