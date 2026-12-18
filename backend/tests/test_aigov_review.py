"""12A: evidence states stay distinct, matches are labeled by strength, gaps in coverage stay unknown.

Structural fixtures only: opaque tokens, a handful of inline rows.
"""

from datetime import UTC, datetime, timedelta

import pytest

from argus.aigov import (
    AIEvidence,
    AISummary,
    CatalogEntry,
    DelegationRecord,
    GrantRecord,
    ModelCatalog,
    ObservationMapping,
    ObservationRule,
    SourceDeclaration,
    review,
)
from argus.contracts import CoverageRecord, CoverageState, Interval, NormalizedEvent, ProcessInfo, Provenance
from argus.identity import AliasRecord, Directory, MembershipRecord, resolve_frame
from argus.pipeline import to_frame

T0 = datetime(2026, 3, 1, tzinfo=UTC)
IV = Interval(start=T0, end=T0 + timedelta(days=1))
PROV = Provenance(adapter="file_export", adapter_version="1", retrieved_at=T0)

CATALOG = ModelCatalog(version="cat-1", entries=(
    CatalogEntry(catalog_id="cat-x1", model="model-x", version="v1", sha256=("sha-1",), repository="repo-1",
                 routes=("route-1",), approval_status="status-a", authority="auth-cat"),
    CatalogEntry(catalog_id="cat-x2", model="model-x", version="v2", sha256=("sha-2",), repository="repo-1",
                 approval_status="status-a", authority="auth-cat"),
))

SOURCES = (
    SourceDeclaration(source_id="src-repo", category="repository", repositories=("repo-1",)),
    SourceDeclaration(source_id="src-file", category="file"),
    SourceDeclaration(source_id="src-proc", category="process"),
    SourceDeclaration(source_id="src-gw", category="gateway"),
    SourceDeclaration(source_id="src-agent", category="agent_session"),
)
G = r"(?:(?P<sha256>sha-\d+)|(?P<model>[a-z-]+)@(?P<version>v\d+)|(?P<route>route-\d+))"
RULES = (
    ObservationRule(id="r-pull", source_id="src-repo", category="repository", action_pattern="pull",
                    resource_pattern=G),
    ObservationRule(id="r-file", source_id="src-file", category="file", action_pattern="file-seen",
                    resource_pattern=G),
    ObservationRule(id="r-exec", source_id="src-proc", category="process", process_name_pattern="rt-[a-z]+",
                    resource_pattern=G),
    ObservationRule(id="r-call", source_id="src-gw", category="gateway", resource_pattern=G),
    ObservationRule(id="r-agent", source_id="src-agent", category="agent_session", resource_pattern=G),
)
MAPPING = ObservationMapping(id="obs", version="1", approved=True, approved_by="appr-1", sources=SOURCES,
                             rules=RULES)
ALL_SOURCES = [s.source_id for s in SOURCES]
NS = dict.fromkeys(ALL_SOURCES, "ns-1")
DIRECTORY = Directory(
    [AliasRecord(subject_id="subj-a", alias="u-a", namespace="ns-1", effective_from=T0 - timedelta(days=9),
                 authority="auth-1"),
     AliasRecord(subject_id="subj-g", alias="u-g", namespace="ns-1", effective_from=T0 - timedelta(days=9),
                 authority="auth-1", account_type="service")],
    [MembershipRecord(subject_id="subj-a", group="grp-1", kind="group", effective_from=T0 + timedelta(hours=6),
                      authority="auth-1")],
)


def ev(source_id, resource, *, h=1, action=None, proc=None, subject="u-a", eid=None):
    return NormalizedEvent(source_id=source_id, timestamp=T0 + timedelta(hours=h), timestamp_precision="second",
                           subject_ref=subject, action=action, resource=resource, mapping_version=f"m-{source_id}",
                           provenance=PROV, raw_locator=f"loc-{source_id}-{h}", source_event_id=eid,
                           process=ProcessInfo(name=proc) if proc else None)


def frame(*events):
    f, _ = resolve_frame(to_frame(events), DIRECTORY, NS)
    return f


