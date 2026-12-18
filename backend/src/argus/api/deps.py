from collections.abc import Callable

from fastapi import Request

from argus.registry import ModuleRegistry

from .errors import ApiError


def get_registry(request: Request) -> ModuleRegistry:
    return request.app.state.registry


def require_capabilities(*capabilities: str, analysis: str) -> Callable[[Request], None]:
    """FastAPI dependency rejecting the request with 424 when any capability is unavailable.

    Usage: `@router.post(..., dependencies=[Depends(require_capabilities("source.file_export", analysis="..."))])`
    """

    def check(request: Request) -> None:
        registry = get_registry(request)
        missing = sorted(set(capabilities) - registry.capabilities)
        if missing:
            raise ApiError(424, "capability_unavailable", f"analysis '{analysis}' requires unavailable capabilities",
                           {"missing_capabilities": missing, "analysis": analysis,
                            "providers": {c: [{"module": s.id, "status": s.status.value}
                                              for s in registry.providers(c)] for c in missing}})

    return check
