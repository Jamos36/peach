"""Relationship analysis (14A): a case-scoped graph of one run, built in memory on demand and never stored.

    frame = resolve_events(events, namespaces, directory, plan.subject_ids, cfg)   # live scoped reads
    graph = build(frame, cfg, subjects=plan.subject_ids, interval=plan.interval, salt=run_key(settings, run_id, "graph"),
                  derived_from=..., review=stored 12A AIReview | None, correlations=stored 09A summaries)
    view = neighborhood(graph, cfg, anchor, depth, kinds)   # bounded; nodes, edges, shared context, table, truncation

Nodes: accounts and delegated agents (run subjects only), devices, resources, models, observations (09A).
Edges: time-bounded, with sources, lineages, sampled event references and a confidence basis. Rules:
- Shared infrastructure never establishes collaboration: devices and resources used by several identities are
  labelled shared (or sequential) and no account-account edge is derived from them; ownership is never resolved.
- Accounts are joined only by records of a site-configured direct-interaction kind (none by default).
- Identities outside the run never become nodes or labels; they are counted on the node they touch.
"""

from .build import build, resolve_events
from .expand import neighborhood, table
from .model import (
    NODE_KINDS,
    SHARED_LABEL,
    STATEMENT,
    Edge,
    EdgeRow,
    Graph,
    GraphConfig,
    Inputs,
    InteractionRule,
    Neighborhood,
    Node,
    NodeRow,
    SharedInfrastructure,
    Table,
    Truncation,
)

__all__ = [
    "NODE_KINDS", "SHARED_LABEL", "STATEMENT", "Edge", "EdgeRow", "Graph", "GraphConfig", "Inputs", "InteractionRule",
    "Neighborhood", "Node", "NodeRow", "SharedInfrastructure", "Table", "Truncation", "build", "neighborhood",
    "resolve_events", "table",
]
