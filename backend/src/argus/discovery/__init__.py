"""AI discovery (08A): ranked candidate review periods, on-demand model review and analyst-selected findings.

    candidates = rank(job_id, deviations, change_points, config, derived_from=lineage)   # pure, explainable
    draft = await review(inference, scope, candidate, config)                             # 07B scoped session
    save_finding(conn, ...) / load_finding(conn, ...) / new_version(conn, ...)            # refs + metadata only

08B: coverage policies and per-stage accounting (coverage), bounded exploration of ordinary-looking periods
(exploration), sequence mining (sequences) and optional semantic retrieval (semantic; unavailable without an approved
embedding route).

08C: challenge and verification of kept findings (challenge): deterministic checks of counts, dates, sources and
citations, an independent model challenge, analyst decisions, rejection and bounded deeper context.

Candidates and model reviews are temporary: computed from job-scoped deviations and stored job-scoped
(expiring with the run's checkpoints). Only analyst-selected findings persist. Discovery never publishes:
`may_publish` is False for every discovery basis.
"""

from .candidates import Candidate, DiscoveryConfig, candidate_id, rank
from .policy import may_publish, publication_block

__all__ = ["Candidate", "DiscoveryConfig", "candidate_id", "may_publish", "publication_block", "rank"]
