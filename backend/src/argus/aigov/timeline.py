"""12C AI activity timeline for one subject x model: the stored review's evidence in record-time order.

The stages transferred, present, executed and remotely invoked are listed in that order, each with the value the
review gave it and why. The timeline says which stage's records came first in time and nothing else: it never says
one step led to another. Stages without observed records stay explicit gaps (not observed where the sources were
examined in full, unknown otherwise).
"""

from collections.abc import Sequence
from typing import Literal

from argus.contracts import Contract, EventRef, Interval, UtcDatetime

from .observe import EvidenceState
from .review import AIEvidence, AIReview, IdentityKind, MatchBasis, ModelRef, StateValue

Stage = Literal["transferred", "present", "executed", "remotely_invoked"]
SEQUENCE: tuple[Stage, ...] = ("transferred", "present", "executed", "remotely_invoked")
OrderNote = Literal["listed_order", "differs_from_listed_order", "one_stage", "no_stage_observed"]
STATEMENT = ("Ordered by record time only. Records appearing earlier do not show that one step led to another; "
             "stages without records are gaps, not absence, unless marked not observed.")


class StageView(Contract):
    stage: Stage
    value: StateValue
    basis: str
    first_seen: UtcDatetime | None = None
    last_seen: UtcDatetime | None = None
    record_count: int | None = None  # rows read; None when no record was observed
    sources: tuple[str, ...] = ()


class TimelineEntry(Contract):
    stage: EvidenceState
    at: UtcDatetime
    until: UtcDatetime
    identity_kind: IdentityKind | None
    on_behalf_of: tuple[str, ...] = ()
    record_count: int | None
    source_id: str | None
    rule_id: str | None
    match_basis: MatchBasis
    device_ref: str | None = None
    runtime: str | None = None
    refs: tuple[EventRef, ...] = ()
    refs_truncated: bool = False


class GrantWindow(Contract):
    effective: Interval
    authority: str | None
    via_group: str | None = None


class Gap(Contract):
    stage: Stage
    value: Literal["not_observed", "unknown"]
    basis: str


class AITimeline(Contract):
    subject_id: str
    model: ModelRef
    interval: Interval
    authorized: StateValue
    authorized_basis: str
    grants: tuple[GrantWindow, ...]
    stages: tuple[StageView, ...]
    entries: tuple[TimelineEntry, ...]
    order: tuple[Stage, ...]  # observed stages by their earliest record time
    order_note: OrderNote
    gaps: tuple[Gap, ...]
    statement: str = STATEMENT


def _pair(review: AIReview, subject: str, model: ModelRef) -> list[AIEvidence]:
    return [e for e in review.evidence if e.subject_id == subject and e.model == model]


def ai_timeline(review: AIReview, subject: str, model: ModelRef) -> AITimeline | None:
    """None when the review has no summary for subject x model."""
    summary = next((s for s in review.summaries if s.subject_id == subject and s.model == model), None)
    if summary is None:
        return None
    items = _pair(review, subject, model)
    observed = [e for e in items if e.state != "authorized" and e.first_seen is not None]
    stages = []
    for st in SEQUENCE:
        mine = [e for e in observed if e.state == st]
        stages.append(StageView(
            stage=st, value=summary.states[st], basis=summary.basis[st],
            first_seen=min((e.first_seen for e in mine), default=None),
            last_seen=max((e.last_seen or e.first_seen for e in mine), default=None),
            record_count=sum(e.record_count or 0 for e in mine) if mine else None,
            sources=tuple(sorted({e.provenance.source_id for e in mine if e.provenance.source_id}))))
    seen = sorted((s for s in stages if s.first_seen is not None), key=lambda s: (s.first_seen, SEQUENCE.index(s.stage)))
    order = tuple(s.stage for s in seen)
    if not order:
        note: OrderNote = "no_stage_observed"
    elif len(order) == 1:
        note = "one_stage"
    else:
        note = "listed_order" if list(order) == sorted(order, key=SEQUENCE.index) else "differs_from_listed_order"
    entries = sorted((TimelineEntry(stage=e.state, at=e.first_seen, until=e.last_seen or e.first_seen,
                                    identity_kind=e.identity_kind, on_behalf_of=e.on_behalf_of,
                                    record_count=e.record_count, source_id=e.provenance.source_id,
                                    rule_id=e.provenance.rule_id, match_basis=e.match_basis, device_ref=e.device_ref,
                                    runtime=e.runtime, refs=e.provenance.refs,
                                    refs_truncated=e.provenance.refs_truncated) for e in observed),
                     key=lambda t: (t.at, SEQUENCE.index(t.stage) if t.stage in SEQUENCE else -1, t.source_id or ""))
    grants = tuple(sorted((GrantWindow(effective=e.effective, authority=e.provenance.authority,
                                       via_group=e.provenance.via_group)
                           for e in items if e.state == "authorized" and e.effective is not None),
                          key=lambda g: g.effective.start))
    gaps = tuple(Gap(stage=s.stage, value=s.value, basis=s.basis) for s in stages if s.value != "observed")
    return AITimeline(subject_id=subject, model=model, interval=review.interval,
                      authorized=summary.states["authorized"], authorized_basis=summary.basis["authorized"],
                      grants=grants, stages=tuple(stages), entries=tuple(entries), order=order, order_note=note,
                      gaps=gaps)


def refs_of(timeline: AITimeline) -> Sequence[EventRef]:
    return tuple(dict.fromkeys(r for e in timeline.entries for r in e.refs))
