"""Module discovery, contract-version negotiation and dependency checks."""

import importlib
import importlib.util
from collections.abc import Callable, Iterable
from typing import NamedTuple

from argus.contracts import CONTRACT_VERSIONS, ModuleManifest, ModuleState, ModuleStatus
from argus.settings import Settings

from .manifests import MANIFESTS

# Versions this build of core can speak, per contract. Widen when a contract keeps backward compatibility.
SUPPORTED_CONTRACTS: dict[str, frozenset[int]] = {k: frozenset({v}) for k, v in CONTRACT_VERSIONS.items()}


def package_installed(manifest: ModuleManifest) -> bool:
    try:
        return importlib.util.find_spec(manifest.package) is not None
    except ModuleNotFoundError:
        return False


class Probe(NamedTuple):
    ok: bool
    reason: str | None = None
    unavailable: frozenset[str] = frozenset()  # provided capabilities that cannot work here


def run_probe(manifest: ModuleManifest) -> Probe:
    """Run the manifest's availability probe; a probe that cannot be imported or raises makes the module absent."""
    if not manifest.probe:
        return Probe(True)
    module, _, attr = manifest.probe.partition(":")
    try:
        result = getattr(importlib.import_module(module), attr)()
    except Exception as e:  # noqa: BLE001 - any failure while probing means unusable, never a crash at startup
        return Probe(False, f"availability probe failed: {type(e).__name__}")
    return Probe(*result[:2], frozenset(result[2]) if len(result) > 2 else frozenset())


def negotiate(manifest: ModuleManifest) -> dict[str, int] | str:
    """Highest common version per contract, or a reason string when any contract has none."""
    agreed = {}
    for name, versions in manifest.contracts.items():
        common = SUPPORTED_CONTRACTS.get(name, frozenset()) & set(versions)
        if not common:
            return f"no common version for contract {name!r}"
        agreed[name] = max(common)
    return agreed


class ModuleRegistry:
    def __init__(self, manifests: dict[str, ModuleManifest], states: dict[str, ModuleState]):
        self.manifests = manifests
        self.states = states
        self.capabilities = frozenset(
            c for s in states.values() if s.status is ModuleStatus.available for c in s.provides)

    @classmethod
    def resolve(cls, manifests: Iterable[ModuleManifest] = MANIFESTS, settings: Settings | None = None,
                is_installed: Callable[[ModuleManifest], bool] = package_installed,
                probe: Callable[[ModuleManifest], Probe] = run_probe) -> "ModuleRegistry":
        settings = settings or Settings()
        by_id: dict[str, ModuleManifest] = {}
        for m in manifests:
            if m.id in by_id:
                raise ValueError(f"duplicate module id {m.id!r}")
            by_id[m.id] = m
        if unknown := settings.enabled_modules - by_id.keys():
            raise ValueError(f"unknown modules enabled: {sorted(unknown)}")

        status: dict[str, tuple[ModuleStatus, str | None]] = {}
        negotiated: dict[str, dict[str, int]] = {}
        provides = {m.id: m.provides for m in by_id.values()}
        for m in by_id.values():
            agreed = negotiate(m)
            if not is_installed(m):
                status[m.id] = (ModuleStatus.absent, "implementation not installed")
            elif m.kind == "optional" and m.id not in settings.enabled_modules:
                status[m.id] = (ModuleStatus.disabled, "not enabled in settings")
            elif isinstance(agreed, str):
                status[m.id] = (ModuleStatus.incompatible, agreed)
            elif not (p := probe(m)).ok:
                status[m.id] = (ModuleStatus.absent, p.reason or "availability probe failed")
            else:
                status[m.id] = (ModuleStatus.available, p.reason)
                negotiated[m.id] = agreed
                provides[m.id] = m.provides - p.unavailable

        # Dependency check to a fixed point: losing one module can cascade to its dependants.
        missing: dict[str, tuple[str, ...]] = {}
        changed = True
        while changed:
            changed = False
            provided = {c for i, (s, _) in status.items() if s is ModuleStatus.available for c in provides[i]}
            for i, (s, _) in status.items():
                if s is ModuleStatus.available and (gap := by_id[i].requires - provided):
                    missing[i] = tuple(sorted(gap))
                    status[i] = (ModuleStatus.dependency_missing, "required capability unavailable")
                    changed = True

        states = {
            m.id: ModuleState(
                id=m.id, version=m.version, kind=m.kind, status=status[m.id][0],
                ui_visible=status[m.id][0] is ModuleStatus.available, ui_routes=m.ui_routes, analyses=m.analyses,
                provides=tuple(sorted(provides[m.id])), requires=tuple(sorted(m.requires)),
                missing_capabilities=missing.get(m.id, ()), negotiated=negotiated.get(m.id, {}),
                reason=status[m.id][1])
            for m in by_id.values()
        }
        return cls(by_id, states)

    def status(self, module_id: str) -> ModuleState:
        return self.states[module_id]

    def providers(self, capability: str) -> list[ModuleState]:
        return [self.states[i] for i, m in self.manifests.items() if capability in m.provides]


__all__ = ["MANIFESTS", "SUPPORTED_CONTRACTS", "ModuleRegistry", "ModuleStatus", "Probe", "negotiate",
           "package_installed", "run_probe"]
