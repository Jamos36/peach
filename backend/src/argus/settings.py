"""Typed settings from ARGUS_* environment variables. Secrets are referenced by name, never held here."""

import re
from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

_SECRET_NAME = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*$")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ARGUS_", frozen=True, extra="forbid")

    # Persistent mounts (outside the image). Ops aligns these with the deployment layout.
    config_dir: Path = Path("/var/argus/config")
    secrets_dir: Path = Path("/var/argus/secrets")
    findings_dir: Path = Path("/var/argus/findings")
    scratch_dir: Path = Path("/var/argus/scratch")

    # Optional modules the operator has enabled (JSON list in ARGUS_ENABLED_MODULES). Mandatory modules are
    # always enabled.
    enabled_modules: frozenset[str] = frozenset()

    def read_secret(self, name: str) -> SecretStr:
        """Read a mounted secret file by reference name. The value never enters settings or logs."""
        if not _SECRET_NAME.match(name):
            raise ValueError("invalid secret reference name")
        return SecretStr((self.secrets_dir / name).read_text(encoding="utf-8").strip())
