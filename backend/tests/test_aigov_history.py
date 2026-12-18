"""12C: agent tool activity aggregation (tool names inert), exception status over time, provenance changes between
catalog snapshots and the AI activity timeline (temporal order only, gaps explicit).

Structural fixtures only: opaque tokens, a handful of inline rows.
"""

from datetime import timedelta

import pytest
import test_aigov_review as base
from pydantic import ValidationError
from test_aigov_review import CATALOG, IV, MAPPING, SOURCES, T0, covered, ev, frame

from argus.aigov import (
    CatalogEntry,
    CatalogSnapshot,
    DelegationRecord,
    ModelCatalog,
    ModelRef,
    ObservationMapping,
    ToolRule,
    agent_activity,
    ai_timeline,
    catalog_digest,
    exception_status,
    provenance_changes,
    review,
)
from argus.aigov.activity import MAX_TOOL_CHARS

H = timedelta(hours=1)
TOOLS = (ToolRule(id="t-file", source_id="src-agent", tool_category="cat-file", action_pattern="tool-call",
                  resource_pattern=r"fs:(?P<tool>.+)"),
         ToolRule(id="t-net", source_id="src-agent", tool_category="cat-net", action_pattern="tool-call"))
TOOL_MAPPING = MAPPING.model_copy(update={"tool_rules": TOOLS})
DELEGATION = DelegationRecord(agent_subject_id="subj-g", principal_subject_id="subj-a",
                              effective_from=T0 - timedelta(days=1), authority="auth-d")


# ---- agent tool activity ----------------------------------------------------------------------------------------

def test_tool_rules_must_name_declared_agent_session_sources():
    with pytest.raises(ValidationError):
        ObservationMapping(id="o", version="1", approved=True, approved_by="a", sources=SOURCES, rules=(),
                           tool_rules=(ToolRule(id="t", source_id="src-gw", tool_category="c", action_pattern="x"),))
    with pytest.raises(ValidationError):
        ToolRule(id="t", source_id="src-agent", tool_category="c")  # no pattern
    with pytest.raises(ValidationError):
        ToolRule(id="t", source_id="src-agent", tool_category="c", resource_pattern=r"(?P<cmd>.+)")


def test_agent_tool_activity_is_counted_per_identity_and_category_and_tool_names_stay_text():
    payload = "$(rm -rf x); <script>y</script>"
    f = frame(
        ev("src-agent", f"fs:{payload}", h=1, action="tool-call", subject="u-g", eid="e1"),
        ev("src-agent", f"fs:{payload}", h=2, action="tool-call", subject="u-g", eid="e2"),
        ev("src-agent", "net-target", h=3, action="tool-call", subject="u-g", eid="e3"),
        ev("src-agent", "fs:" + "z" * 300, h=4, action="tool-call", subject="u-a", eid="e4"),
        ev("src-agent", "fs:t-1", h=5, action="tool-call", subject="u-unknown", eid="e5"),
        ev("src-agent", "model-x@v1", h=6, action="invoke", subject="u-g", eid="e6"),  # not a tool call
        ev("src-file", "fs:t-1", h=6, action="tool-call", subject="u-g", eid="e7"),  # not an agent-session source
    )
    act = agent_activity(f, TOOL_MAPPING, IV, [DELEGATION])
    assert act.sources == ("src-agent",) and act.rules_configured
    assert act.rows_in_scope == 6 and act.tool_rows == 5
    g_file = next(i for i in act.items if i.subject_id == "subj-g" and i.tool_category == "cat-file")
    assert g_file.tool == payload and g_file.record_count == 2  # the text exactly as written, never interpreted
    assert g_file.identity_kind == "delegated_agent" and g_file.on_behalf_of == ("subj-a",)
    assert (g_file.first_seen, g_file.last_seen) == (T0 + H, T0 + 2 * H)
    assert [r.source_event_id for r in g_file.provenance.refs] == ["e1", "e2"]
    long = next(i for i in act.items if i.subject_id == "subj-a")
    assert len(long.tool) == MAX_TOOL_CHARS and long.tool_truncated and long.identity_kind == "user"
    unresolved = next(i for i in act.items if i.subject_id is None)
    assert unresolved.identity_kind == "unresolved"
    net = next(i for i in act.items if i.tool_category == "cat-net")
    assert net.tool is None  # the rule names no tool group
    g = next(a for a in act.agents if a.subject_id == "subj-g")
    assert [(c.tool_category, c.record_count) for c in g.categories] == [("cat-file", 2), ("cat-net", 1)]
    assert g.record_count == 3 and g.first_seen == T0 + H and g.last_seen == T0 + 3 * H


def test_no_tool_rules_means_no_tool_rows():
    act = agent_activity(frame(ev("src-agent", "fs:t", action="tool-call", subject="u-g")), MAPPING, IV)
    assert not act.rules_configured and act.tool_rows == 0 and act.items == () and act.rows_in_scope == 1


