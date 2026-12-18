"""12A loaders: model catalog, access grants and delegations from approved row mappings."""

from datetime import UTC, datetime

import pytest

from argus.adapters.common import MappingNotApproved
from argus.aigov import AigovMapping, GrantRecord, load_catalog, load_delegations, load_grants

APPROVAL = {"approved": True, "approved_by": "appr-1"}
CATALOG_MAP = AigovMapping(id="cat", version="1", record="catalog", **APPROVAL,
                           fields={"catalog_id": "c", "model": "m", "version": "v", "sha256": "h", "route": "rt",
                                   "repository": "repo", "approval_status": "st"},
                           constants={"authority": "auth-cat"})


def test_catalog_rows_merge_by_catalog_id_and_conflicts_are_rejected():
    rows = [
        {"c": "cat-1", "m": "model-x", "v": "v1", "h": "SHA-1", "repo": "repo-1", "st": "s"},
        {"c": "cat-1", "m": "model-x", "v": "v1", "h": "sha-2", "rt": "route-1", "repo": "repo-1", "st": "s"},
        {"c": "cat-2", "m": "model-y", "v": "v1", "repo": "repo-1", "st": "s"},
        {"c": "cat-2", "m": "model-y", "v": "v9", "repo": "repo-1", "st": "s"},  # disagrees with the row above
        {"c": "cat-3", "m": "model-z", "st": "s"},  # version missing
    ]
    catalog, report = load_catalog(rows, CATALOG_MAP, version="snap-1")
    assert catalog.version == "snap-1"
    (e,) = catalog.entries
    assert (e.catalog_id, e.sha256, e.routes, e.repository) == ("cat-1", ("sha-1", "sha-2"), ("route-1",), "repo-1")
    assert report.loaded == 2  # rows, not entries
    assert report.rejected == {"missing_required": 1, "conflicting_rows": 2}


def test_grants_carry_effective_dates():
    m = AigovMapping(id="gr", version="1", record="grant", **APPROVAL, timezone="UTC",
                     timestamp_formats=("iso8601",),
                     fields={"principal": "p", "target": "t", "effective_from": "f", "effective_to": "to"},
                     constants={"principal_kind": "subject", "target_kind": "model", "authority": "auth-g"})
    grants, report = load_grants([{"p": "subj-a", "t": "cat-1", "f": "2026-03-01T00:00:00", "to": ""},
                                  {"p": "subj-a", "t": "cat-1", "f": "bad"}], m)
    assert grants == [GrantRecord(principal="subj-a", principal_kind="subject", target_kind="model",
                                  target="cat-1", effective_from=datetime(2026, 3, 1, tzinfo=UTC),
                                  authority="auth-g")]
    assert report.rejected == {"invalid_timestamp": 1}


def test_delegations_and_approval_required():
    m = AigovMapping(id="dl", version="1", record="delegation", **APPROVAL, timestamps_carry_offset=True,
                     timestamp_formats=("iso8601",),
                     fields={"agent_subject_id": "a", "principal_subject_id": "p", "effective_from": "f"},
                     constants={"authority": "auth-d"})
    recs, _ = load_delegations([{"a": "subj-g", "p": "subj-a", "f": "2026-03-01T00:00:00+00:00"}], m)
    assert recs[0].agent_subject_id == "subj-g"
    with pytest.raises(MappingNotApproved):
        load_grants([], m.model_copy(update={"approved": False}))
    with pytest.raises(ValueError):
        load_grants([], m)  # wrong record kind for this loader
    with pytest.raises(ValueError):
        AigovMapping(id="x", version="1", record="grant", **APPROVAL, fields={"principal": "p"})
