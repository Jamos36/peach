"""Setup pages (02B): source status and connection tests, secret references, model providers, retention,
module enablement and diagnostics.

Responses carry secret reference *names* and whether the mounted file exists; never file content. Connection
test outcomes carry an error code and a fixed safe message; never adapter reasons, response bodies or stacks.

Source status (04D): `GET /sources/status` lists every configured source for analysts and admins (no options,
endpoints or secret references) with its contact state, last success, last failure code and the analyses and
investigations (analysts only) that depend on it; a disconnected or unavailable source stays listed. Connection tests and pipeline runs update it.

Source adapters opt in to connection tests by exposing `from_source_config(cfg: SourceConfig, settings: Settings)
-> SourceAdapter` in their package (`argus.adapters.<kind>`); without it a test reports `unavailable`.
"""

import asyncio
import importlib
import os
import re
import sqlite3
from collections import Counter
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, Depends, Request
from pydantic import PositiveInt

from argus.auth import Conn, CurrentPrincipal, Principal, require
from argus.contracts import CONTRACT_VERSIONS, Contract, ErrorEnvelope, HealthStatus, UtcDatetime
from argus.db import EXPIRING_TABLES, SourceConfig, _migrations, audit, get_source, list_sources, now_utc, ts
from argus.db.source_status import SourceContact, load_contacts, record_contact
from argus.inference.config import ModelProvider
from argus.inference.status import (
    LastProbe,
    ProbeResult,
    TaskStatus,
    last_probes,
    load_providers,
    record_probe,
    task_status,
)
from argus.net import EgressDenied, check_endpoint
from argus.settings import Settings

from .errors import ApiError
from .routes import _app_version

router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})

SourcesAdmin = Annotated[Principal, Depends(require("admin.sources"))]
# Source status: analysts and admins (21B); the affected-investigations list needs investigations.read too.
SourcesReader = Annotated[Principal, Depends(require("sources.read"))]
SettingsAdmin = Annotated[Principal, Depends(require("admin.settings"))]

_NAME = r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*$"  # same rule as Settings.read_secret
_SECRET_NAME = re.compile(_NAME)
HEALTH_TIMEOUT_SECONDS = 15
# Retention object types the site can set (sessions follow ARGUS_SESSION_TTL_SECONDS, login_throttle the lockout
# settings instead; analytics rows take the checkpoints retention).
RETENTION_TYPES = tuple(t for t in EXPIRING_TABLES if t not in ("sessions", "login_throttle")
                        and not t.startswith("analytics_"))

_EGRESS_CODES = {
    "host not in egress allowlist": ("not_allowlisted", "host is not on the egress allowlist"),
    "plain http not allowed for host": ("plain_http_not_allowed", "plain http is not allowed for this host"),
    "credentials in URL not allowed": ("credentials_in_url", "credentials in the URL are not allowed"),
    "scheme not allowed": ("invalid_url", "only https or http endpoints are allowed"),
    "missing host": ("invalid_url", "endpoint has no host"),
}
_HEALTH_FAILURES = {
    HealthStatus.degraded: "source reports degraded health",
    HealthStatus.unavailable: "source is unreachable or unavailable",
    HealthStatus.unauthorized: "source refused the configured credentials",
}


class Check(Contract):
    """A configuration problem found without contacting the endpoint."""

    code: Literal["not_allowlisted", "plain_http_not_allowed", "credentials_in_url", "invalid_url",
                  "missing_trust_configuration", "secret_missing"]
    message: str


class Connection(Contract):
    """saved: stored and not tested since the last save. connected/failed/unavailable: last test outcome."""

    state: Literal["saved", "connected", "failed", "unavailable"]
    code: str | None = None
    message: str | None = None
    checked_at: UtcDatetime | None = None


SecretState = Literal["present", "missing"] | None


class SourceView(Contract):
    config: SourceConfig
    secret: SecretState
    connection: Connection
    checks: tuple[Check, ...]
    contact: SourceContact = SourceContact()  # last success / failure from tests and runs (04D)


# Shared checks ---------------------------------------------------------------------------------------------

def _secret_state(settings: Settings, name: str | None) -> SecretState:
    if name is None:
        return None
    return "present" if _SECRET_NAME.match(name) and (settings.secrets_dir / name).is_file() else "missing"


