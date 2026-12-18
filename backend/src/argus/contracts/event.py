from enum import StrEnum
from typing import Literal

from pydantic import Field

from .common import CONTRACT_VERSIONS, Contract, UtcDatetime


class Precision(StrEnum):
    day = "day"
    second = "second"
    millisecond = "millisecond"
    microsecond = "microsecond"
    nanosecond = "nanosecond"


class ProcessInfo(Contract):
    name: str | None = None
    pid: int | None = None
    parent_name: str | None = None
    parent_pid: int | None = None
    command_line: str | None = None  # inert text; never executed or rendered
    command_line_truncated: bool | None = None


class Provenance(Contract):
    adapter: str
    adapter_version: str
    retrieved_at: UtcDatetime
    snapshot_ref: str | None = None


class NormalizedEvent(Contract):
    """One source record mapped to the common shape. Nulls are preserved; content is processed ephemerally."""

    source_id: str
    tenant: str | None = None
    source_event_id: str | None = None
    timestamp: UtcDatetime
    original_offset_minutes: int | None = None
    timestamp_precision: Precision
    subject_ref: str | None = None
    device_ref: str | None = None
    action: str | None = None
    resource: str | None = None
    outcome: str | None = None
    process: ProcessInfo | None = None
    schema_version: Literal[1] = Field(default=CONTRACT_VERSIONS["normalized_event"])
    mapping_version: str
    provenance: Provenance
    raw_locator: str | None = None


class EventRef(Contract):
    """Minimal pointer back to a source record (what findings and evidence lookups carry)."""

    source_id: str
    source_event_id: str | None = None
    raw_locator: str | None = None
