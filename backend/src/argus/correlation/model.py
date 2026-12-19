"""Historical correlation contracts (09A): site configuration and job-scoped results.

Results hold references, times, counts, key digests and configured text only; never record content.
Links state shared keys and temporal order ("preceded"), never that one event brought about another.
"""

import re
from typing import Literal

from pydantic import Field, NonNegativeFloat, NonNegativeInt, PositiveFloat, PositiveInt, model_validator

from argus.contracts import Contract, EventRef, Interval, UtcDatetime

Strength = Literal["shared_strong_key", "shared_resource", "same_subject_sequence"]
STRENGTH_RANK: dict[str, int] = {"shared_strong_key": 0, "shared_resource": 1, "same_subject_sequence": 2}


class KeyRule(Contract):
    """One reliable join key. `pattern` (full match) decides which values qualify, e.g. the form of a file hash or a
    GUID carried in the resource field; None accepts any non-null value of the column."""

    name: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    label: str = Field(min_length=1, max_length=60)  # shown in explanations, e.g. "file hash"
    column: Literal["resolved_subject", "device_ref", "resource"]
    strength: Strength
    pattern: str | None = Field(default=None, max_length=200)
    case_insensitive: bool

    @model_validator(mode="after")
    def _consistent(self) -> "KeyRule":
        if (self.strength == "same_subject_sequence") != (self.column == "resolved_subject"):
            raise ValueError("same_subject_sequence is the strength of the resolved_subject column only")
        if self.pattern is not None:
            re.compile(self.pattern)
        return self


class ContextRule(Contract):
    """An approved competing explanation (e.g. shared infrastructure, a scheduled task). Attached to a link only when
    the link shares `key_rule` with one of `values`, or both events have one of `actions`. Never generated."""

    kind: str = Field(min_length=1, max_length=60)
    note: str = Field(min_length=1, max_length=300)
    key_rule: str | None = None
    values: tuple[str, ...] = ()
    actions: tuple[str, ...] = ()


class CorrelationConfig(Contract):
    """Site configuration (P-007: no defaults; tests set explicit values)."""

    keys: tuple[KeyRule, ...] = Field(min_length=1)
    max_link_seconds: PositiveFloat  # largest time difference between two linked events
    max_uncertainty_seconds: NonNegativeFloat  # links whose timing uncertainty exceeds this are not made
    clock_skew_seconds: dict[str, NonNegativeFloat]  # per source; sources not listed are never linked
    copy_tolerance_seconds: NonNegativeFloat  # cross-source copy detection (identity.link_copies)
    max_before_seconds: PositiveInt
    max_after_seconds: PositiveInt
    max_events: PositiveInt  # events read per expansion, split evenly across the run's sources
    max_fan_out: PositiveInt  # links followed per event
    max_depth: PositiveInt  # link hops from the anchor
    max_co_occurrences: NonNegativeInt
    source_timeout_seconds: PositiveFloat
    context: tuple[ContextRule, ...] = ()

    @model_validator(mode="after")
    def _known_rules(self) -> "CorrelationConfig":
        names = [k.name for k in self.keys]
        if len(set(names)) != len(names):
            raise ValueError("key rule names must be unique")
        if any(c.key_rule is not None and c.key_rule not in names for c in self.context):
            raise ValueError("context rule names an unknown key rule")
        return self


def same_record(a: EventRef, b: EventRef) -> bool:
    """Same source and the same source event id or raw locator (a reference may carry only one of them)."""
    return a.source_id == b.source_id and (
        (a.source_event_id is not None and a.source_event_id == b.source_event_id)
        or (a.raw_locator is not None and a.raw_locator == b.raw_locator))


class Observation(Contract):
    """One observed fact: a record and its probable cross-source copies, counted once."""

    obs_id: str
    refs: tuple[EventRef, ...]
    source_ids: tuple[str, ...]
    lineages: tuple[str, ...]  # independent source lineages behind it (copies join theirs)
    at: UtcDatetime  # earliest timestamp among the copies
    precision_seconds: float  # coarsest timestamp precision among the copies
    subject_id: str | None  # resolved approved subject, None when unresolved


class SharedKey(Contract):
    rule: str
    label: str
    strength: Strength
    key_digest: str  # keyed per run (links.run_key); the key value itself is never repeated


class CompetingExplanation(Contract):
    kind: str
    note: str
    basis: str


class Link(Contract):
    link_id: str
    earlier: str  # obs_id
    later: str
    order: Literal["preceded", "indeterminate"]  # indeterminate: the difference is within the uncertainty
    strength: Strength
    keys: tuple[SharedKey, ...]
    delta_seconds: float
    precision_seconds: float  # both events' timestamp precision
    skew_seconds: float  # both sources' configured clock skew
    window: Literal["within", "within_uncertainty"]
    independent: bool  # no shared source lineage
    competing: tuple[CompetingExplanation, ...] = ()
    explanation: str


class CoOccurrence(Contract):
    """Context only: close in time with no shared key. Not a link and not evidence of any relation."""

    earlier: str
    later: str
    delta_seconds: float
    note: str


class Anchor(Contract):
    kind: Literal["event", "candidate", "finding", "change_point"]  # change_point: 09B drill (subject, change day)
    id: str | None = None
    subject_id: str | None = None
    period: Interval
    refs: tuple[EventRef, ...] = ()


class Chain(Contract):
    chain_id: str
    observations: tuple[Observation, ...]  # temporal order
    links: tuple[Link, ...]
    anchored: tuple[str, ...]  # anchor observations in this chain
    span: Interval
    independent_lineages: int


class SourceRead(Contract):
    source_id: str
    state: Literal["complete", "truncated", "unavailable"]
    reason: str | None = None
    rows: int = 0
    withheld: int = 0  # rows outside the frozen scope, dropped


class Counts(Contract):
    rows: int
    duplicates_removed: int  # exact replays within a source
    copies_collapsed: int  # cross-source copies merged into one observation
    observations: int
    links: int  # all links in the window
    links_followed: int
    chains: int
    unlinked_skew_unset: int  # key-sharing observations not linked: a source has no configured clock skew
    unlinked_uncertain: int  # key-sharing observations left unlinked: timing uncertainty above the maximum


class Truncation(Contract):
    retrieval: bool
    fan_out: bool
    depth: bool
    co_occurrence: bool


STATEMENT = ("Links record shared identity or resource keys and temporal order only. Closeness in time does not "
             "show that one event led to another; competing explanations listed come from site configuration.")


class Correlation(Contract):
    anchor: Anchor
    window: Interval  # searched, inside the run's frozen interval
    window_clipped: bool  # the requested window reached outside the run interval and was cut, never widened
    counts: Counts
    chains: tuple[Chain, ...]
    co_occurrences: tuple[CoOccurrence, ...] | None = None  # None: not requested
    truncation: Truncation
    sources: tuple[SourceRead, ...] = ()
    unconfigured_sources: tuple[str, ...] = ()  # no clock skew configured: their events are never linked
    statement: str = STATEMENT
    computed_at: UtcDatetime | None = None
