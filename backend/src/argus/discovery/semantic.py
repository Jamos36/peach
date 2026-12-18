"""Optional semantic retrieval (08B): interface, availability and a job-scoped in-memory index.

Semantic retrieval needs an approved embedding route (07A task `discovery.embedding`, approved for the
`event_fields` data class). Most sites have none: the stage then reports `unavailable` with the machine code and
every other stage works without it. ARGUS has no embedding client yet (07A routes chat models only), so even with a
route the stage reports `embedding_client_not_implemented` rather than pretending to run.

The index (`JobIndex`) lives in the job's process memory only: bounded, never written to disk, refuses pickling,
and is cleared by `close()` (use it as a context manager inside the job, which ends with the job's scratch). There
is no permanent vector index (AGENTS.md). Similarity is cosine in pure Python over the bounded set.
"""

import math
import sqlite3
from collections.abc import Sequence
from typing import Literal, Protocol, Self

from argus.contracts import Contract, EventRef
from argus.inference.errors import ModelRouteUnavailable
from argus.inference.routing import load_providers, resolve_routes

EMBEDDING_TASK = "discovery.embedding"
DATA_CLASS = "event_fields"


class SemanticAvailability(Contract):
    state: Literal["available", "unavailable"]
    reason: str | None = None  # machine code when unavailable


class Embedder(Protocol):
    async def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


def availability(conn: sqlite3.Connection, embedder: Embedder | None = None) -> SemanticAvailability:
    """Whether semantic retrieval can run: an approved route for EMBEDDING_TASK whose provider is approved for
    event fields, and an embedding client for it."""
    try:
        route = resolve_routes(EMBEDDING_TASK, load_providers(conn))[0]
    except ModelRouteUnavailable as e:
        return SemanticAvailability(state="unavailable", reason=e.code)
    if DATA_CLASS not in route.provider.allowed_data_classes:
        return SemanticAvailability(state="unavailable", reason="data_class_not_allowed")
    if embedder is None:
        return SemanticAvailability(state="unavailable", reason="embedding_client_not_implemented")
    return SemanticAvailability(state="available")


class IndexFull(Exception):
    code = "semantic_index_full"


class JobIndex:
    """Bounded in-memory vectors keyed by event reference, for one job. Never persisted."""

    def __init__(self, job_id: str, max_items: int):
        if max_items <= 0:
            raise ValueError("max_items must be positive")
        self.job_id, self.max_items = job_id, max_items
        self._items: list[tuple[EventRef, tuple[float, ...], float]] = []
        self.closed = False

    def __len__(self) -> int:
        return len(self._items)

    def __reduce__(self):
        raise TypeError("the semantic index is job-scoped memory and cannot be serialized")

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def add(self, ref: EventRef, vector: Sequence[float]) -> None:
        if self.closed:
            raise RuntimeError("index closed")
        if len(self._items) >= self.max_items:
            raise IndexFull
        v = tuple(float(x) for x in vector)
        self._items.append((ref, v, math.sqrt(sum(x * x for x in v))))

    def search(self, vector: Sequence[float], k: int) -> list[tuple[EventRef, float]]:
        if self.closed:
            raise RuntimeError("index closed")
        q = tuple(float(x) for x in vector)
        qn = math.sqrt(sum(x * x for x in q))
        scored = [(ref, sum(a * b for a, b in zip(q, v, strict=True)) / (qn * n)) for ref, v, n in self._items
                  if qn and n]
        return sorted(scored, key=lambda t: -t[1])[:k]

    def close(self) -> None:
        self._items.clear()
        self.closed = True