# ---- exceptions -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("state", "at", "expected"), [
    ("requested", 5, "requested"), ("refused", 5, "refused"), ("approved", 0, "not_yet_effective"),
    ("approved", 5, "in_effect"), ("approved", 10, "expired"), ("approved", 20, "expired"),
])
def test_exception_status(state, at, expected):
    assert exception_status(T0 + H, T0 + 10 * H, state, T0 + at * H) == expected


def test_open_ended_exception_stays_in_effect():
    assert exception_status(T0, None, "approved", T0 + 1000 * H) == "in_effect"


# ---- provenance changes -----------------------------------------------------------------------------------------

def snap(version, entries, hours):
    cat = ModelCatalog(version=version, entries=entries)
    return CatalogSnapshot(digest=catalog_digest(cat), version=version, first_loaded_at=T0 + hours * H,
                           entries=entries)


def test_provenance_changes_between_consecutive_snapshots_for_observed_models_only():
    x1, x2 = CATALOG.entries
    changed = x1.model_copy(update={"sha256": ("sha-9",), "repository": "repo-2", "license": "lic-b",
                                    "approval_status": "status-b"})
    other = CatalogEntry(catalog_id="cat-y", model="model-y", version="v1", approval_status="s", authority="a")
    s1, s2, s3 = snap("cat-1", (x1, x2), 0), snap("cat-2", (changed, x2, other), 5), snap("cat-3", (changed,), 9)
    out = provenance_changes([s3, s1, s2], {"cat-x1", "cat-x2"})
    fields = [(c.catalog_id, c.field, c.before, c.after, c.from_version, c.to_version) for c in out]
    assert fields == [
        ("cat-x1", "sha256", "sha-1", "sha-9", "cat-1", "cat-2"),
        ("cat-x1", "repository", "repo-1", "repo-2", "cat-1", "cat-2"),
        ("cat-x1", "license", None, "lic-b", "cat-1", "cat-2"),
        ("cat-x1", "approval_status", "status-a", "status-b", "cat-1", "cat-2"),
        ("cat-x2", "entry", "listed", None, "cat-2", "cat-3"),
    ]
    assert out[0].to_loaded_at == T0 + 5 * H
    assert provenance_changes([s1], {"cat-x1"}) == ()
    assert catalog_digest(CATALOG) == catalog_digest(ModelCatalog(version="cat-1", entries=(x2, x1)))


# ---- timeline ---------------------------------------------------------------------------------------------------

def test_timeline_orders_stages_by_record_time_and_keeps_gaps_explicit():
    f = frame(ev("src-file", "model-x@v1", h=1, action="file-seen"),
              ev("src-repo", "model-x@v1", h=3, action="pull"),
              ev("src-gw", "route-1", h=5))
    rv = review(f, CATALOG, MAPPING, IV, covered("src-repo", "src-file", "src-gw"), directory=base.DIRECTORY)
    tl = ai_timeline(rv, "subj-a", ModelRef(catalog_id="cat-x1", model="model-x", version="v1"))
    assert tl is not None
    assert tl.order == ("present", "transferred", "remotely_invoked")
    assert tl.order_note == "differs_from_listed_order"
    assert [e.stage for e in tl.entries] == ["present", "transferred", "remotely_invoked"]
    assert [(g.stage, g.value, g.basis) for g in tl.gaps] == [("executed", "unknown", "incomplete_coverage:src-proc")]
    assert tl.authorized == "unknown" and tl.authorized_basis == "grants_not_loaded"
    assert "led to" in tl.statement and "caused" not in tl.statement.lower()
    stages = {s.stage: s for s in tl.stages}
    assert stages["transferred"].first_seen == T0 + 3 * H and stages["transferred"].sources == ("src-repo",)
    assert stages["executed"].record_count is None


def test_timeline_listed_order_one_stage_and_unknown_pair():
    f = frame(ev("src-repo", "model-x@v1", h=1, action="pull"), ev("src-file", "model-x@v1", h=2, action="file-seen"))
    rv = review(f, CATALOG, MAPPING, IV, (), directory=base.DIRECTORY)
    ref = ModelRef(catalog_id="cat-x1", model="model-x", version="v1")
    assert ai_timeline(rv, "subj-a", ref).order_note == "listed_order"
    rv1 = review(frame(ev("src-file", "model-x@v1", h=2, action="file-seen")), CATALOG, MAPPING, IV, (),
                 directory=base.DIRECTORY)
    one = ai_timeline(rv1, "subj-a", ref)
    assert one.order_note == "one_stage"
    assert {g.stage: g.value for g in one.gaps} == {"transferred": "unknown", "executed": "unknown",
                                                    "remotely_invoked": "unknown"}
    assert ai_timeline(rv1, "subj-zz", ref) is None