def _endpoint_checks(url: str, settings: Settings) -> list[Check]:
    try:
        parsed = check_endpoint(url, settings)
    except EgressDenied as exc:
        code, message = _EGRESS_CODES.get(str(exc), ("invalid_url", "endpoint is not allowed"))
        checks = [Check(code=code, message=message)]
        try:
            parsed = httpx.URL(url)
        except httpx.InvalidURL:
            return checks
    except httpx.InvalidURL:
        return [Check(code="invalid_url", message="endpoint is not a valid URL")]
    else:
        checks = []
    if parsed.scheme == "https":
        if settings.ca_bundle is None:
            checks.append(Check(code="missing_trust_configuration",
                                message="no internal CA bundle is configured (ARGUS_CA_BUNDLE)"))
        elif not settings.ca_bundle.is_file():
            checks.append(Check(code="missing_trust_configuration",
                                message="the configured CA bundle file is not present"))
    return checks


def _is_url(value: object) -> bool:
    return isinstance(value, str) and value.lower().startswith(("http://", "https://"))


def _mask_url(value: str) -> str:
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        return value
    return str(url.copy_with(userinfo=b"***")) if url.userinfo else value


def _secret_checks(settings: Settings, name: str | None) -> list[Check]:
    if _secret_state(settings, name) == "missing":
        return [Check(code="secret_missing", message="the referenced secret file is not mounted")]
    return []


# Sources ---------------------------------------------------------------------------------------------------

def _source_view(row: sqlite3.Row, settings: Settings, contact: SourceContact | None = None) -> SourceView:
    cfg = SourceConfig.model_validate_json(row["config_json"])
    checks = _secret_checks(settings, cfg.secret_ref)
    for value in cfg.options.values():
        if _is_url(value):
            checks += _endpoint_checks(value, settings)
    masked = cfg.model_copy(update={"options": {k: _mask_url(v) if _is_url(v) else v
                                                for k, v in cfg.options.items()}})
    if row["tested_at"] is None or row["tested_at"] < row["updated_at"]:
        connection = Connection(state="saved")
    else:
        connection = Connection(state=row["outcome"], code=row["code"], message=row["message"],
                                checked_at=row["tested_at"])
    return SourceView(config=masked, secret=_secret_state(settings, cfg.secret_ref), connection=connection,
                      checks=tuple(dict.fromkeys(checks)), contact=contact or SourceContact())


_SOURCE_ROWS = ("SELECT s.id, s.config_json, s.updated_at, t.outcome, t.code, t.message, t.tested_at FROM sources s "
                "LEFT JOIN source_tests t ON t.source_id = s.id")


@router.get("/settings/sources")
def source_status(request: Request, conn: Conn, _: SourcesAdmin) -> list[SourceView]:
    """Configured sources with secret presence, last connection test and configuration checks."""
    settings, contacts = request.app.state.settings, load_contacts(conn)
    return [_source_view(r, settings, contacts.get(r["id"])) for r in conn.execute(_SOURCE_ROWS + " ORDER BY s.id")]


def _run_health(cfg: SourceConfig, request: Request) -> tuple[str, str | None, str | None]:
    settings, registry = request.app.state.settings, request.app.state.registry
    if _secret_state(settings, cfg.secret_ref) == "missing":
        return "failed", "secret_missing", "the referenced secret file is not mounted"
    state = registry.states.get(cfg.kind)
    if state is None or state.status.value != "available":
        status = state.status.value if state else "unknown"
        return "unavailable", "module_unavailable", f"source module for kind '{cfg.kind}' is {status}"
    factory = getattr(importlib.import_module(registry.manifests[cfg.kind].package), "from_source_config", None)
    if factory is None:
        return "unavailable", "test_unsupported", "this source module does not provide a connection test"

    async def probe():
        adapter = factory(cfg, settings)
        return await asyncio.wait_for(adapter.health(), HEALTH_TIMEOUT_SECONDS)

    try:
        health = asyncio.run(probe())
    except EgressDenied as exc:
        return "failed", "egress_denied", _EGRESS_CODES.get(str(exc), ("", "endpoint is not allowed"))[1]
    except TimeoutError:
        return "failed", "timeout", f"no answer within {HEALTH_TIMEOUT_SECONDS} seconds"
    except FileNotFoundError:
        return "failed", "secret_missing", "the referenced secret file is not mounted"
    except Exception as exc:  # noqa: BLE001 - class name only: messages may echo responses or config
        return "failed", "health_check_error", f"connection test raised {type(exc).__name__}"
    if health.status is HealthStatus.ok:
        return "connected", None, None
    return "failed", health.status.value, _HEALTH_FAILURES[health.status]


