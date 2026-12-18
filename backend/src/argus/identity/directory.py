"""Operator-supplied identity directory: time-bounded aliases and memberships, resolved without guessing.

Records come from an approved export or view and live only in job memory (no per-person store). Every effective
window is half-open UTC [effective_from, effective_to); effective_to None means still in effect. An event at time t
uses the mapping in effect at t, so a reassigned alias yields different subjects for different times. Shared
accounts, ambiguous case-folded joins and disagreeing authorities stay unresolved.
"""

import bisect
from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator, Mapping
from datetime import datetime
from itertools import pairwise
from typing import ClassVar, Literal
from zoneinfo import ZoneInfo

from pydantic import Field, model_validator

from argus.adapters.common import MappingNotApproved, parse_timestamp
from argus.contracts import Contract, UtcDatetime

AccountType = Literal["user", "service", "shared"]
UnresolvedReason = Literal[
    "unknown_alias", "shared_account", "ambiguous", "outside_effective_dates", "conflicting_authorities",
    # frame-only reasons
    "missing_alias", "unmapped_source",
]


class _Effective(Contract):
    effective_from: UtcDatetime
    effective_to: UtcDatetime | None = None
    authority: str = Field(min_length=1)  # reference to the authoritative export/view, not a person

    @model_validator(mode="after")
    def _ordered(self):
        if self.effective_to is not None and self.effective_to <= self.effective_from:
            raise ValueError("effective_to must be after effective_from")
        return self

    def active(self, at: datetime) -> bool:
        return self.effective_from <= at and (self.effective_to is None or at < self.effective_to)


class AliasRecord(_Effective):
    subject_id: str = Field(min_length=1)
    alias: str = Field(min_length=1)
    namespace: str = Field(min_length=1)
    account_type: AccountType = "user"


class MembershipRecord(_Effective):
    subject_id: str = Field(min_length=1)
    group: str = Field(min_length=1)
    kind: Literal["group", "role", "project"]


class Resolved(Contract):
    subject_id: str
    account_type: AccountType
    authorities: tuple[str, ...]  # basis: every authority asserting this mapping at that time


class Unresolved(Contract):
    reason: UnresolvedReason


Resolution = Resolved | Unresolved


class AliasFlag(Contract):
    namespace: str
    alias: str
    kind: Literal["shared", "reassigned", "service"]


class MembershipChange(Contract):
    at: UtcDatetime
    subject_id: str
    group: str
    kind: str
    change: Literal["granted", "revoked"]
    authority: str


class DirectoryCounts(Contract):
    alias_records: int
    membership_records: int
    subjects: int
    shared_aliases: int
    reassigned_aliases: int
    service_aliases: int


Segment = tuple[datetime, datetime | None, Resolution]


def _decide(active: list[AliasRecord]) -> Resolution:
    if not active:
        return Unresolved(reason="outside_effective_dates")
    if any(r.account_type == "shared" for r in active):
        return Unresolved(reason="shared_account")
    by_subject: dict[str, list[AliasRecord]] = defaultdict(list)
    for r in active:
        by_subject[r.subject_id].append(r)
    if len(by_subject) == 1:
        types = {r.account_type for r in active}
        if len(types) > 1:
            return Unresolved(reason="conflicting_authorities")
        return Resolved(subject_id=active[0].subject_id, account_type=types.pop(),
                        authorities=tuple(sorted({r.authority for r in active})))
    if len({r.alias for r in active}) > 1:
        return Unresolved(reason="ambiguous")  # distinct spellings meet only through case folding
    authorities = [{r.authority for r in rs} for rs in by_subject.values()]
    if len(set.union(*authorities)) < sum(map(len, authorities)):
        return Unresolved(reason="shared_account")  # one authority maps the alias to several subjects at once
    return Unresolved(reason="conflicting_authorities")


