"""Shared contract primitives: UTC timestamps, half-open intervals, canonical hashing."""

import hashlib
import json
from datetime import UTC, datetime
from typing import Annotated, Any

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, NonNegativeInt, model_validator

# Contract schema versions (integer majors). Bump on breaking change; modules declare what they support.
CONTRACT_VERSIONS: dict[str, int] = {
    "run_plan": 1,
    "source_adapter": 1,
    "normalized_event": 1,
    "coverage": 1,
    "finding": 1,
    "job_lifecycle": 1,
    "durable_state": 1,
    "module_manifest": 1,
}

UtcDatetime = Annotated[AwareDatetime, AfterValidator(lambda v: v.astimezone(UTC))]
"""Timezone-aware datetime normalized to UTC. Naive datetimes are rejected."""

Count = NonNegativeInt | None
"""A record count. None means unknown, never zero."""


class Contract(BaseModel):
    """Base for all contracts: immutable, no unknown fields."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class Interval(Contract):
    """UTC half-open interval [start, end)."""

    start: UtcDatetime
    end: UtcDatetime

    @model_validator(mode="after")
    def _ordered(self) -> "Interval":
        if self.start >= self.end:
            raise ValueError("interval start must be before end")
        return self

    def contains(self, ts: datetime) -> bool:
        return self.start <= ts < self.end


class Notice(Contract):
    """Structured warning. Message must describe the condition, never carry record content."""

    code: str
    message: str


def config_hash(data: Any) -> str:
    """SHA-256 over canonical JSON (sorted keys, compact separators)."""
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()
