import logging
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

from argus.alerts import LocalOnlyPublisher
from argus.api import (
    access,
    aigov_history_routes,
    aigov_routes,
    alerts_routes,
    analytics_routes,
    annotations_routes,
    assistant_routes,
    cases_routes,
    challenge_routes,
    commands_routes,
    conversation_routes,
    correlation_routes,
    discovery_routes,
    frameworks_matrix_routes,
    frameworks_routes,
    graph_routes,
    install_error_handlers,
    investigations,
    reconciliation_routes,
    refresh_routes,
    reports_routes,
    rollout_routes,
    routes,
    rules_routes,
    run_control,
    runs,
    scopes,
    selections,
    settings_routes,
    summaries_routes,
    timeline_routes,
    workspace_routes,
)
from argus.api.body_limit import BodyLimit
from argus.auth import is_configured, issue_setup_token
from argus.contracts import ErrorEnvelope
from argus.db import Database
from argus.jobs.binding import default_factory, make_binder
from argus.jobs.runners import build_runners, load_discovery_config
from argus.perf import routes as perf_routes
from argus.registry import ModuleRegistry
from argus.settings import Settings
from argus.worker import Worker
from argus.worker.logs import configure_logging

# Reachable while unconfigured (no admin yet). Everything else under /api answers setup_required.
_UNCONFIGURED_OPEN = ("/api/v1/health", "/api/v1/version")
_SETUP_PREFIX = "/api/v1/setup/"


def _is_api(path: str) -> bool:
    return path == "/api" or path.startswith("/api/")


class _Spa(StaticFiles):
    """Built frontend: real files as-is, index.html for client-side routes. Never answers /api paths."""

    async def get_response(self, path: str, scope):
        if _is_api("/" + path):
            raise HTTPException(404, "Not Found")
        try:
            return await super().get_response(path, scope)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            return await super().get_response("index.html", scope)


def create_app(settings: Settings | None = None, registry: ModuleRegistry | None = None) -> FastAPI:
    """Build the API. Interactive docs are off (they load assets from public CDNs); the spec stays available."""
    settings = settings or Settings()
    configure_logging()  # argus.* INFO events to stderr (container log), whitelisted fields only
    if any(ip.strip() == "*" for ip in os.environ.get("FORWARDED_ALLOW_IPS", "").split(",")):
        # uvicorn then takes the client address from X-Forwarded-For sent by anyone: login throttling per client
        # and the setup loopback check can be spoofed. Trust only the reverse proxy's address (docs/ops).
        logging.getLogger("argus.startup").warning(
            "FORWARDED_ALLOW_IPS trusts every peer: client addresses used for login throttling and the setup "
            "loopback check can be spoofed; list only the reverse proxy address")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # One background worker per process; the database worker lease keeps it to one active per deployment.
        worker = Worker(settings, app.state.db, app.state.runners) if settings.worker_in_process else None
        if worker:
            worker.start_thread()
        yield
        if worker:
            worker.stop(timeout=settings.worker_lease_seconds)

    app = FastAPI(title="ARGUS", openapi_url="/api/v1/openapi.json", docs_url=None, redoc_url=None,
                  lifespan=lifespan)
    app.state.settings = settings
    app.state.registry = registry or ModuleRegistry.resolve(settings=settings)
    app.state.db = Database(settings.database_path)
    app.state.db.migrate()
    app.state.configured = False  # cached once true; admins cannot be removed through the API
    with app.state.db.transaction() as conn:
        if not is_configured(conn):
            issue_setup_token(settings)  # fresh per start; POST /setup/admin needs it
    app.state.login_slots = threading.BoundedSemaphore(settings.login_hash_concurrency)
    # Source adapters are built only through this factory (argus.adapters convention), after the scope gate.
    app.state.adapter_factory = default_factory
    # Identity directory provider for sources with subject_identity "directory"; none is configured yet.
    app.state.identity_directory = None
    # Alert publication boundary (15A): local only. No external publisher exists; see argus.alerts.publish.
    app.state.alert_publisher = LocalOnlyPublisher()

    def directory():
        return app.state.identity_directory() if app.state.identity_directory else None

    binder = make_binder(settings, app.state.db,
                         factory=lambda *a, **kw: app.state.adapter_factory(*a, **kw), directory=directory)
    app.state.runners = build_runners(settings, app.state.db, binder, directory=directory,
                                      publisher=lambda: app.state.alert_publisher, registry=app.state.registry)
    # 08A discovery site configuration (approved file, no defaults); None reports config_unset.
    app.state.discovery_config = load_discovery_config(settings)
    # 09A correlation site configuration (approved file, no defaults); None reports config_unset.
    app.state.correlation_config = correlation_routes.load_correlation_config(settings)
    # 09B summary site configuration (sessions and narrative; approved file, no defaults); None: config_unset.
    app.state.summary_config = summaries_routes.load_summary_config(settings)
    # 14A relationship graph site configuration (approved file, no defaults); None reports config_unset.
    app.state.graph_config = graph_routes.load_graph_config(settings)

    def configured() -> bool:
        if not app.state.configured:
            with app.state.db.transaction() as conn:
                app.state.configured = is_configured(conn)
        return app.state.configured

    @app.middleware("http")
    async def setup_gate(request: Request, call_next):
        path = request.url.path
        if (_is_api(path) and path not in _UNCONFIGURED_OPEN and not path.startswith(_SETUP_PREFIX)
                and not await run_in_threadpool(configured)):
            envelope = ErrorEnvelope(code="setup_required", message="create the first local admin via setup")
            return JSONResponse(envelope.model_dump(mode="json"), status_code=503,
                                headers={"Cache-Control": "no-store"})
        response = await call_next(request)
        if _is_api(path):  # 02C: API answers (event pages included) are never kept in the browser's HTTP cache
            response.headers["Cache-Control"] = "no-store"
        return response

    # Outermost (added last): bodies are capped before the setup gate, authentication and parsing (M8).
    app.add_middleware(BodyLimit, max_bytes=settings.max_request_bytes)
    install_error_handlers(app)
    # runs before investigations: its fixed paths (/investigations/sources) precede /investigations/{job_id}.
    for module in (routes, access, scopes, runs, investigations, settings_routes, analytics_routes,
                   discovery_routes, correlation_routes, graph_routes, selections, timeline_routes, run_control,
                   alerts_routes,
                   commands_routes, aigov_routes, aigov_history_routes, summaries_routes, annotations_routes,
                   frameworks_routes, frameworks_matrix_routes, cases_routes, challenge_routes, rules_routes,
                   rollout_routes,
                   refresh_routes, workspace_routes,
                   reports_routes, assistant_routes, conversation_routes, perf_routes, reconciliation_routes):
        app.include_router(module.router)
    dist = settings.frontend_dist
    if dist is not None and (Path(dist) / "index.html").is_file():
        app.mount("/", _Spa(directory=dist), name="spa")
    return app