class Directory:
    """Job-scoped alias and membership lookups. `case_insensitive` names namespaces that declare
    case-insensitive aliases; all others match exactly."""

    def __init__(self, aliases: Iterable[AliasRecord], memberships: Iterable[MembershipRecord] = (),
                 case_insensitive: Collection[str] = frozenset()):
        self.case_insensitive = frozenset(case_insensitive)
        self.aliases = tuple(dict.fromkeys(aliases))  # identical records counted once
        self.memberships = tuple(dict.fromkeys(memberships))
        self._by_key: dict[tuple[str, str], list[AliasRecord]] = defaultdict(list)
        self._by_subject: dict[str, list[AliasRecord]] = defaultdict(list)
        for r in self.aliases:
            self._by_key[(r.namespace, self.key(r.namespace, r.alias))].append(r)
            self._by_subject[r.subject_id].append(r)
        self._segments = {k: self._build_segments(rs) for k, rs in self._by_key.items()}

    def key(self, namespace: str, alias: str) -> str:
        return alias.lower() if namespace in self.case_insensitive else alias

    @staticmethod
    def _build_segments(records: list[AliasRecord]) -> list[Segment]:
        """Non-overlapping windows over which the resolution is constant (gaps omitted)."""
        points = sorted({r.effective_from for r in records} | {r.effective_to for r in records} - {None})
        out: list[Segment] = []
        for start, end in pairwise([*points, None]):
            active = [r for r in records if r.active(start)]
            if active:
                out.append((start, end, _decide(active)))
        return out

    def all_segments(self) -> Iterator[tuple[str, str, datetime, datetime | None, Resolution]]:
        """(namespace, alias key, start, end, resolution) for every alias in the directory."""
        for (ns, key), segs in self._segments.items():
            for start, end, res in segs:
                yield ns, key, start, end, res

    def segments(self, namespace: str, alias: str) -> list[Segment]:
        return self._segments.get((namespace, self.key(namespace, alias)), [])

    def records(self, namespace: str, alias: str) -> tuple[AliasRecord, ...]:
        return tuple(self._by_key.get((namespace, self.key(namespace, alias)), ()))

    def resolve(self, alias: str, namespace: str, at: datetime) -> Resolution:
        segs = self.segments(namespace, alias)
        if not segs:
            return Unresolved(reason="unknown_alias")
        i = bisect.bisect_right([s[0] for s in segs], at) - 1
        if i < 0 or (segs[i][1] is not None and at >= segs[i][1]):
            return Unresolved(reason="outside_effective_dates")
        return segs[i][2]

    def subjects(self) -> frozenset[str]:
        return frozenset(self._by_subject) | {m.subject_id for m in self.memberships}

    def aliases_of(self, subject_id: str) -> tuple[AliasRecord, ...]:
        return tuple(self._by_subject.get(subject_id, ()))

    def memberships_at(self, subject_id: str, at: datetime) -> tuple[MembershipRecord, ...]:
        return tuple(sorted((m for m in self.memberships if m.subject_id == subject_id and m.active(at)),
                            key=lambda m: (m.group, m.kind, m.authority)))

    def membership_changes(self, subject_id: str, start: datetime, end: datetime) -> tuple[MembershipChange, ...]:
        """Grants and revocations effective in [start, end), for display beside behavioral changes."""
        out = []
        for m in self.memberships:
            if m.subject_id != subject_id:
                continue
            for at, change in ((m.effective_from, "granted"), (m.effective_to, "revoked")):
                if at is not None and start <= at < end:
                    out.append(MembershipChange(at=at, subject_id=subject_id, group=m.group, kind=m.kind,
                                                change=change, authority=m.authority))
        return tuple(sorted(out, key=lambda c: (c.at, c.group, c.change)))

    def flags(self) -> tuple[AliasFlag, ...]:
        out = set()
        for (ns, k), recs in self._by_key.items():
            alias = recs[0].alias
            reasons = {s[2].reason for s in self._segments[(ns, k)] if isinstance(s[2], Unresolved)}
            if "shared_account" in reasons:
                out.add(AliasFlag(namespace=ns, alias=alias, kind="shared"))
            if len({s[2].subject_id for s in self._segments[(ns, k)] if isinstance(s[2], Resolved)}) > 1:
                out.add(AliasFlag(namespace=ns, alias=alias, kind="reassigned"))
            if any(r.account_type == "service" for r in recs):
                out.add(AliasFlag(namespace=ns, alias=alias, kind="service"))
        return tuple(sorted(out, key=lambda f: (f.namespace, f.alias, f.kind)))

    def counts(self) -> DirectoryCounts:
        kinds = [f.kind for f in self.flags()]
        return DirectoryCounts(alias_records=len(self.aliases), membership_records=len(self.memberships),
                               subjects=len(self.subjects()), shared_aliases=kinds.count("shared"),
                               reassigned_aliases=kinds.count("reassigned"), service_aliases=kinds.count("service"))


# ---- loading from an approved export or view -------------------------------------------------------------------