def covered(*source_ids, subject="subj-a", state=CoverageState.examined):
    return [CoverageRecord(source_id=s, subject_ref=subject, interval=IV, stage="retrieval", state=state)
            for s in source_ids]


def run(f, coverage=(), grants=None, **kw):
    return review(f, CATALOG, MAPPING, IV, coverage, grants=grants, directory=DIRECTORY, **kw)


def summary(result, subject="subj-a", catalog_id="cat-x1") -> AISummary:
    (s,) = [s for s in result.summaries if s.subject_id == subject and s.model.catalog_id == catalog_id]
    return s


def test_hash_match_is_strong_name_is_weak_and_unknown_artifacts_stay_unmatched():
    r = run(frame(ev("src-file", "sha-1", action="file-seen", h=1),
                  ev("src-file", "model-x@v2", action="file-seen", h=2),
                  ev("src-file", "sha-9", action="file-seen", h=3)))
    by = {(e.model.catalog_id, e.match_basis, e.match_strength) for e in r.evidence}
    assert by == {("cat-x1", "hash", "strong"), ("cat-x2", "name_version", "weak"), (None, "unmatched", "none")}
    (unmatched,) = [e for e in r.evidence if e.model.catalog_id is None]
    assert unmatched.model.sha256 == "sha-9"


def test_name_matching_a_catalog_entry_with_a_different_hash_is_flagged():
    r = run(frame(ev("src-file", "model-x@v1", action="file-seen")))
    (e,) = r.evidence
    assert (e.match_basis, e.hash_conflict) == ("name_version", False)
    rules = (ObservationRule(id="r-both", source_id="src-file", category="file",
                             resource_pattern=r"(?P<model>[a-z-]+)@(?P<version>v\d+)#(?P<sha256>sha-\d+)"),)
    m = MAPPING.model_copy(update={"rules": rules})
    r = review(frame(ev("src-file", "model-x@v1#sha-7")), CATALOG, m, IV, ())
    (e,) = r.evidence
    assert (e.model.catalog_id, e.match_strength, e.hash_conflict) == ("cat-x1", "weak", True)


def test_route_matches_catalog_route():
    r = run(frame(ev("src-gw", "route-1")))
    (e,) = r.evidence
    assert (e.state, e.model.catalog_id, e.match_basis, e.match_strength) == (
        "remotely_invoked", "cat-x1", "route", "strong")


def test_download_without_execution_stays_transferred_only():
    cov = covered("src-repo", "src-file", "src-proc", "src-gw")
    r = run(frame(ev("src-repo", "sha-1", action="pull")), cov, grants=[])
    assert {e.state for e in r.evidence} == {"transferred"}
    s = summary(r)
    assert s.states == {"authorized": "not_observed", "transferred": "observed", "present": "not_observed",
                        "executed": "not_observed", "remotely_invoked": "not_observed"}


def test_presence_without_execution_is_not_execution():
    r = run(frame(ev("src-file", "sha-1", action="file-seen")), covered("src-proc"))
    s = summary(r)
    assert (s.states["present"], s.states["executed"]) == ("observed", "not_observed")


def test_executed_requires_process_evidence_with_a_configured_runtime():
    f = frame(ev("src-proc", "sha-1", proc="rt-a", h=1),     # runtime matches the configured pattern
              ev("src-proc", "sha-1", proc="other", h=2))   # no runtime match: not classified
    r = run(f)
    (e,) = r.evidence
    assert (e.state, e.runtime, e.record_count) == ("executed", "rt-a", 1)
    assert r.counts.unclassified_rows == 1
    with pytest.raises(ValueError):
        ObservationRule(id="r-bad", source_id="src-proc", category="process", resource_pattern=G)


def test_runtime_without_identifiable_model_is_executed_unmatched():
    rules = (ObservationRule(id="r-rt", source_id="src-proc", category="process", process_name_pattern="rt-[a-z]+"),)
    m = MAPPING.model_copy(update={"rules": rules})
    r = review(frame(ev("src-proc", "opaque-1", proc="rt-a")), CATALOG, m, IV, ())
    (e,) = r.evidence
    assert (e.state, e.model.catalog_id, e.match_basis) == ("executed", None, "unmatched")


