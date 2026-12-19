"""Historical correlation (09A): links between time-ordered observations by reliable identity and resource keys,
and context expansion before and after an anchor (event, discovery candidate or retained finding).

    result = correlate(frame, anchor, window, config, derived_from, salt=run_key(settings, run_id),
                       co_occurrence=False)                   # links.run_key: secret per-run digest key
    result.chains / result.counts / result.truncation          # Correlation (references and metadata only)

Rules: a link needs a shared configured key (strong key such as a file hash or GUID, resource, or same resolved
subject); closeness in time alone is never a link (co-occurrence is context, on request). Replays count once and
copies of one record merge into one observation; links state whether the two sides come from independent source
lineages. Sequence relations are temporal order only. Competing explanations come from configured context only.
Events are read live inside the frozen scope (retrieve) and never stored; summaries are job-scoped (store).
"""

from .expand import correlate, expand, seeds
from .links import Prepared, co_occurrences, link, prepare
from .model import (
    STATEMENT,
    Anchor,
    Chain,
    CompetingExplanation,
    ContextRule,
    CoOccurrence,
    Correlation,
    CorrelationConfig,
    Counts,
    KeyRule,
    Link,
    Observation,
    SharedKey,
    SourceRead,
    Truncation,
)

__all__ = [
    "STATEMENT", "Anchor", "Chain", "CoOccurrence", "CompetingExplanation", "ContextRule", "Correlation",
    "CorrelationConfig", "Counts", "KeyRule", "Link", "Observation", "Prepared", "SharedKey", "SourceRead",
    "Truncation", "co_occurrences", "correlate", "expand", "link", "prepare", "seeds",
]
