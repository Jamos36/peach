"""Analysis step 1: approved subjects + interval -> per-source alias queries. Narrows scope, never widens it.

Only aliases of approved subjects are queried, only for the time they resolve to that subject (clipped to the
run interval). Periods where an alias is shared, ambiguous or disputed are excluded, because querying them would
return other people's activity. Every uncovered part of subject x source x interval is reported as absent.
"""

from collections.abc import Iterable, Mapping
from datetime import datetime

from argus.contracts import Contract, CoverageRecord, CoverageState, Interval

from .directory import Directory, Resolved, UnresolvedReason

STAGE = "identity"


class AliasQuery(Contract):
    source_id: str
    namespace: str
    alias: str
    case_insensitive: bool  # the source must match the alias case-insensitively
    subject_id: str
    interval: Interval


class ExcludedAlias(Contract):
    source_id: str
    namespace: str
    alias: str
    subject_id: str
    interval: Interval
    reason: UnresolvedReason | str


class AliasScope(Contract):
    queries: tuple[AliasQuery, ...]
    excluded: tuple[ExcludedAlias, ...]
    shortages: tuple[CoverageRecord, ...]  # state absent, stage "identity"
    unknown_subjects: tuple[str, ...]


def _merge(spans: Iterable[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    out: list[tuple[datetime, datetime]] = []
    for s, e in sorted(spans):
        if out and s <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


def _gaps(spans: list[tuple[datetime, datetime]], start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """Parts of [start, end) not covered by the sorted, merged spans."""
    out, cur = [], start
    for s, e in spans:
        if s > cur:
            out.append((cur, min(s, end)))
        cur = max(cur, e)
        if cur >= end:
            break
    return [g for g in [*out, (cur, end)] if g[0] < g[1]]


def scope_aliases(directory: Directory, subjects: Iterable[str], interval: Interval,
                  source_namespaces: Mapping[str, str]) -> AliasScope:
    """`source_namespaces`: source_id -> namespace of that source's subject_ref field."""
    queries, excluded, shortages = [], [], []
    approved = sorted(set(subjects))
    unknown = tuple(s for s in approved if not directory.aliases_of(s))
    for subject in approved:
        for source_id, ns in sorted(source_namespaces.items()):
            covered: dict[str, list[tuple[datetime, datetime]]] = {}
            unresolved: list[tuple[datetime, datetime]] = []
            spellings: dict[str, str] = {}
            for r in sorted(directory.aliases_of(subject), key=lambda r: r.alias):
                if r.namespace == ns:
                    spellings.setdefault(directory.key(ns, r.alias), r.alias)
            for alias in spellings.values():
                for seg_start, seg_end, res in directory.segments(ns, alias):
                    s, e = max(seg_start, interval.start), min(seg_end or interval.end, interval.end)
                    if s >= e:
                        continue
                    if isinstance(res, Resolved):
                        if res.subject_id == subject:
                            covered.setdefault(alias, []).append((s, e))
                    elif any(r.subject_id == subject and r.active(s) for r in directory.records(ns, alias)):
                        unresolved.append((s, e))
                        excluded.append(ExcludedAlias(source_id=source_id, namespace=ns, alias=alias,
                                                      subject_id=subject, interval=Interval(start=s, end=e),
                                                      reason=res.reason))
            for alias, spans in covered.items():
                queries += [AliasQuery(source_id=source_id, namespace=ns, alias=alias, subject_id=subject,
                                       case_insensitive=ns in directory.case_insensitive,
                                       interval=Interval(start=s, end=e)) for s, e in _merge(spans)]
            all_covered = _merge(s for spans in covered.values() for s in spans)
            blocked = _merge(unresolved)
            for gs, ge in _gaps(all_covered, interval.start, interval.end):
                parts = [(max(bs, gs), min(be, ge), "alias_unresolved") for bs, be in blocked if bs < ge and gs < be]
                rest = "subject_not_in_directory" if subject in unknown else "no_alias_in_namespace"
                parts += [(s, e, rest) for s, e in _gaps(blocked, gs, ge)]
                shortages += [CoverageRecord(source_id=source_id, subject_ref=subject, stage=STAGE,
                                             interval=Interval(start=s, end=e), state=CoverageState.absent,
                                             reason=why) for s, e, why in sorted(parts)]
    return AliasScope(queries=tuple(queries), excluded=tuple(excluded), shortages=tuple(shortages),
                      unknown_subjects=unknown)
