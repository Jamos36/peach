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
"""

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
from .observe import STATES, EvidenceState, ObservationMapping, ObservationRule, SourceDeclaration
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

__all__ = [
    "STATES", "AIEvidence", "AIReview", "AISummary", "AigovMapping", "CatalogEntry", "DelegationRecord",
    "EvidenceProvenance", "EvidenceState", "GrantRecord", "ModelCatalog", "ModelRef", "ObservationMapping",
    "ObservationRule", "Observed", "ReviewCounts", "SourceDeclaration", "load_catalog", "load_delegations",
    "load_grants", "review",
]
