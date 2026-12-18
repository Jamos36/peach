from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

from argus.api import access, install_error_handlers, investigations, routes
from argus.auth import is_configured
from argus.contracts import ErrorEnvelope
from argus.db import Database
from argus.registry import ModuleRegistry
from argus.settings import Settings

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
    app = FastAPI(title="ARGUS", openapi_url="/api/v1/openapi.json", docs_url=None, redoc_url=None)
    app.state.settings = settings
    app.state.registry = registry or ModuleRegistry.resolve(settings=settings)
    app.state.db = Database(settings.database_path)
    app.state.db.migrate()
    app.state.configured = False  # cached once true; admins cannot be removed through the API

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
            return JSONResponse(envelope.model_dump(mode="json"), status_code=503)
        return await call_next(request)

    install_error_handlers(app)
    for module in (routes, access, investigations):
        app.include_router(module.router)
    dist = settings.frontend_dist
    if dist is not None and (Path(dist) / "index.html").is_file():
        app.mount("/", _Spa(directory=dist), name="spa")
    return app