@router.post("/sources/{source_id}/test")
def test_source(source_id: str, request: Request, conn: Conn, who: SourcesAdmin) -> SourceView:
    """Run the adapter's health check and record the outcome (code and safe message only)."""
    cfg = get_source(conn, source_id)
    if cfg is None:
        raise ApiError(404, "not_found", "not found")
    outcome, code, message = _run_health(cfg, request)
    if outcome != "unavailable":  # unavailable: no contact was attempted (module or test missing)
        record_contact(conn, source_id, "health_test", now_utc(), (code or outcome) if outcome == "failed" else None)
    conn.execute("INSERT INTO source_tests (source_id, outcome, code, message, tested_at) VALUES (?, ?, ?, ?, ?) "
                 "ON CONFLICT (source_id) DO UPDATE SET outcome = excluded.outcome, code = excluded.code, "
                 "message = excluded.message, tested_at = excluded.tested_at",
                 (source_id, outcome, code, message, ts(now_utc())))
    audit(conn, who.user_id, "source.test", "source", source_id, outcome)
    row = conn.execute(_SOURCE_ROWS + " WHERE s.id = ?", (source_id,)).fetchone()
    return _source_view(row, request.app.state.settings, load_contacts(conn).get(source_id))


# Source status for analysts (04D) ---------------------------------------------------------------------------

class AffectedInvestigation(Contract):
    job_id: str
    case_id: str
    state: str


class SourceStatus(Contract):
    """connected / disconnected: the latest recorded contact succeeded / failed. not_contacted: never tested or
    used. unavailable: the source module is not available here (whatever the last contact was)."""

    id: str
    kind: str
    name: str
    state: Literal["connected", "disconnected", "unavailable", "not_contacted"]
    module_status: str
    last_success_at: UtcDatetime | None
    last_failure_at: UtcDatetime | None
    last_failure_code: str | None
    affected_analyses: tuple[str, ...]  # analyses that depend on this source (registry)
    investigations: tuple[AffectedInvestigation, ...]  # unfinished runs using it, in the caller's cases


# Runs that are still to finish or resume; complete, cancelled and draft runs are not affected.
_AFFECTED_STATES = ("estimated", "queued", "running", "paused", "partial", "failed")
_AFFECTED_CAP = 50


def _affected_analyses(registry, kind: str) -> tuple[str, ...]:
    manifest = registry.manifests.get(kind)
    if manifest is None:
        return ()
    out = list(manifest.analyses)
    for m in registry.manifests.values():
        if m.id != kind and m.requires & manifest.provides:
            out += m.analyses
    return tuple(dict.fromkeys(out))


def source_statuses(conn: sqlite3.Connection, registry, user_id: str,
                    source_ids: tuple[str, ...] | None = None, with_investigations: bool = True
                    ) -> list[SourceStatus]:
    """Status of configured sources (all, or `source_ids`), with investigations limited to the user's cases."""
    contacts, out = load_contacts(conn), []
    marks = ", ".join("?" * len(_AFFECTED_STATES))
    for cfg in list_sources(conn):
        if source_ids is not None and cfg.id not in source_ids:
            continue
        contact = contacts.get(cfg.id) or SourceContact()
        module = registry.states.get(cfg.kind)
        module_status = module.status.value if module else "unknown"
        state = contact.state if module_status == "available" else "unavailable"
        jobs = conn.execute(
            f"SELECT j.id, j.case_id, j.state FROM jobs j JOIN case_members m ON m.case_id = j.case_id "
            f"AND m.user_id = ? WHERE j.state IN ({marks}) AND EXISTS (SELECT 1 FROM "
            f"json_each(j.plan_json, '$.source_ids') WHERE value = ?) ORDER BY j.updated_at DESC LIMIT ?",
            (user_id, *_AFFECTED_STATES, cfg.id, _AFFECTED_CAP)).fetchall() if with_investigations else ()
        out.append(SourceStatus(
            id=cfg.id, kind=cfg.kind, name=cfg.name, state=state, module_status=module_status,
            last_success_at=contact.last_success_at, last_failure_at=contact.last_failure_at,
            last_failure_code=contact.last_failure_code,
            affected_analyses=_affected_analyses(registry, cfg.kind),
            investigations=tuple(AffectedInvestigation(job_id=r[0], case_id=r[1], state=r[2]) for r in jobs)))
    return out


@router.get("/sources/status")
def sources_status(request: Request, conn: Conn, who: SourcesReader) -> list[SourceStatus]:
    """Every configured source with its contact state, last successful contact, last failure code and what
    depends on it. Ids, kinds and names only: no options, endpoints or secret references. Callers without
    investigations.read (admins) get no investigations: case data stays with case members."""
    return source_statuses(conn, request.app.state.registry, who.user_id,
                           with_investigations="investigations.read" in who.permissions)