def test_missing_sources_show_unknown_not_absent():
    r = run(frame(ev("src-file", "sha-1", action="file-seen")))  # no coverage records at all, grants not loaded
    s = summary(r)
    assert s.states == {"authorized": "unknown", "transferred": "unknown", "present": "observed",
                        "executed": "unknown", "remotely_invoked": "unknown"}
    assert s.basis["authorized"] == "grants_not_loaded"
    assert s.basis["executed"].startswith("incomplete_coverage")


def test_repository_not_declared_by_any_source_is_unknown():
    cat = ModelCatalog(version="cat-1", entries=(
        CatalogEntry(catalog_id="cat-y", model="model-y", version="v1", sha256=("sha-5",), repository="repo-2",
                     approval_status="status-a", authority="auth-cat"),))
    r = review(frame(ev("src-file", "sha-5", action="file-seen")), cat, MAPPING, IV, covered("src-repo"))
    s = summary(r, catalog_id="cat-y")
    assert (s.states["transferred"], s.basis["transferred"]) == ("unknown", "no_source_for_repository")


def test_partial_or_failed_coverage_is_unknown():
    half = Interval(start=T0, end=T0 + timedelta(hours=12))
    cov = [CoverageRecord(source_id="src-proc", subject_ref="subj-a", interval=half, stage="retrieval",
                          state=CoverageState.examined),
           *covered("src-repo", state=CoverageState.truncated)]
    s = summary(run(frame(ev("src-file", "sha-1", action="file-seen")), cov))
    assert (s.states["executed"], s.states["transferred"]) == ("unknown", "unknown")


def test_source_wide_coverage_record_counts_for_every_subject():
    cov = [CoverageRecord(source_id="src-proc", subject_ref=None, interval=IV, stage="retrieval",
                          state=CoverageState.examined)]
    s = summary(run(frame(ev("src-file", "sha-1", action="file-seen")), cov))
    assert s.states["executed"] == "not_observed"


def test_grant_effective_dates_direct_and_through_group():
    grants = [
        GrantRecord(principal="subj-a", principal_kind="subject", target_kind="model", target="cat-x1",
                    effective_from=T0 - timedelta(days=1), effective_to=T0 + timedelta(hours=2), authority="auth-g"),
        GrantRecord(principal="grp-1", principal_kind="group", target_kind="repository", target="repo-1",
                    effective_from=T0 - timedelta(days=1), authority="auth-g"),
        GrantRecord(principal="subj-a", principal_kind="subject", target_kind="route", target="route-1",
                    effective_from=T0 + timedelta(days=2), authority="auth-g"),  # after the interval
    ]
    r = run(frame(), grants=grants, subjects=["subj-a"])
    auth = sorted((e.model.catalog_id, e.effective.start, e.effective.end) for e in r.evidence)
    assert auth == [
        ("cat-x1", T0, T0 + timedelta(hours=2)),
        ("cat-x1", T0 + timedelta(hours=6), T0 + timedelta(days=1)),  # group membership starts at +6h
        ("cat-x2", T0 + timedelta(hours=6), T0 + timedelta(days=1)),
    ]
    assert all(e.state == "authorized" and e.provenance.authority == "auth-g" for e in r.evidence)
    assert summary(r).states["authorized"] == "observed"
    assert summary(r).states["executed"] == "unknown"


def test_group_grants_need_a_directory():
    g = GrantRecord(principal="grp-1", principal_kind="group", target_kind="model", target="cat-x1",
                    effective_from=T0, authority="auth-g")
    with pytest.raises(ValueError):
        review(frame(), CATALOG, MAPPING, IV, (), grants=[g])


