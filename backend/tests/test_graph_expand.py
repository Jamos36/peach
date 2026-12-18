"""14A neighborhoods: neighbor, node and depth caps reported as truncation, node-kind filters, shared context kept
beside the nodes, and a table with exactly the graph's nodes and edges. Structural fixtures only."""

import pytest
from test_graph_build import config, ev, graph

from argus.correlation.model import SourceRead
from argus.graph import SHARED_LABEL, neighborhood


def star(n: int):
    """subj-a on dev-1 with resources res-0..res-(n-1); res-0 also used by subj-b."""
    rows = [ev(i, "subj-a", 1 + i % 3, "dev-1", f"res-{i}") for i in range(n)]
    return rows + [ev(100, "subj-b", 2, None, "res-0")]


def test_fan_out_cap_is_reported():
    cfg = config(max_neighbors=3)
    g = graph(star(6), cfg)
    v = neighborhood(g, cfg, "acct:subj-a", depth=1)
    assert len(v.edges) == 3 and len(v.nodes) == 4
    assert v.truncation.neighbors_omitted == 4  # 7 neighbors of subj-a (dev-1 and 6 resources), 3 followed
    assert v.truncation.nodes_omitted == 0 and v.truncation.retrieval is False
    assert v.truncation.depth_limited >= 1  # dev-1 has resources not returned


def test_node_cap_and_depth_are_reported():
    cfg = config(max_nodes=3)
    v = neighborhood(graph(star(4), cfg), cfg, "acct:subj-a", depth=2)
    assert len(v.nodes) == 3 and v.truncation.nodes_omitted > 0
    with pytest.raises(ValueError):
        neighborhood(graph(star(1)), config(), "acct:subj-a", depth=4)  # beyond max_depth


def test_kinds_filter_and_seeds_without_anchor():
    cfg = config()
    g = graph(star(2), cfg)
    v = neighborhood(g, cfg, "acct:subj-a", depth=1, kinds={"device"})
    assert {n.kind for n in v.nodes} == {"account", "device"}
    v = neighborhood(g, cfg, None, depth=0)
    assert [n.node_id for n in v.nodes] == ["acct:subj-a", "acct:subj-b"] and v.edges == ()


def test_shared_context_travels_with_the_nodes_and_never_an_account_edge():
    cfg = config()
    v = neighborhood(graph(star(2), cfg), cfg, "acct:subj-a", depth=2)
    (s,) = v.shared_infrastructure
    assert s.kind == "resource" and s.accounts == ("acct:subj-a", "acct:subj-b") and s.label == SHARED_LABEL
    assert "acct:subj-b" in {n.node_id for n in v.nodes}  # reached through the resource only
    assert not [e for e in v.edges if e.source.startswith("acct:") and e.target.startswith("acct:")]


def test_table_has_the_same_rows_as_the_graph():
    cfg = config(max_neighbors=2)
    g = graph(star(5), cfg)
    v = neighborhood(g, cfg, "acct:subj-a", depth=3)
    assert len(v.table.nodes) == len(v.nodes) and len(v.table.edges) == len(v.edges)
    assert [r.edge_id for r in v.table.edges] == [e.edge_id for e in v.edges]
    assert all(r.start == e.period.start and r.basis == e.basis for r, e in zip(v.table.edges, v.edges, strict=True))


def test_retrieval_truncation_is_reported():
    cfg = config()
    g = graph(star(1), cfg, sources=(SourceRead(source_id="src-1", state="truncated", rows=1),))
    assert neighborhood(g, cfg, "acct:subj-a", depth=1).truncation.retrieval is True
