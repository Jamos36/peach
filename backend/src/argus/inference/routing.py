"""Task routes and data-class checks (no network, no Pydantic AI import). Rules: see argus.inference.service."""

import logging
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from .config import ModelProvider
from .errors import DataClassNotAllowed, ModelRouteUnavailable

log = logging.getLogger("argus.inference")


@dataclass(frozen=True)
class Route:
    task: str
    provider: ModelProvider
    model_name: str
    role: Literal["primary", "fallback"]


def check_data_classes(provider: ModelProvider, data_classes: Iterable[str]) -> None:
    declared = frozenset(data_classes)
    if not declared:
        raise ValueError("an inference request must declare the data classes it contains")
    if disallowed := declared - set(provider.allowed_data_classes):
        raise DataClassNotAllowed(provider.id, disallowed)


def load_providers(conn: sqlite3.Connection) -> list[ModelProvider]:
    return [ModelProvider.model_validate_json(r[0])
            for r in conn.execute("SELECT config_json FROM model_providers ORDER BY id")]


def resolve_routes(task: str, providers: Iterable[ModelProvider]) -> tuple[Route, ...]:
    """Primary route, then the approved fallback if one is configured. Raises ModelRouteUnavailable."""
    providers = list(providers)
    primary = [Route(task, p, p.assignments[task], "primary") for p in providers if task in p.assignments]
    if not primary:
        raise ModelRouteUnavailable()
    if len(primary) > 1:
        raise ModelRouteUnavailable("route_ambiguous", "more than one provider is assigned to this task")
    fallback = [Route(task, p, p.fallback_for[task], "fallback") for p in providers
                if task in p.fallback_for and p.id != primary[0].provider.id]
    if len(fallback) > 1:  # an ambiguous fallback is no approved fallback
        log.warning("inference.fallback_ambiguous task=%s", task)
        fallback = []
    return (primary[0], *fallback)