def test_delegated_agent_identity_is_kept_separate_from_user():
    deleg = [DelegationRecord(agent_subject_id="subj-g", principal_subject_id="subj-a", effective_from=T0,
                              authority="auth-d")]
    r = run(frame(ev("src-agent", "route-1", subject="u-g"), ev("src-gw", "route-1", subject="u-a", h=3)),
            delegations=deleg)
    agent = [e for e in r.evidence if e.subject_id == "subj-g"]
    user = [e for e in r.evidence if e.subject_id == "subj-a"]
    assert [(e.identity_kind, e.on_behalf_of) for e in agent] == [("delegated_agent", ("subj-a",))]
    assert [(e.identity_kind, e.on_behalf_of) for e in user] == [("user", ())]
    assert summary(r, "subj-g").identity_kinds == ("delegated_agent",)
    assert summary(r, "subj-a").identity_kinds == ("user",)


def test_service_identity_without_delegation_is_service():
    r = run(frame(ev("src-gw", "route-1", subject="u-g")))
    assert [e.identity_kind for e in r.evidence] == ["service"]


def test_unresolved_rows_are_kept_but_not_summarized():
    r = run(frame(ev("src-gw", "route-1", subject="u-unknown")))
    (e,) = r.evidence
    assert (e.subject_id, e.identity_kind, e.resolution_status) == (None, "unresolved", "unknown_alias")
    assert r.summaries == ()
    assert r.counts.unresolved_rows == 1


def test_provenance_retained_on_every_item():
    r = run(frame(ev("src-gw", "route-1", eid="e-1", h=1), ev("src-gw", "route-1", eid="e-2", h=2)))
    (e,) = r.evidence
    assert e.record_count == 2
    assert (e.first_seen, e.last_seen) == (T0 + timedelta(hours=1), T0 + timedelta(hours=2))
    p = e.provenance
    assert (p.source_id, p.rule_id, p.observation_mapping, p.event_mapping_versions) == (
        "src-gw", "r-call", "obs:1", ("m-src-gw",))
    assert [(x.source_event_id, x.raw_locator) for x in p.refs] == [("e-1", "loc-src-gw-1"), ("e-2", "loc-src-gw-2")]
    assert not p.refs_truncated
    assert r.catalog_version == "cat-1"


def test_refs_are_capped_and_marked():
    r = run(frame(*(ev("src-gw", "route-1", h=h) for h in range(1, 5))), max_refs=2)
    (e,) = r.evidence
    assert (e.record_count, len(e.provenance.refs), e.provenance.refs_truncated) == (4, 2, True)


def test_rows_outside_interval_and_first_matching_rule_wins():
    rules = (ObservationRule(id="r-1", source_id="src-gw", category="gateway", resource_pattern=G),
             ObservationRule(id="r-2", source_id="src-gw", category="gateway", resource_pattern=G))
    m = MAPPING.model_copy(update={"rules": rules})
    r = review(frame(ev("src-gw", "route-1"), ev("src-gw", "route-1", h=30)), CATALOG, m, IV, ())
    (e,) = r.evidence
    assert (e.provenance.rule_id, e.record_count) == ("r-1", 1)


def test_unapproved_or_inconsistent_mapping_is_refused():
    from argus.adapters.common import MappingNotApproved
    with pytest.raises(MappingNotApproved):
        review(frame(), CATALOG, MAPPING.model_copy(update={"approved": False}), IV, ())
    with pytest.raises(ValueError):
        ObservationMapping(id="o", version="1", approved=True, approved_by="a", sources=SOURCES,
                           rules=(ObservationRule(id="r", source_id="src-x", category="gateway"),))
    with pytest.raises(ValueError):  # rule category must match its source's category
        ObservationMapping(id="o", version="1", approved=True, approved_by="a", sources=SOURCES,
                           rules=(ObservationRule(id="r", source_id="src-gw", category="file"),))
    with pytest.raises(ValueError):
        SourceDeclaration(source_id="s", category="repository")  # must declare the repositories it logs
    with pytest.raises(ValueError):
        ObservationRule(id="r", source_id="s", category="file", resource_pattern="(?P<owner>x)")


def test_no_scores_or_threat_labels_exist():
    banned = {"score", "risk", "threat", "label", "severity", "guilt", "verdict", "suspicious", "malicious"}
    for model in (AIEvidence, AISummary):
        assert not {f for f in model.model_fields if any(b in f for b in banned)}
