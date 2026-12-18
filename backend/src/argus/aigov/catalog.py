"""Operator-approved reference data for AI governance: model catalog, access grants and agent delegations.

Loaded from approved row mappings (file export, SQL view or REST rows) into job memory only. Catalog fields such as
approval_status and license are carried as the operator wrote them, never interpreted into a label.
"""

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from typing import ClassVar, Literal

from pydantic import Field, field_validator

from argus.adapters.common import MappingNotApproved
from argus.contracts import Contract
from argus.identity.directory import LoadReport, RowMapping, _Effective, load_records


class CatalogEntry(Contract):
    catalog_id: str = Field(min_length=1)
    model: str = Field(min_length=1)
    version: str = Field(min_length=1)
    sha256: tuple[str, ...] = ()  # artifact hashes, lower case
    repository: str | None = None  # internal registry or mirror the artifact is approved from
    routes: tuple[str, ...] = ()  # hosted gateway routes serving this version
    approval_status: str = Field(min_length=1)
    license: str | None = None
    authority: str = Field(min_length=1)  # reference to the catalog export/view

    @field_validator("sha256")
    @classmethod
    def _norm(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(sorted({h.lower() for h in v}))


class ModelCatalog(Contract):
    version: str = Field(min_length=1)  # snapshot reference of the catalog used in a review
    entries: tuple[CatalogEntry, ...]


class CatalogRow(Contract):
    """One catalog export row; rows sharing catalog_id merge into one CatalogEntry."""

    catalog_id: str
    model: str
    version: str
    approval_status: str
    authority: str
    sha256: str | None = None
    repository: str | None = None
    route: str | None = None
    license: str | None = None


class GrantRecord(_Effective):
    """Effective access grant: a subject (or a group, through directory memberships) may use a catalog model,
    every model of a repository, or a gateway route, during [effective_from, effective_to)."""

    principal: str = Field(min_length=1)
    principal_kind: Literal["subject", "group"]
    target_kind: Literal["model", "repository", "route"]  # model targets are catalog_id
    target: str = Field(min_length=1)


class DelegationRecord(_Effective):
    """An agent or service identity acting on behalf of a user. The agent keeps its own subject_id."""

    agent_subject_id: str = Field(min_length=1)
    principal_subject_id: str = Field(min_length=1)


class AigovMapping(RowMapping):
    TARGETS: ClassVar[dict[str, tuple[set[str], set[str]]]] = {
        "catalog": ({"catalog_id", "model", "version", "approval_status", "authority"},
                    {"sha256", "repository", "route", "license"}),
        "grant": ({"principal", "principal_kind", "target_kind", "target", "effective_from", "authority"},
                  {"effective_to"}),
        "delegation": ({"agent_subject_id", "principal_subject_id", "effective_from", "authority"},
                       {"effective_to"}),
    }
    MODELS: ClassVar[dict[str, type[Contract]]] = {"catalog": CatalogRow, "grant": GrantRecord, "delegation": DelegationRecord}
    record: Literal["catalog", "grant", "delegation"]


def _load(rows: Iterable[Mapping[str, object]], mapping: AigovMapping, record: str) -> tuple[list, LoadReport]:
    if not (mapping.approved and mapping.approved_by):
        raise MappingNotApproved(f"mapping {mapping.mapping_version} is not approved")
    if mapping.record != record:
        raise ValueError(f"expected a {record} mapping")
    return load_records(rows, mapping)


def load_catalog(rows: Iterable[Mapping[str, object]], mapping: AigovMapping, version: str
                 ) -> tuple[ModelCatalog, LoadReport]:
    """Rows sharing a catalog_id merge (hashes and routes accumulate); if their other fields disagree, every row of
    that catalog_id is rejected as conflicting_rows rather than picking one."""
    records, report = _load(rows, mapping, "catalog")
    groups: dict[str, list[CatalogRow]] = defaultdict(list)
    for r in records:
        groups[r.catalog_id].append(r)
    entries, rejected = [], Counter(report.rejected)
    scalar = ("model", "version", "approval_status", "authority", "repository", "license")
    for cid, rs in groups.items():
        if any(len({getattr(r, f) for r in rs if getattr(r, f) is not None}) > 1 for f in scalar):
            rejected["conflicting_rows"] += len(rs)
            continue
        first = {f: next((getattr(r, f) for r in rs if getattr(r, f) is not None), None) for f in scalar}
        entries.append(CatalogEntry(catalog_id=cid, **first, sha256=tuple(r.sha256 for r in rs if r.sha256),
                                    routes=tuple(sorted({r.route for r in rs if r.route}))))
    loaded = sum(len(groups[e.catalog_id]) for e in entries)
    return (ModelCatalog(version=version, entries=tuple(entries)),
            LoadReport(mapping_version=report.mapping_version, loaded=loaded, rejected=dict(rejected)))


def load_grants(rows: Iterable[Mapping[str, object]], mapping: AigovMapping) -> tuple[list[GrantRecord], LoadReport]:
    return _load(rows, mapping, "grant")


def load_delegations(rows: Iterable[Mapping[str, object]], mapping: AigovMapping
                     ) -> tuple[list[DelegationRecord], LoadReport]:
    return _load(rows, mapping, "delegation")
