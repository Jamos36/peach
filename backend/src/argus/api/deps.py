from collections.abc import Callable

from fastapi import Request

from argus.registry import ModuleRegistry

from .errors import ApiError


def get_registry(request: Request) -> ModuleRegistry:
    return request.app.state.registry


def require_capabilities(*capabilities: str, analysis: str) -> Callable[[Request], None]:
    """FastAPI dependency rejecting the request with 424 when any capability is unavailable.

    Usage: `@router.post(..., dependencies=[Depends(require_capabilities("source.file_export", analysis="..."))])`

    Authentication comes first (401 before 424): module enablement is not revealed to unauthenticated callers.
    """
    from argus.auth import CurrentPrincipal  # deferred: argus.auth imports argus.api.errors

    def check(request: Request, _principal: CurrentPrincipal) -> None:
        registry = get_registry(request)
        missing = sorted(set(capabilities) - registry.capabilities)
        if missing:
            raise ApiError(424, "capability_unavailable", f"analysis '{analysis}' requires unavailable capabilities",
                           {"missing_capabilities": missing, "analysis": analysis,
                            "providers": {c: [{"module": s.id, "status": s.status.value}
                                              for s in registry.providers(c)] for c in missing}})

    return check


def require_module(module: str) -> Callable[[Request], None]:
    """FastAPI dependency rejecting the request with 424 module_unavailable unless `module` is available (enabled,
    installed, compatible and its dependencies met). Authentication comes first (401 before 424).

    Usage: `APIRouter(..., dependencies=[Depends(require_module("reports"))])` gates every route of a module.
    """
    from argus.auth import CurrentPrincipal  # deferred: argus.auth imports argus.api.errors

    def check(request: Request, _principal: CurrentPrincipal) -> None:
        state = get_registry(request).states.get(module)
        if state is None or state.status.value != "available":
            raise ApiError(424, "module_unavailable", f"the {module} module is not available",
                           {"module": module, "status": state.status.value if state else "absent"})

    return check
