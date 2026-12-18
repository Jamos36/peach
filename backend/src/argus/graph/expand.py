"""Bounded neighborhoods of the run graph (14A) and their tabular equivalent.

Breadth-first from the seeds, at most `max_neighbors` edges per node (largest record counts first, then edge id),
`max_nodes` nodes and the requested depth (at most `max_depth`). Everything left out is counted in Truncation.
"""

from collections import defaultdict
from collections.abc import Collection, Sequence

from .model import (
    Edge,
    EdgeRow,
    Graph,
    GraphConfig,
    Neighborhood,
    NodeKind,
    NodeRow,
    Table,
    Truncation,
)


def table(nodes: Sequence, edges: Sequence[Edge]) -> Table:
    """One row per node and per edge: the same content as the graph, for a table view."""
    labels = {n.node_id: n.label for n in nodes}
    return Table(
        nodes=tuple(NodeRow(node_id=n.node_id, kind=n.kind, label=n.label, first_seen=n.first_seen,
                            last_seen=n.last_seen, records=n.records, ownership=n.ownership,
                            other_identities=n.other_identities) for n in nodes),
        edges=tuple(EdgeRow(edge_id=e.edge_id, kind=e.kind, source=e.source, source_label=labels.get(e.source),
                            target=e.target, target_label=labels.get(e.target), start=e.period.start,
                            end=e.period.end, records=e.records, sources=",".join(e.source_ids),
                            lineages=len(e.lineages), basis=e.basis, ambiguous=e.ambiguous) for e in edges))


def neighborhood(graph: Graph, cfg: GraphConfig, anchor: str | None, depth: int,
                 kinds: Collection[NodeKind] | None = None) -> Neighborhood:
    """`anchor` must be a node of the graph (callers check); None seeds every run account and agent."""
    if not 0 <= depth <= cfg.max_depth:
        raise ValueError("depth outside 0..max_depth")
    by_id = {n.node_id: n for n in graph.nodes}
    adj: dict[str, list[tuple[Edge, str]]] = defaultdict(list)
    for e in graph.edges:
        adj[e.source].append((e, e.target))
        adj[e.target].append((e, e.source))
    for lst in adj.values():
        lst.sort(key=lambda p: (-(p[0].records or 0), p[0].edge_id))
    wanted = set(kinds) if kinds else None

    def follow(nid: str) -> list[tuple[Edge, str]]:
        return [(e, o) for e, o in adj[nid] if wanted is None or by_id[o].kind in wanted]

    seeds = [anchor] if anchor is not None else [n.node_id for n in graph.nodes if n.kind in ("account", "agent")]
    included = dict.fromkeys(seeds[:cfg.max_nodes])
    omitted = set(seeds[cfg.max_nodes:])
    edges: dict[str, Edge] = {}
    neighbors_omitted = 0
    frontier = list(included)
    for _ in range(depth):
        nxt = []
        for nid in frontier:
            cand = follow(nid)
            neighbors_omitted += max(len(cand) - cfg.max_neighbors, 0)
            for e, other in cand[:cfg.max_neighbors]:
                if other not in included:
                    if len(included) >= cfg.max_nodes:
                        omitted.add(other)
                        continue
                    included[other] = None
                    nxt.append(other)
                edges[e.edge_id] = e
        frontier = nxt
    depth_limited = sum(1 for nid in frontier if any(o not in included for _, o in follow(nid)))
    nodes = tuple(by_id[n] for n in included)
    kept = tuple(sorted(edges.values(), key=lambda e: e.edge_id))
    shared = tuple(s for s in graph.shared if s.node_id in included)
    retrieval = any(r.state != "complete" for r in graph.inputs.sources)
    return Neighborhood(
        anchor=anchor, depth=depth, kinds=tuple(sorted(wanted)) if wanted else None, nodes=nodes, edges=kept,
        shared_infrastructure=shared, inputs=graph.inputs, table=table(nodes, kept),
        truncation=Truncation(retrieval=retrieval, neighbors_omitted=neighbors_omitted,
                              nodes_omitted=len(omitted - set(included)), depth_limited=depth_limited))
