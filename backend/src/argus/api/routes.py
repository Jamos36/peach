from importlib.metadata import PackageNotFoundError, version
from typing import Annotated

from fastapi import APIRouter, Depends

from argus.auth import current_principal
from argus.contracts import (
    CONTRACT_VERSIONS,
    CapabilitiesResponse,
    ErrorEnvelope,
    Health,
    ModulesResponse,
    VersionInfo,
)
from argus.registry import ModuleRegistry

from .deps import get_registry

Registry = Annotated[ModuleRegistry, Depends(get_registry)]
router = APIRouter(prefix="/api/v1", responses={"default": {"model": ErrorEnvelope}})


def _app_version() -> str:
    try:
        return version("argus")
    except PackageNotFoundError:
        return "unknown"


@router.get("/health")
def health() -> Health:
    return Health()


@router.get("/version")
def version_info() -> VersionInfo:
    return VersionInfo(app_version=_app_version(), contracts=CONTRACT_VERSIONS)


@router.get("/modules", dependencies=[Depends(current_principal)])
def modules(registry: Registry) -> ModulesResponse:
    states = tuple(registry.states.values())
    hidden = [s for s in states if not s.ui_visible]
    return ModulesResponse(
        modules=states,
        hidden_ui_routes=tuple(r for s in hidden for r in s.ui_routes),
        unavailable_analyses=tuple(a for s in hidden for a in s.analyses),
    )


@router.get("/capabilities", dependencies=[Depends(current_principal)])
def capabilities(registry: Registry) -> CapabilitiesResponse:
    unavailable: dict[str, list[str]] = {}
    for module_id, manifest in registry.manifests.items():
        for cap in manifest.provides - registry.capabilities:
            unavailable.setdefault(cap, []).append(module_id)
    return CapabilitiesResponse(available=tuple(sorted(registry.capabilities)),
                                unavailable={c: tuple(sorted(m)) for c, m in sorted(unavailable.items())})
