"""Typed settings from ARGUS_* environment variables. Secrets are referenced by name, never held here."""

import re
from pathlib import Path

from pydantic import PositiveFloat, PositiveInt, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_SECRET_NAME = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*$")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ARGUS_", frozen=True, extra="forbid")

    # Persistent mounts (outside the image). Ops aligns these with the deployment layout.
    config_dir: Path = Path("/var/argus/config")
    secrets_dir: Path = Path("/var/argus/secrets")
    findings_dir: Path = Path("/var/argus/findings")
    scratch_dir: Path = Path("/var/argus/scratch")
    # Imported ATT&CK/ATLAS catalogs and local mappings (written by the import; compose puts it under state/).
    frameworks_dir: Path = Path("/var/argus/frameworks")
    # Read-only directory of supplied snapshot files that POST /frameworks/import may read (paths relative to it,
    # symlinks followed and kept inside). None: the import API is refused (frameworks_import_dir_unset).
    frameworks_import_dir: Path | None = None
    state_dir: Path = Path("/var/argus/state")  # SQLite durable state (argus.sqlite3) and cursor.key
    # Root that file_export source paths must resolve inside (symlinks followed). None: file exports are refused.
    import_dir: Path | None = None

    # Built SPA (directory containing index.html). None: API only.
    frontend_dist: Path | None = None

    # Outbound allowlist for every adapter and model client (argus.net). Entries are exact hosts or IP literals;
    # a leading dot (".corp.internal") matches subdomains; an optional ":port" ("es.internal:9200",
    # "[2001:db8::1]:8443") limits the entry to that port, without one any port is allowed. Empty denies all
    # egress. Plain http only for hosts in egress_http_allowlist (same entry syntax).
    egress_allowlist: frozenset[str] = frozenset()
    egress_http_allowlist: frozenset[str] = frozenset()
    # Internal CA bundle (PEM file) for TLS to sources and model endpoints: the default trust of every egress
    # client (a source's own ca_file overrides it). None: the bundled public roots (model clients refuse https).
    ca_bundle: Path | None = None

    # Client addresses allowed to create the first admin (local operator). Behind a container port mapping the
    # operator either runs setup inside the container or Ops lists the host-side address here.
    setup_clients: frozenset[str] = frozenset({"127.0.0.1", "::1"})
    session_ttl_seconds: PositiveInt = 8 * 3600
    # Login throttling. Engineering safety values, not site policy: after this many consecutive failed logins for
    # one username, or from one client address, further attempts get 429 login_throttled for
    # login_lockout_seconds, doubling per further failure up to login_lockout_max_seconds. Failures are forgotten
    # login_lockout_max_seconds after the last failure or lock; a successful login clears its username counter.
    # Behind a reverse proxy the client address is the proxy unless uvicorn trusts its forwarded headers
    # (FORWARDED_ALLOW_IPS), so the per-client limit then applies to all users together.
    login_max_failures_user: PositiveInt = 5
    login_max_failures_client: PositiveInt = 20
    login_lockout_seconds: PositiveFloat = 1.0
    login_lockout_max_seconds: PositiveFloat = 900.0
    # Concurrent password verifications (scrypt, about 16 MiB each). Bounds memory and CPU under a login flood.
    login_hash_concurrency: PositiveInt = 4
    # Largest request body accepted, by declared Content-Length and by bytes streamed, checked before parsing or
    # authentication (413 payload_too_large). Engineering safety value, not site policy: API bodies are small JSON
    # (report and framework imports name a path in a supply directory). External alerts keep their own 64 KiB cap.
    max_request_bytes: PositiveInt = 2 * 1024 * 1024
    session_cookie_secure: bool = True

    # Optional modules the operator has enabled (JSON list in ARGUS_ENABLED_MODULES). Mandatory modules are
    # always enabled.
    enabled_modules: frozenset[str] = frozenset()

    # Background worker (argus.worker). One active worker holds a lease in the database; a second process or
    # an unclean restart waits for it. In-process: started by the API lifespan. Set false when running
    # `python -m argus.worker` as a separate process instead.
    worker_in_process: bool = True
    worker_lease_seconds: PositiveFloat = 30.0
    worker_poll_seconds: PositiveFloat = 2.0
    purge_interval_seconds: PositiveFloat = 300.0
    # Scratch quotas in bytes, per job and across all jobs (P-007: no production default). While either is
    # unset the worker does not start jobs that need scratch and pauses them with code scratch_quota_unset.
    scratch_quota_bytes: PositiveInt | None = None
    scratch_total_bytes: PositiveInt | None = None
    # Analysis pipeline (argus.pipeline, P-007: no production default). In-memory frame bytes buffered per window
    # before spilling to DuckDB in the job scratch directory, and rows per converted batch / requested page.
    # While either is unset pipeline jobs pause with code pipeline_limits_unset.
    pipeline_memory_bytes: PositiveInt | None = None
    pipeline_batch_rows: PositiveInt | None = None
    # Performance tunables (19B, docs/perf/tuning.md). Unset keeps the untuned behavior; no production value is
    # implied. Results (counts, evidence references, coverage) are identical whatever their values.
    # Rows requested per source page (capped by the source's max_page_size); unset: pipeline_batch_rows.
    pipeline_page_rows: PositiveInt | None = None
    # file_export: pages served from one scan of the staged copy (memory: that many pages); unset: 1.
    file_export_read_ahead_pages: PositiveInt | None = None
    # file_export: most in-scope rows held in the per-run aggregate index (8 bytes each); unset: no index.
    file_export_aggregate_index_rows: PositiveInt | None = None

    # Production publication of manual alerts (15A, Publication policy). Owner decision: stays False until the
    # deployment owner authorizes production publication. While False every alert is a local test-mode draft and
    # a request for production mode is refused (production_publication_disabled). Even when True, production
    # needs a non-test run and the analyst's explicit choice per alert. Automated (rule) publication is 15B/15C.
    alerts_production_enabled: bool = False
    # Global ceiling on rule-originated alerts per UTC day across all activated rules (15C, P-007: no production
    # default). While unset no rule alert is created: matches of activated revisions are counted as suppressed
    # (global_ceiling_unset). Reaching it pauses every rule publisher until an approver resumes them.
    alerts_rule_daily_ceiling: PositiveInt | None = None

    @field_validator("import_dir", "frameworks_import_dir", "frontend_dist", "ca_bundle", mode="before")
    @classmethod
    def _blank_path_is_unset(cls, v: object) -> object:
        """An empty ARGUS_* value means unset, never Path("") (the current directory)."""
        return None if isinstance(v, str) and not v.strip() else v

    @property
    def database_path(self) -> Path:
        return self.state_dir / "argus.sqlite3"

    def read_secret(self, name: str) -> SecretStr:
        """Read a mounted secret file by reference name. The value never enters settings or logs."""
        if not _SECRET_NAME.match(name):
            raise ValueError("invalid secret reference name")
        return SecretStr((self.secrets_dir / name).read_text(encoding="utf-8").strip())
