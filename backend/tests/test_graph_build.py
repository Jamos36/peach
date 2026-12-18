"""14A graph construction: time-bounded edges with sources and confidence basis, shared infrastructure that never
joins accounts, ambiguous ownership kept, identities outside the run counted only, 12A states as distinct edges,
configured direct interactions, 09A observations. Structural fixtures only: opaque tokens, a handful of inline rows."""

import re
from datetime import timedelta

import pytest
import test_aigov_review as ai
from test_aigov_review import DIRECTORY, IV, PROV, T0
from test_correlation_links import HASH
from test_correlation_links import cfg as corr_cfg
from test_correlation_links import ev as corr_ev
from test_correlation_links import frame as corr_frame
from test_correlation_links import run as correlate_rows

from argus.aigov import DelegationRecord
from argus.contracts import NormalizedEvent
from argus.graph import SHARED_LABEL, GraphConfig, InteractionRule, build, resolve_events

SUBJECTS = ("subj-a", "subj-b")
TICK = timedelta(microseconds=1)


def config(**kw) -> GraphConfig:  # test values (P-007), not production policy
    base = {"max_events": 100, "source_timeout_seconds": 5, "max_neighbors": 10, "max_nodes": 50, "max_depth": 3,
            "max_refs": 2, "fold_device_case": True, "fold_resource_case": False}
    return GraphConfig(**{**base, **kw})


def ev(i, subject, h, device=None, resource=None, source="src-1", action="act-1"):
    return NormalizedEvent(source_id=source, timestamp=T0 + timedelta(hours=h), timestamp_precision="second",
                           subject_ref=subject, device_ref=device, action=action, resource=resource,
                           mapping_version="m-1", provenance=PROV, raw_locator=f"loc-{i}", source_event_id=f"eid-{i}")


def graph(events, cfg=None, namespaces=None, subjects=SUBJECTS, directory=None, **kw):
    cfg = cfg or config()
    ns = namespaces if namespaces is not None else {"src-1": None, "src-2": None}
    f = resolve_events(events, ns, directory, subjects, cfg)
    return build(f, cfg, subjects=subjects, interval=IV, salt="run-1", **kw)


def edges(g, kind):
    return [e for e in g.edges if e.kind == kind]


def node(g, kind, label):
    return next(n for n in g.nodes if n.kind == kind and n.label == label)


def test_every_edge_has_a_time_range_sources_and_basis():
    g = graph([ev(1, "subj-a", 1, "dev-1", "res-1"), ev(2, "subj-a", 3, "DEV-1", "res-1", source="src-2"),
               ev(3, "subj-a", 4, None, "res-1")], derived_from={"src-2": "src-1"})
    (used,) = edges(g, "used_on")
    assert used.source == "acct:subj-a" and used.target == node(g, "device", "dev-1").node_id  # case folded
    assert used.period.start == T0 + timedelta(hours=1) and used.period.end == T0 + timedelta(hours=3) + TICK
    assert used.source_ids == ("src-1", "src-2") and used.lineages == ("src-1",)  # src-2 ingests src-1
    assert used.basis == "direct_subject_reference" and used.records == 2 and used.ambiguous is False
    (acc,) = edges(g, "accessed")
    assert acc.records == 3 and len(acc.refs) == 2 and acc.refs_truncated is True  # max_refs
    (rod,) = edges(g, "resource_on_device")
    assert rod.basis == "same_record" and rod.records == 2
    for e in g.edges:
        assert e.period.start < e.period.end and e.basis and e.source_ids


def test_directory_basis_carries_authority_and_account_type():
    g = graph([ev(1, "u-a", 1, "dev-1"), ev(2, "u-g", 2, "dev-2")], namespaces={"src-1": "ns-1"},
              subjects=("subj-a", "subj-g"), directory=DIRECTORY)
    used = {e.source: e for e in edges(g, "used_on")}
    assert used["acct:subj-a"].basis == "directory_authority" and used["acct:subj-a"].authorities == ("auth-1",)
    assert node(g, "account", "subj-g").account_types == ("service",)


def test_shared_device_flags_shared_and_never_joins_the_accounts():
    g = graph([ev(1, "subj-a", 1, "dev-1"), ev(2, "subj-b", 2, "dev-1"), ev(3, "subj-a", 5, "dev-1")])
    dev = node(g, "device", "dev-1")
    assert dev.ownership == "shared" and dev.accounts == ("acct:subj-a", "acct:subj-b")
    assert all(e.ambiguous for e in edges(g, "used_on")) and len(edges(g, "used_on")) == 2
    accounts = {n.node_id for n in g.nodes if n.kind in ("account", "agent")}
    assert not [e for e in g.edges if e.source in accounts and e.target in accounts]
    (s,) = g.shared
    assert s.label == SHARED_LABEL == "shared infrastructure — not evidence of collaboration"
    assert s.overlap.start == T0 + timedelta(hours=2) and s.overlap.end == T0 + timedelta(hours=2) + TICK
    assert not re.search(r"collaborat(?!ion)|colleague|associate", g.model_dump_json())