# Secret references -----------------------------------------------------------------------------------------

class SecretReference(Contract):
    name: str
    present: bool
    used_by: tuple[str, ...]  # "source:<id>" / "model:<id>"


class SecretReferences(Contract):
    directory: Literal["present", "missing"]
    references: tuple[SecretReference, ...]


@router.get("/settings/secrets")
def secret_references(request: Request, conn: Conn, _: SettingsAdmin) -> SecretReferences:
    """Mounted secret file names (never content) and the configuration referencing each."""
    secrets_dir = request.app.state.settings.secrets_dir
    present = {p.name for p in secrets_dir.iterdir() if _SECRET_NAME.match(p.name) and p.is_file()} \
        if secrets_dir.is_dir() else set()
    used: dict[str, list[str]] = {}
    for kind, table in (("source", "sources"), ("model", "model_providers")):
        for row in conn.execute(f"SELECT id, json_extract(config_json, '$.secret_ref') FROM {table} ORDER BY id"):
            if row[1]:
                used.setdefault(row[1], []).append(f"{kind}:{row[0]}")
    return SecretReferences(
        directory="present" if secrets_dir.is_dir() else "missing",
        references=tuple(SecretReference(name=n, present=n in present, used_by=tuple(used.get(n, ())))
                         for n in sorted(present | used.keys())))


# Model providers (configuration: argus.inference.config; clients and probes: argus.inference, 07A) ----------

class ModelProviderView(Contract):
    config: ModelProvider
    secret: SecretState
    checks: tuple[Check, ...]
    connection: Connection = Connection(state="saved")
    probe: ProbeResult | None = None  # details of the last connection test


def _model_view(cfg: ModelProvider, settings: Settings, last: LastProbe | None = None) -> ModelProviderView:
    connection = Connection(state="saved") if last is None or last.state == "saved" else \
        Connection(state=last.state, code=last.code, message=last.message, checked_at=last.checked_at)
    return ModelProviderView(config=cfg, secret=_secret_state(settings, cfg.secret_ref),
                             checks=tuple(_secret_checks(settings, cfg.secret_ref)
                                          + _endpoint_checks(cfg.base_url, settings)),
                             connection=connection, probe=last.result if last else None)


@router.get("/settings/models")
def model_providers(request: Request, conn: Conn, _: SettingsAdmin) -> list[ModelProviderView]:
    settings, probes = request.app.state.settings, last_probes(conn)
    return [_model_view(cfg, settings, probes.get(cfg.id)) for cfg in load_providers(conn)]


@router.put("/settings/models/{provider_id}")
def put_model_provider(provider_id: str, body: ModelProvider, request: Request, conn: Conn,
                       who: SettingsAdmin) -> ModelProviderView:
    """Store provider settings. Allowlist and trust problems are reported, not rejected: Ops may fix them."""
    if body.id != provider_id:
        raise ApiError(422, "id_mismatch", "body id must match path")
    conn.execute("INSERT INTO model_providers (id, config_json, updated_at) VALUES (?, ?, ?) "
                 "ON CONFLICT (id) DO UPDATE SET config_json = excluded.config_json, "
                 "updated_at = excluded.updated_at", (body.id, body.model_dump_json(), ts(now_utc())))
    audit(conn, who.user_id, "model_provider.save", "model_provider", provider_id, "saved")
    return _model_view(body, request.app.state.settings)


def _inference_available(request: Request) -> bool:
    state = request.app.state.registry.states.get("inference")
    return state is not None and state.status.value == "available"


@router.post("/settings/models/{provider_id}/test")
def test_model_provider(provider_id: str, request: Request, conn: Conn, who: SettingsAdmin) -> ModelProviderView:
    """Capability probe (model list, optional structured-output request). Records a code and safe message only."""
    row = conn.execute("SELECT config_json FROM model_providers WHERE id = ?", (provider_id,)).fetchone()
    if row is None:
        raise ApiError(404, "not_found", "not found")
    cfg, settings = ModelProvider.model_validate_json(row[0]), request.app.state.settings
    if not _inference_available(request):
        result = ProbeResult(outcome="unavailable", code="module_unavailable",
                             message="the inference module is not available")
    else:
        from argus.inference.probe import probe  # imports Pydantic AI only when a test runs

        try:
            result = asyncio.run(asyncio.wait_for(
                probe(cfg, settings, transport=getattr(request.app.state, "inference_transport", None)),
                HEALTH_TIMEOUT_SECONDS * 3))
        except TimeoutError:
            result = ProbeResult(outcome="failed", code="timeout", message="the connection test did not finish")
    record_probe(conn, provider_id, result)
    audit(conn, who.user_id, "model_provider.test", "model_provider", provider_id, result.outcome)
    return _model_view(cfg, settings, last_probes(conn).get(provider_id))


