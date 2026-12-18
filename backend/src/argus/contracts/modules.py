from enum import StrEnum
from typing import Literal

from pydantic import Field

from .common import Contract


class ModuleManifest(Contract):
    """Declarative description of a module. `package` is the import path whose presence means installed."""

    id: str = Field(pattern=r"^[a-z][a-z0-9_-]*$")
    version: str
    kind: Literal["mandatory", "optional"]
    package: str
    description: str = ""
    provides: frozenset[str] = frozenset()
    requires: frozenset[str] = frozenset()
    contracts: dict[str, tuple[int, ...]] = Field(default_factory=dict)  # contract name -> supported schema versions
    ui_routes: tuple[str, ...] = ()
    analyses: tuple[str, ...] = ()  # analyses unavailable when this module is not available
    # "module:callable" run when installed and enabled; returns (ok, reason) or (ok, reason, capabilities it
    # cannot provide). Catches packages that are found but unusable, e.g. a driver missing its system library.
    probe: str | None = Field(default=None, pattern=r"^[A-Za-z_][\w.]*:[A-Za-z_]\w*$")


class ModuleStatus(StrEnum):
    available = "available"
    disabled = "disabled"
    absent = "absent"
    incompatible = "incompatible"
    dependency_missing = "dependency_missing"


class ModuleState(Contract):
    id: str
    version: str
    kind: Literal["mandatory", "optional"]
    status: ModuleStatus
    ui_visible: bool
    ui_routes: tuple[str, ...]
    analyses: tuple[str, ...]
    provides: tuple[str, ...]
    requires: tuple[str, ...]
    missing_capabilities: tuple[str, ...] = ()
    negotiated: dict[str, int] = Field(default_factory=dict)
    reason: str | None = None


class ModulesResponse(Contract):
    modules: tuple[ModuleState, ...]
    hidden_ui_routes: tuple[str, ...]
    unavailable_analyses: tuple[str, ...]


class CapabilitiesResponse(Contract):
    available: tuple[str, ...]
    unavailable: dict[str, tuple[str, ...]]  # capability -> modules that would provide it
