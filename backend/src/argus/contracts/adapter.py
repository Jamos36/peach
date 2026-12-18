"""Source adapter contract. Every connector implements SourceAdapter with these request/response types."""

from collections.abc import AsyncIterator
from enum import StrEnum
from typing import Literal, Protocol, runtime_checkable

from pydantic import Field, PositiveInt

from .common import Contract, Count, Interval, Notice, UtcDatetime
from .coverage import CoverageRecord
from .event import EventRef, NormalizedEvent
from .run_plan import Budgets


class SourceCapabilities(Contract):
    source_id: str
    adapter: str
    contract_version: int
    aggregate: bool
    stream: bool
    evidence_lookup: bool
    cancel: bool
    snapshot_pagination: bool = False
    fields: tuple[str, ...] = ()
    max_page_size: PositiveInt | None = None
    retention_start: UtcDatetime | None = None


class HealthStatus(StrEnum):
    ok = "ok"
    degraded = "degraded"
    unavailable = "unavailable"
    unauthorized = "unauthorized"


class SourceHealth(Contract):
    source_id: str
    status: HealthStatus
    checked_at: UtcDatetime
    last_success_at: UtcDatetime | None = None
    reason: str | None = None


class SourceRequest(Contract):
    """Scoped request. Adapters must not widen subject_refs, fields or interval."""

    run_id: str
    source_id: str
    subject_refs: tuple[str, ...] = Field(min_length=1)
    tenant: str | None = None
    fields: tuple[str, ...]
    interval: Interval
    budget: Budgets = Budgets()
    order_by: tuple[str, ...] = Field(default=("timestamp", "source_event_id"), min_length=1)
    cursor: str | None = None
    page_size: PositiveInt | None = None


class AggregateRequest(SourceRequest):
    group_by: tuple[str, ...] = ("subject_ref",)
    bucket: Literal["hour", "day"] = "day"


class Estimate(Contract):
    source_id: str
    rows: Count = None
    transfer_bytes: Count = None
    queries: Count = None
    basis: str  # how the estimate was measured, e.g. "native count", "unavailable"
    warnings: tuple[Notice, ...] = ()


class AggregateBucket(Contract):
    key: tuple[tuple[str, str | None], ...]  # (group field, value) pairs
    interval: Interval
    count: Count


class AggregateResult(Contract):
    buckets: tuple[AggregateBucket, ...]
    coverage: tuple[CoverageRecord, ...]
    truncated: bool
    warnings: tuple[Notice, ...] = ()


class PageCounts(Contract):
    returned: int = Field(ge=0)
    matched_total: Count = None  # native total when the source reports one
    rejected: Count = None  # malformed or unmappable records on this page


class Page(Contract):
    events: tuple[NormalizedEvent, ...]
    counts: PageCounts
    coverage: tuple[CoverageRecord, ...]
    truncated: bool
    warnings: tuple[Notice, ...] = ()
    next_cursor: str | None = None
    resumable: bool
    cursor_expires_at: UtcDatetime | None = None


class EvidenceStatus(StrEnum):
    found = "found"
    expired = "expired"
    unauthorized = "unauthorized"
    not_found = "not_found"
    unavailable = "unavailable"


class EvidenceResult(Contract):
    ref: EventRef
    status: EvidenceStatus
    event: NormalizedEvent | None = None
    reason: str | None = None


@runtime_checkable
class SourceAdapter(Protocol):
    def capabilities(self) -> SourceCapabilities: ...

    async def health(self) -> SourceHealth: ...

    async def estimate(self, request: SourceRequest) -> Estimate: ...

    async def aggregate(self, request: AggregateRequest) -> AggregateResult: ...

    def stream_pages(self, request: SourceRequest) -> AsyncIterator[Page]: ...

    async def evidence_lookup(self, ref: EventRef, request: SourceRequest) -> EvidenceResult: ...

    async def cancel(self, run_id: str) -> None: ...