def test_sequential_users_keep_both_and_no_owner_is_chosen():
    g = graph([ev(1, "subj-a", 1, "dev-1"), ev(2, "subj-b", 6, "dev-1")])
    dev = node(g, "device", "dev-1")
    assert dev.ownership == "sequential" and dev.accounts == ("acct:subj-a", "acct:subj-b")
    assert g.shared[0].overlap is None and all(e.ambiguous for e in edges(g, "used_on"))
    assert "owner" not in {k for e in g.edges for k in e.model_dump()}


def test_identities_outside_the_run_are_counted_never_named():
    # u-z resolves to subj-z (not a run subject); u-q is unknown to the directory
    from argus.identity import AliasRecord, Directory
    d = Directory([*DIRECTORY.aliases, AliasRecord(subject_id="subj-z", alias="u-z", namespace="ns-1",
                                                   effective_from=T0 - timedelta(days=1), authority="auth-1")])
    g = graph([ev(1, "u-a", 1, "dev-1"), ev(2, "u-z", 2, "dev-1"), ev(3, "u-q", 2, "dev-1"),
               ev(4, "u-z", 3, "dev-1")], namespaces={"src-1": "ns-1"}, directory=d)
    dev = node(g, "device", "dev-1")
    assert dev.ownership == "shared" and dev.accounts == ("acct:subj-a",)
    assert dev.other_identities == 2 and dev.unattributed_records == 3
    text = g.model_dump_json()
    assert "subj-z" not in text and "u-z" not in text and "u-q" not in text
    assert {n.label for n in g.nodes if n.kind == "account"} == {"subj-a"}


def test_accounts_are_joined_only_by_configured_direct_interaction():
    rows = [ev(1, "subj-a", 1, resource="subj-b", action="msg-sent"), ev(2, "subj-a", 2, resource="subj-x",
                                                                         action="msg-sent")]
    assert not edges(graph(rows), "interacted")  # none configured: just a resource
    cfg = config(interactions=(InteractionRule(source_id="src-1", actions=("msg-sent",), note="message sent"),))
    g = graph(rows, cfg)
    (e,) = edges(g, "interacted")
    assert (e.source, e.target, e.basis) == ("acct:subj-a", "acct:subj-b", "configured_direct_interaction")
    assert e.note == "message sent" and g.other_interactions == 1
    assert "subj-x" not in g.model_dump_json() and not edges(g, "accessed")  # counterparts are not resources


def test_aigov_states_are_distinct_edges_and_delegation_is_acted_for():
    deleg = [DelegationRecord(agent_subject_id="subj-g", principal_subject_id="subj-a", effective_from=T0,
                              authority="auth-d")]
    review = ai.run(ai.frame(ai.ev("src-repo", "sha-1", action="pull"),
                             ai.ev("src-file", "model-x@v1", h=2, action="file-seen"),
                             ai.ev("src-agent", "route-1", subject="u-g", h=3)), delegations=deleg)
    g = graph([], subjects=("subj-a", "subj-g"), review=review)
    model = node(g, "model", "cat-x1")
    states = {(e.kind, e.basis) for e in g.edges if e.target == model.node_id}
    assert {("transferred", "strong_key"), ("present", "weak_name_match")} <= states
    agent = node(g, "agent", "subj-g")
    assert agent.node_id == "agent:subj-g"
    (af,) = edges(g, "acted_for")
    assert (af.source, af.target, af.basis) == ("agent:subj-g", "acct:subj-a", "delegation_authority")
    assert {e.kind for e in g.edges if e.source == "agent:subj-g"} == {"remotely_invoked", "acted_for"}
    for e in g.edges:
        assert e.period.start < e.period.end


def test_correlation_observations_and_links_join_by_reference():
    rows = corr_frame(corr_ev(1, "src-1", 0, "hash-0000abcd", subject="subj-a"),
                      corr_ev(2, "src-1", 60, "hash-0000abcd", subject="subj-a"))
    result = correlate_rows(rows, config=corr_cfg(keys=(HASH,), clock_skew_seconds={"src-1": 0}))
    events = [NormalizedEvent(source_id="src-1", timestamp=r["ts_utc"], timestamp_precision="second",
                              subject_ref="subj-a", device_ref="dev-1", resource=r["resource"], mapping_version="1",
                              provenance=PROV, raw_locator=r["raw_locator"], source_event_id=r["source_event_id"])
              for r in rows.iter_rows(named=True)]
    g = graph(events, correlations=[result, result])
    obs = [n for n in g.nodes if n.kind == "observation"]
    assert len(obs) == 2 and g.inputs.correlation_summaries == 2
    (lk,) = edges(g, "linked")
    assert lk.basis == "strong_key" and lk.records is None and "sources independent: no" in lk.note
    assert len(edges(g, "recorded_for")) == 2 and all(e.records == 1 for e in edges(g, "recorded_for"))
    assert len(edges(g, "names_device")) == 2 and len(edges(g, "names_resource")) == 2


def test_config_has_no_defaults():
    with pytest.raises(ValueError):
        GraphConfig()
