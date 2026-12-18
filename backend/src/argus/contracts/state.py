"""Durable-state records. Metadata and references only: no secrets, no event payloads."""

from pydantic import Field

from .common import Contract, Interval, UtcDatetime
from .event import EventRef
from .jobs import JobState


class ConfigRef(Contract):
    kind: str
    name: str
    version: str
    config_hash: str


class Checkpoint(Contract):
    """A completed window committed atomically; expires with the job's temporary data."""

    job_id: str
    source_id: str
    window: Interval
    cursor: str | None = None
    committed_at: UtcDatetime
    expires_at: UtcDatetime | None = None


class JobRecord(Contract):
    job_id: str
    run_id: str
    plan_hash: str
    state: JobState
    attempt: int = Field(default=1, ge=1)
    created_at: UtcDatetime
    updated_at: UtcDatetime
    reason: str | None = None


class AuditRecord(Contract):
    at: UtcDatetime
    actor: str
    action: str
    target_ref: str
    outcome: str


class RetainedEvidence(Contract):
    """Explicitly preserved evidence reference with integrity metadata."""

    ref: EventRef
    retained_by: str
    reason: str
    retained_at: UtcDatetime
    expires_at: UtcDatetime | None = None
    sha256: str | None = None