class RowMapping(Contract):
    """Approved column mapping for operator-supplied reference rows (directory, catalog, grants, ...). Each target
    comes from a column (`fields`) or a constant for the whole load (`constants`), never both. Subclasses set
    TARGETS (record -> (required, optional) targets) and MODELS (record -> record model)."""

    TARGETS: ClassVar[dict[str, tuple[set[str], set[str]]]] = {}
    MODELS: ClassVar[dict[str, type[Contract]]] = {}
    DATES: ClassVar[tuple[str, ...]] = ("effective_from", "effective_to")

    id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    approved: bool
    approved_by: str | None = None
    record: str
    fields: dict[str, str] = Field(default_factory=dict)  # target -> source column
    constants: dict[str, str] = Field(default_factory=dict)  # target -> value
    timestamp_formats: tuple[str, ...] = ()
    timezone: str | None = None
    timestamps_carry_offset: bool = False

    @model_validator(mode="after")
    def _check(self):
        required, optional = self.TARGETS[self.record]
        if overlap := set(self.fields) & set(self.constants):
            raise ValueError(f"targets both mapped and constant: {sorted(overlap)}")
        given = set(self.fields) | set(self.constants)
        if missing := required - given:
            raise ValueError(f"unmapped targets: {sorted(missing)}")
        if unknown := given - required - optional:
            raise ValueError(f"unknown targets: {sorted(unknown)}")
        if set(self.DATES) & (required | optional):
            if set(self.DATES) & set(self.constants):
                raise ValueError("effective dates must come from columns")
            if not self.timestamp_formats:
                raise ValueError("timestamp_formats required for effective dates")
            if (self.timezone is None) == (not self.timestamps_carry_offset):
                raise ValueError("declare exactly one of timezone or timestamps_carry_offset")
            if self.timezone is not None:
                ZoneInfo(self.timezone)
        return self

    @property
    def mapping_version(self) -> str:
        return f"{self.id}:{self.version}"


class DirectoryMapping(RowMapping):
    """Approved column mapping for directory rows."""

    TARGETS: ClassVar[dict[str, tuple[set[str], set[str]]]] = {
        "alias": ({"subject_id", "alias", "namespace", "effective_from", "authority"},
                  {"effective_to", "account_type"}),
        "membership": ({"subject_id", "group", "kind", "effective_from", "authority"}, {"effective_to"}),
    }
    MODELS: ClassVar[dict[str, type[Contract]]] = {"alias": AliasRecord, "membership": MembershipRecord}
    record: Literal["alias", "membership"]


class LoadReport(Contract):
    mapping_version: str
    loaded: int
    rejected: dict[str, int]  # reason -> rows (counts only; no values)


def load_records(rows: Iterable[Mapping[str, object]], mapping: RowMapping) -> tuple[list, LoadReport]:
    """Rows -> records of mapping.MODELS[mapping.record]; rejected rows are counted by reason, never kept."""
    if not (mapping.approved and mapping.approved_by):
        raise MappingNotApproved(f"mapping {mapping.mapping_version} is not approved")
    zone = ZoneInfo(mapping.timezone) if mapping.timezone else None
    model = mapping.MODELS[mapping.record]
    required = mapping.TARGETS[mapping.record][0]
    out, rejected = [], defaultdict(int)
    for row in rows:
        values = {t: row.get(c) for t, c in mapping.fields.items()} | mapping.constants
        values = {t: (v.strip() if isinstance(v, str) else v) for t, v in values.items()}
        values = {t: v for t, v in values.items() if v not in (None, "")}
        if required - values.keys():
            rejected["missing_required"] += 1
            continue
        bad = None
        for t in mapping.DATES:
            if t in values:
                parsed = parse_timestamp(values[t], mapping.timestamp_formats, zone)
                if isinstance(parsed, str):
                    bad = parsed
                    break
                values[t] = parsed[0]
        if bad:
            rejected[bad] += 1
            continue
        if any(not isinstance(v, str | datetime) for v in values.values()):
            rejected["non_scalar_value"] += 1
            continue
        try:
            out.append(model(**values))
        except ValueError:
            rejected["invalid_record"] += 1
    return out, LoadReport(mapping_version=mapping.mapping_version, loaded=len(out), rejected=dict(rejected))


def load_directory(rows: Iterable[Mapping[str, object]], mapping: DirectoryMapping,
                   memberships: Iterable[MembershipRecord] = (), case_insensitive: Collection[str] = frozenset()
                   ) -> tuple[Directory, LoadReport]:
    """Alias rows -> Directory. Load membership rows separately with load_records and pass them in."""
    if mapping.record != "alias":
        raise ValueError("load_directory takes an alias mapping; use load_records for memberships")
    records, report = load_records(rows, mapping)
    return Directory(records, memberships, case_insensitive), report  # type: ignore[arg-type]
