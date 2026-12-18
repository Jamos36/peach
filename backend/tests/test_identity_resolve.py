"""04C identity directory: time-bounded alias resolution, never guessing. Opaque structural tokens only."""

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from argus.identity import (
    AliasRecord,
    Directory,
    DirectoryMapping,
    MembershipRecord,
    Resolved,
    Unresolved,
    load_directory,
)


def t(day: int, hour: int = 0) -> datetime:
    return datetime(2026, 1, day, hour, tzinfo=UTC)


def a(subject, alias="alias-1", ns="ns-ad", frm=1, to=None, auth="auth-1", kind="user"):
    return AliasRecord(subject_id=subject, alias=alias, namespace=ns, effective_from=t(frm),
                       effective_to=None if to is None else t(to), authority=auth, account_type=kind)


def reason(r):
    assert isinstance(r, Unresolved), r
    return r.reason


def test_reassignment_resolves_by_event_time_and_never_merges():
    d = Directory([a("subj-a", frm=1, to=10), a("subj-b", frm=10)])
    assert d.resolve("alias-1", "ns-ad", t(9, 23)).subject_id == "subj-a"
    assert d.resolve("alias-1", "ns-ad", t(10)).subject_id == "subj-b"  # half-open: to is exclusive
    assert d.flags()[0].kind == "reassigned"
    assert d.counts().reassigned_aliases == 1 and d.counts().shared_aliases == 0


def test_overlapping_same_authority_is_shared_account():
    d = Directory([a("subj-a", frm=1, to=10), a("subj-b", frm=5)])
    assert d.resolve("alias-1", "ns-ad", t(3)).subject_id == "subj-a"
    assert reason(d.resolve("alias-1", "ns-ad", t(6))) == "shared_account"
    assert d.resolve("alias-1", "ns-ad", t(12)).subject_id == "subj-b"
    assert {f.kind for f in d.flags()} == {"shared", "reassigned"}  # handover with an overlap


def test_declared_shared_account_stays_unresolved_even_with_one_subject():
    d = Directory([a("subj-a", kind="shared")])
    assert reason(d.resolve("alias-1", "ns-ad", t(2))) == "shared_account"


def test_conflicting_authorities_are_not_arbitrated():
    d = Directory([a("subj-a", auth="auth-1"), a("subj-b", auth="auth-2")])
    assert reason(d.resolve("alias-1", "ns-ad", t(2))) == "conflicting_authorities"


def test_agreeing_authorities_resolve_with_both_as_basis():
    d = Directory([a("subj-a", auth="auth-1"), a("subj-a", auth="auth-2")])
    r = d.resolve("alias-1", "ns-ad", t(2))
    assert isinstance(r, Resolved) and r.subject_id == "subj-a" and r.authorities == ("auth-1", "auth-2")


def test_case_folding_only_when_namespace_declares_it_and_collisions_are_ambiguous():
    recs = [a("subj-a", alias="Alias-1", auth="auth-1"), a("subj-b", alias="alias-1", auth="auth-2")]
    exact = Directory(recs)
    assert exact.resolve("Alias-1", "ns-ad", t(2)).subject_id == "subj-a"
    assert reason(exact.resolve("ALIAS-1", "ns-ad", t(2))) == "unknown_alias"
    folded = Directory(recs, case_insensitive={"ns-ad"})
    assert reason(folded.resolve("ALIAS-1", "ns-ad", t(2))) == "ambiguous"
    single = Directory([recs[0]], case_insensitive={"ns-ad"})
    assert single.resolve("ALIAS-1", "ns-ad", t(2)).subject_id == "subj-a"


def test_outside_effective_dates_and_unknown_alias():
    d = Directory([a("subj-a", frm=5, to=8)])
    assert reason(d.resolve("alias-1", "ns-ad", t(4))) == "outside_effective_dates"
    assert reason(d.resolve("alias-1", "ns-ad", t(8))) == "outside_effective_dates"
    assert reason(d.resolve("alias-2", "ns-ad", t(6))) == "unknown_alias"
    assert reason(d.resolve("alias-1", "ns-other", t(6))) == "unknown_alias"


def test_service_account_resolves_with_its_type():
    r = Directory([a("subj-svc", kind="service")]).resolve("alias-1", "ns-ad", t(2))
    assert isinstance(r, Resolved) and r.account_type == "service"


def test_records_need_ordered_utc_dates():
    with pytest.raises(ValidationError):
        a("subj-a", frm=5, to=5)
    with pytest.raises(ValidationError):
        AliasRecord(subject_id="subj-a", alias="alias-1", namespace="ns-ad", effective_from=datetime(2026, 1, 1),
                    authority="auth-1")


def test_memberships_at_time_and_changes_in_interval():
    m = [MembershipRecord(subject_id="subj-a", group="grp-1", kind="project", effective_from=t(3), effective_to=t(7),
                          authority="auth-1"),
         MembershipRecord(subject_id="subj-a", group="grp-2", kind="role", effective_from=t(1), authority="auth-1")]
    d = Directory([], memberships=m)
    assert [x.group for x in d.memberships_at("subj-a", t(4))] == ["grp-1", "grp-2"]
    assert [x.group for x in d.memberships_at("subj-a", t(7))] == ["grp-2"]
    ch = d.membership_changes("subj-a", t(2), t(10))
    assert [(c.at, c.group, c.change) for c in ch] == [(t(3), "grp-1", "granted"), (t(7), "grp-1", "revoked")]


MAPPING = {"id": "dir-1", "version": "1", "approved": True, "approved_by": "ref-1", "record": "alias",
               "fields": {"subject_id": "c1", "alias": "c2", "effective_from": "c3", "effective_to": "c4"},
               "constants": {"namespace": "ns-ad", "authority": "auth-1"}, "timestamp_formats": ("iso8601",),
               "timestamps_carry_offset": True}


def test_load_directory_through_approved_mapping_counts_rejections():
    rows = [{"c1": "subj-a", "c2": "alias-1", "c3": "2026-01-01T00:00:00+00:00", "c4": ""},
            {"c1": "subj-b", "c2": "alias-2", "c3": "", "c4": ""},  # unknown start is never assumed
            {"c1": "subj-b", "c2": "alias-2", "c3": "2026-01-01T00:00:00", "c4": ""},  # naive
            {"c1": "subj-b", "c2": "alias-2", "c3": "2026-01-05T00:00:00+00:00", "c4": "2026-01-02T00:00:00+00:00"}]
    d, report = load_directory(rows, DirectoryMapping(**MAPPING))
    assert report.loaded == 1 and report.rejected == {"missing_required": 1, "naive_timestamp": 1,
                                                      "invalid_record": 1}
    assert d.resolve("alias-1", "ns-ad", t(2)).subject_id == "subj-a"


def test_load_directory_refuses_unapproved_or_incomplete_mapping():
    from argus.adapters.common import MappingNotApproved
    with pytest.raises(MappingNotApproved):
        load_directory([], DirectoryMapping(**{**MAPPING, "approved": False, "approved_by": None}))
    with pytest.raises(ValidationError):
        DirectoryMapping(**{**MAPPING, "constants": {"namespace": "ns-ad"}})  # authority missing
    with pytest.raises(ValidationError):
        DirectoryMapping(**{**MAPPING, "constants": {"namespace": "ns-ad", "authority": "a", "alias": "x"}})
