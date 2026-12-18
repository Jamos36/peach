from fastapi import FastAPI

from argus.api import install_error_handlers, router
from argus.registry import ModuleRegistry
from argus.settings import Settings


def create_app(settings: Settings | None = None, registry: ModuleRegistry | None = None) -> FastAPI:
    """Build the API. Interactive docs are off (they load assets from public CDNs); the spec stays available."""
    settings = settings or Settings()
    app = FastAPI(title="ARGUS", openapi_url="/api/v1/openapi.json", docs_url=None, redoc_url=None)
    app.state.settings = settings
    app.state.registry = registry or ModuleRegistry.resolve(settings=settings)
    install_error_handlers(app)
    app.include_router(router)
    return app
