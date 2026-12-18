"""HTTP surface. Routers live in .routes (discovery), .access (setup, sessions, admin, cases, sources) and
.investigations; argus.app includes them. Not imported here so argus.auth can use .errors without a cycle."""

from .deps import get_registry, require_capabilities
from .errors import ApiError, install_error_handlers

__all__ = ["ApiError", "get_registry", "install_error_handlers", "require_capabilities"]
