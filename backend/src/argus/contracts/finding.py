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


class ClaimCount(Contract):
    """A count a claim states: events of one source (and optionally one subject) over [start, end)."""

    source_id: str
    start: UtcDatetime
    end: UtcDatetime
    subject: str | None = None
    events: int = Field(ge=0)


class Claim(Contract):
    text: str
    kind: Literal["observed", "hypothesis", "analyst_note"] = "observed"
    event_refs: tuple[EventRef, ...] = ()
    count: ClaimCount | None = None
    # 08C challenge / verification label. Never "verified" by default: unchecked until a challenge or an analyst
    # decides; unresolved claims stay visible with the machine reason; analyst_accepted is an override with a reason.
    verification: Literal["unchecked", "supported", "unresolved", "analyst_accepted"] = "unchecked"
    verification_reason: str | None = None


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
    # 13B: the evidence the mapping rests on and who decided it (fact ids of argus.frameworks.mapping).
    matched_facts: tuple[str, ...] = ()
    contrary_facts: tuple[str, ...] = ()
    source: Literal["rule", "model", "analyst"] | None = None
    rule_id: str | None = None  # local policy mapping id when source is "rule"
    edited_from: str | None = None  # the suggested ID the analyst replaced
    decided_by: str | None = None
    decided_at: UtcDatetime | None = None
    note: str | None = None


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
