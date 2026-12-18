"""AI governance evidence (12A), job-scoped: nothing here persists per-person data, scores or labels anything.

Reference data (approved row mappings, like the identity directory):
    load_catalog(rows, AigovMapping(record="catalog"), version) -> ModelCatalog
    load_grants(rows, AigovMapping(record="grant")), load_delegations(rows, AigovMapping(record="delegation"))
Observation mapping: ObservationMapping(sources=SourceDeclaration..., rules=ObservationRule...) says which sources
are repository / file / process / gateway / agent_session records and which rows count.
Review:
    review(resolved_frame, catalog, mapping, interval, coverage, grants=, directory=, delegations=, subjects=)
    -> AIReview(evidence: AIEvidence..., summaries: AISummary per subject x model with the five states
       authorized / transferred / present / executed / remotely_invoked each observed / not_observed / unknown)
12C (context beside the evidence; never changes a state):
    agent_activity(resolved_frame, mapping, interval, delegations) -> AgentActivity (ToolRule matches per identity)
    provenance_changes(snapshots, catalog_ids), exception_status(...), ai_timeline(review, subject, model)
"""

from .activity import AgentActivity, AgentRollup, ToolActivity, agent_activity
from .catalog import (
    AigovMapping,
    CatalogEntry,
    DelegationRecord,
    GrantRecord,
    ModelCatalog,
    load_catalog,
    load_delegations,
    load_grants,
)
from .history import (
    CatalogSnapshot,
    ExceptionState,
    ExceptionStatus,
    ProvenanceChange,
    catalog_digest,
    exception_status,
    overlaps,
    provenance_changes,
)
from .observe import STATES, EvidenceState, ObservationMapping, ObservationRule, SourceDeclaration, ToolRule
from .review import (
    AIEvidence,
    AIReview,
    AISummary,
    EvidenceProvenance,
    ModelRef,
    Observed,
    ReviewCounts,
    review,
)
from .timeline import AITimeline, ai_timeline

__all__ = [
    "STATES",
    "AIEvidence",
    "AIReview",
    "AISummary",
    "AITimeline",
    "AgentActivity",
    "AgentRollup",
    "AigovMapping",
    "CatalogEntry",
    "CatalogSnapshot",
    "DelegationRecord",
    "EvidenceProvenance",
    "EvidenceState",
    "ExceptionState",
    "ExceptionStatus",
    "GrantRecord",
    "ModelCatalog",
    "ModelRef",
    "ObservationMapping",
    "ObservationRule",
    "Observed",
    "ProvenanceChange",
    "ReviewCounts",
    "SourceDeclaration",
    "ToolActivity",
    "ToolRule",
    "agent_activity",
    "ai_timeline",
    "catalog_digest",
    "exception_status",
    "load_catalog",
    "load_delegations",
    "load_grants",
    "overlaps",
    "provenance_changes",
    "review",
]
