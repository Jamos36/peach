"""Analyst-retained finding. Severity, evidence confidence and novelty are separate; there is no person score."""

from enum import StrEnum
from typing import Literal

from pydantic import Field, PositiveInt

from .common import Contract, Interval, UtcDatetime
from .event import EventRef


class Level(StrEnum):
    low = "low"
    medium = "medium"
    high = "high"


class Claim(Contract):
    text: str
    kind: Literal["observed", "hypothesis", "analyst_note"] = "observed"
    event_refs: tuple[EventRef, ...] = ()


class Comparison(Contract):
    method: str
    baseline: Interval | None = None
    comparator: Interval | None = None
    description: str | None = None


class FrameworkMapping(Contract):
    framework: Literal["attack", "atlas"]
    technique_id: str
    catalog_version: str
    catalog_sha256: str | None = None  # exact framework snapshot the mapping was made against
    analyst_decision: Literal["pending", "accepted", "rejected"] = "pending"


class Disposition(Contract):
    state: Literal["pending", "confirmed", "rejected", "needs_context", "benign_explained"] = "pending"
    analyst: str | None = None
    decided_at: UtcDatetime | None = None
    reason: str | None = None


class ModelProvenance(Contract):
    provider: str
    model: str
    route: str | None = None
    prompt_version: str | None = None
    produced_at: UtcDatetime


class Finding(Contract):
    finding_id: str
    version: PositiveInt
    run_id: str
    subject_ref: str | None = None
    period: Interval
    claims: tuple[Claim, ...] = ()
    event_refs: tuple[EventRef, ...] = Field(min_length=1)
    comparison: Comparison | None = None
    uncertainty: str
    contrary_evidence: tuple[Claim, ...] = ()
    missing_evidence: tuple[str, ...] = ()
    framework_mappings: tuple[FrameworkMapping, ...] = ()
    disposition: Disposition = Disposition()
    model_provenance: ModelProvenance | None = None
    severity: Level | None = None
    evidence_confidence: Level | None = None
    novelty: Level | None = None