class InferenceStatus(Contract):
    module: str  # inference module status from the registry
    tasks: tuple[TaskStatus, ...]


@router.get("/inference/status")
def inference_status(request: Request, conn: Conn, _: CurrentPrincipal) -> InferenceStatus:
    """Route readiness per task: configured route, approved fallback and last probe outcome. No endpoints."""
    state = request.app.state.registry.states.get("inference")
    return InferenceStatus(module=state.status.value if state else "absent",
                           tasks=tuple(task_status(load_providers(conn), last_probes(conn))))


# Retention -------------------------------------------------------------------------------------------------

class RetentionPolicy(Contract):
    object_type: str
    days: PositiveInt | None  # None: not set, a site decision


class RetentionUpdate(Contract):
    days: PositiveInt | None


@router.get("/settings/retention")
def retention(conn: Conn, _: SettingsAdmin) -> list[RetentionPolicy]:
    set_days = dict(conn.execute("SELECT object_type, days FROM retention_policies").fetchall())
    return [RetentionPolicy(object_type=t, days=set_days.get(t)) for t in RETENTION_TYPES]


@router.put("/settings/retention/{object_type}")
def put_retention(object_type: str, body: RetentionUpdate, conn: Conn, who: SettingsAdmin) -> RetentionPolicy:
    if object_type not in RETENTION_TYPES:
        raise ApiError(404, "unknown_object_type", "no retention policy applies to this object type")
    if body.days is None:
        conn.execute("DELETE FROM retention_policies WHERE object_type = ?", (object_type,))
    else:
        conn.execute("INSERT INTO retention_policies (object_type, days) VALUES (?, ?) "
                     "ON CONFLICT (object_type) DO UPDATE SET days = excluded.days", (object_type, body.days))
    audit(conn, who.user_id, "retention.set", "retention_policy", object_type, "unset" if body.days is None else "set")
    return RetentionPolicy(object_type=object_type, days=body.days)


# Modules and diagnostics -----------------------------------------------------------------------------------

class ModuleSettings(Contract):
    enabled: tuple[str, ...]  # ARGUS_ENABLED_MODULES; mandatory modules are always enabled
    change_requires_restart: bool = True


@router.get("/settings/modules")
def module_settings(request: Request, _: CurrentPrincipal) -> ModuleSettings:
    return ModuleSettings(enabled=tuple(sorted(request.app.state.settings.enabled_modules)))


class MountCheck(Contract):
    name: str
    path: str
    exists: bool
    readable: bool
    writable: bool


class Diagnostics(Contract):
    app_version: str
    contracts: dict[str, int]
    schema_version: int
    schema_expected: int
    mounts: tuple[MountCheck, ...]
    egress_allowlist_entries: int
    egress_http_allowlist_entries: int
    ca_bundle: Literal["not_configured", "present", "missing"]
    module_status: dict[str, int]
    enabled_modules: tuple[str, ...]


_MOUNTS = ("config_dir", "secrets_dir", "findings_dir", "scratch_dir", "frameworks_dir", "state_dir")


@router.get("/settings/diagnostics")
def diagnostics(request: Request, conn: Conn, _: SettingsAdmin) -> Diagnostics:
    """Deployment self-check. Paths and counts only: no payloads, secrets or source endpoints."""
    settings: Settings = request.app.state.settings
    mounts = []
    for name in _MOUNTS + ("import_dir", "frameworks_import_dir"):
        path = getattr(settings, name)
        if path is None:  # optional mount not configured
            continue
        mounts.append(MountCheck(name=name, path=str(path), exists=path.is_dir(),
                                 readable=os.access(path, os.R_OK), writable=os.access(path, os.W_OK)))
    ca = "not_configured" if settings.ca_bundle is None else "present" if settings.ca_bundle.is_file() else "missing"
    return Diagnostics(
        app_version=_app_version(), contracts=dict(CONTRACT_VERSIONS),
        schema_version=conn.execute("SELECT max(version) FROM schema_version").fetchone()[0],
        schema_expected=len(_migrations()), mounts=tuple(mounts),
        egress_allowlist_entries=len(settings.egress_allowlist),
        egress_http_allowlist_entries=len(settings.egress_http_allowlist), ca_bundle=ca,
        module_status=dict(sorted(Counter(s.status.value for s in request.app.state.registry.states.values()).items())),
        enabled_modules=tuple(sorted(settings.enabled_modules)))
