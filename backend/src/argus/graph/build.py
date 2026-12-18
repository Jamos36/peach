"""Graph construction (14A) from a run's scoped records, stored 12A review and stored 09A summaries, in memory.

resolve_events  events read inside the frozen scope -> frame with resolved_subject (run subjects only),
                account_type, identity_basis and authority, plus the counterpart of configured interactions
build           frame + optional AIReview + Correlations -> Graph (nodes, time-bounded edges, shared infrastructure)

Identities that are not run subjects (unresolved aliases, aliases that resolve to someone else at that time,
interaction counterparts outside the run) never become nodes or labels: they are counted on the node they touch.
"""

import hashlib
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import combinations

import polars as pl

from argus.aigov import AIReview
from argus.contracts import EventRef, Interval, NormalizedEvent
from argus.correlation import Correlation
from argus.correlation.model import SourceRead
from argus.identity import Directory, Resolved, lineage_root
from argus.pipeline import to_frame

from .model import (
    Basis,
    Edge,
    EdgeKind,
    Graph,
    GraphConfig,
    Inputs,
    Node,
    NodeKind,
    Ownership,
    SharedInfrastructure,
)

_TICK = timedelta(microseconds=1)
_MATCH_BASIS: dict[str, Basis] = {"hash": "strong_key", "route": "strong_key", "name_version": "weak_name_match",
                                  "name": "weak_name_match", "ambiguous": "ambiguous_match",
                                  "unmatched": "unmatched_artifact", "grant": "grant_authority"}
_LINK_BASIS: dict[str, Basis] = {"shared_strong_key": "strong_key", "shared_resource": "shared_resource_key",
                                 "same_subject_sequence": "same_subject_sequence"}


# ---- identity -----------------------------------------------------------------------------------------------------

def _resolve(value: str | None, namespace: str | None, at: datetime, directory: Directory | None,
             subjects: Collection[str]) -> tuple[str | None, str | None, str, tuple[str, ...]]:
    """(run subject or None, account type, status, authorities). Direct sources (namespace None) name the subject."""
    if value is None:
        return None, None, "missing_alias", ()
    if namespace is None:
        return (value, None, "resolved", ()) if value in subjects else (None, None, "not_run_subject", ())
    if directory is None:
        return None, None, "unmapped_source", ()
    res = directory.resolve(value, namespace, at)
    if not isinstance(res, Resolved):
        return None, None, res.reason, ()
    if res.subject_id not in subjects:
        return None, None, "not_run_subject", ()
    return res.subject_id, res.account_type, "resolved", res.authorities


def resolve_events(events: list[NormalizedEvent], namespaces: Mapping[str, str | None], directory: Directory | None,
                   subjects: Collection[str], cfg: GraphConfig) -> pl.DataFrame:
    """`namespaces`: source -> identity namespace, None for direct sources. Sources missing from it are unmapped."""
    rules = {(r.source_id, a) for r in cfg.interactions for a in r.actions}
    cols: dict[str, list] = defaultdict(list)
    for e in events:
        ns = namespaces.get(e.source_id, "")
        mapped = e.source_id in namespaces
        sid, acct, status, auth = (_resolve(e.subject_ref, ns, e.timestamp, directory, subjects) if mapped
                                   else (None, None, "unmapped_source", ()))
        cols["resolved_subject"].append(sid)
        cols["account_type"].append(acct)
        cols["resolution_status"].append(status)
        cols["identity_basis"].append(None if sid is None else
                                      "direct_subject_reference" if ns is None else "directory_authority")
        cols["authority"].append("|".join(auth) or None)
        interaction = mapped and (e.source_id, e.action) in rules
        cp = _resolve(e.resource, ns, e.timestamp, directory, subjects) if interaction else (None, None, None, ())
        cols["interaction"].append(interaction)
        cols["counterpart_subject"].append(cp[0])
    return to_frame(events).with_columns(
        resolved_subject=pl.Series(cols["resolved_subject"], dtype=pl.String()),
        account_type=pl.Series(cols["account_type"], dtype=pl.String()),
        resolution_status=pl.Series(cols["resolution_status"], dtype=pl.String()),
        identity_basis=pl.Series(cols["identity_basis"], dtype=pl.String()),
        authority=pl.Series(cols["authority"], dtype=pl.String()),
        interaction=pl.Series(cols["interaction"], dtype=pl.Boolean()),
        counterpart_subject=pl.Series(cols["counterpart_subject"], dtype=pl.String()))


# ---- accumulation -------------------------------------------------------------------------------------------------

@dataclass
class _Span:
    first: datetime | None = None
    last: datetime | None = None
    records: int = 0

    def add(self, at: datetime, n: int = 1) -> None:
        self.first = at if self.first is None else min(self.first, at)
        self.last = at if self.last is None else max(self.last, at)
        self.records += n


@dataclass
class _Node(_Span):
    kind: NodeKind = "account"
    label: str | None = None
    account_types: set[str] = field(default_factory=set)
    holders: dict[str, _Span] = field(default_factory=dict)  # "acct:<id>" or "other:<ref>" -> span
    others: set[str] = field(default_factory=set)
    unattributed: int = 0


@dataclass
class _Edge(_Span):
    period: Interval | None = None  # fixed period (grants), else first/last
    sources: set[str] = field(default_factory=set)
    refs: list[EventRef] = field(default_factory=list)
    truncated: bool = False
    counted: bool = True
    authorities: set[str] = field(default_factory=set)
    note: str | None = None


class _Builder:
    def __init__(self, cfg: GraphConfig, salt: str, derived_from: Mapping[str, str], subjects: Collection[str],
                 interval: Interval):
        self.cfg, self.salt, self.derived_from, self.subjects = cfg, salt, derived_from, frozenset(subjects)
        self.interval = interval
        self.nodes: dict[str, _Node] = {}
        self.edges: dict[tuple[str, str, str, str], _Edge] = {}  # (kind, source, target, basis)
        self.agents: set[str] = set()
        self.other_interactions = 0

    def digest(self, kind: str, value: str) -> str:
        return hashlib.sha256(f"{self.salt}|{kind}|{value}".encode()).hexdigest()[:16]

    def account(self, subject: str) -> str:
        nid = f"{'agent' if subject in self.agents else 'acct'}:{subject}"
        self.nodes.setdefault(nid, _Node(kind="agent" if subject in self.agents else "account", label=subject))
        return nid

    def keyed(self, kind: NodeKind, value: str | None, fold: bool) -> str | None:
        if value is None or not (v := value.strip()):
            return None
        v = v.casefold() if fold else v
        nid = f"{kind[:3]}:{self.digest(kind, v)}"
        self.nodes.setdefault(nid, _Node(kind=kind, label=v))
        return nid

    def edge(self, kind: EdgeKind, src: str, dst: str, basis: Basis, at: datetime | None = None,
             ref: EventRef | None = None, sources: Iterable[str] = (), authorities: Iterable[str] = (),
             period: Interval | None = None, n: int | None = 1, refs: Iterable[EventRef] = (),
             truncated: bool = False, note: str | None = None) -> None:
        e = self.edges.setdefault((kind, src, dst, basis), _Edge())
        if period is not None:
            e.period = period if e.period is None else Interval(start=min(e.period.start, period.start),
                                                                end=max(e.period.end, period.end))
        if at is not None:
            e.add(at, n or 0)
        elif n is not None:
            e.records += n
        if n is None:
            e.counted = False
        e.sources.update(sources)
        e.authorities.update(authorities)
        e.note = e.note or note
        for r in ([ref] if ref else []) + list(refs):
            if r in e.refs:
                continue
            if len(e.refs) < self.cfg.max_refs:
                e.refs.append(r)
            else:
                e.truncated = True
        e.truncated = e.truncated or truncated

    # -- inputs --

    def events(self, frame: pl.DataFrame) -> dict[tuple, tuple[str | None, str | None]]:
        """Adds event-derived nodes and edges; returns record key -> (device node, resource node)."""
        named: dict[tuple, tuple[str | None, str | None]] = {}
        for row in frame.iter_rows(named=True):
            at, src = row["ts_utc"], row["source_id"]
            ref = EventRef(source_id=src, source_event_id=row["source_event_id"], raw_locator=row["raw_locator"])
            subj = row["resolved_subject"] if row["resolved_subject"] in self.subjects else None
            interaction = bool(row.get("interaction"))
            dev = self.keyed("device", row["device_ref"], self.cfg.fold_device_case)
            res = None if interaction else self.keyed("resource", row["resource"], self.cfg.fold_resource_case)
            for key in ((src, "id", row["source_event_id"]), (src, "loc", row["raw_locator"])):
                if key[2] is not None:
                    named[key] = (dev, res)
            holder = f"other:{row['subject_ref']}|{row['resolution_status']}"
            if subj is not None:
                acct = self.account(subj)
                node = self.nodes[acct]
                node.add(at)
                if row.get("account_type"):
                    node.account_types.add(row["account_type"])
                holder = acct
                basis: Basis = row["identity_basis"]
                auth = (row.get("authority") or "").split("|") if row.get("authority") else ()
                if interaction:
                    cp = row.get("counterpart_subject")
                    if cp in self.subjects and cp != subj:
                        self.edge("interacted", acct, self.account(cp), "configured_direct_interaction", at, ref,
                                  (src,), auth, note=next(r.note for r in self.cfg.interactions if r.source_id == src
                                                       and row["action"] in r.actions))
                    elif cp != subj:
                        self.other_interactions += 1  # counterpart outside the run or unresolved: count only
                if dev:
                    self.edge("used_on", acct, dev, basis, at, ref, (src,), auth)
                if res:
                    self.edge("accessed", acct, res, basis, at, ref, (src,), auth)
            for nid in (dev, res):
                if nid:
                    node = self.nodes[nid]
                    node.add(at)
                    node.holders.setdefault(holder, _Span()).add(at)
                    if subj is None:
                        node.unattributed += 1
                        node.others.add(holder)
            if dev and res:
                self.edge("resource_on_device", dev, res, "same_record", at, ref, (src,))
        return named

    def aigov(self, review: AIReview) -> None:
        for ev in review.evidence:
            m = ev.model
            key = (f"cat:{m.catalog_id}" if m.catalog_id else
                   "obs:" + self.digest("model", m.model_dump_json()))
            label = m.catalog_id or "@".join(x for x in (m.model, m.version) if x) or m.route or m.sha256
            mid = f"model:{key}"
            model = self.nodes.setdefault(mid, _Node(kind="model", label=label))
            period = ev.effective or (Interval(start=ev.first_seen, end=ev.last_seen + _TICK)
                                      if ev.first_seen and ev.last_seen else None)
            note = None
            if period is None:
                period, note = review.interval, "times not stated by the evidence: the review interval"
            if ev.first_seen:
                model.add(ev.first_seen, ev.record_count or 0)
            if ev.last_seen:
                model.add(ev.last_seen, 0)
            if ev.subject_id not in self.subjects:
                model.unattributed += ev.record_count or 1
                continue
            acct = self.account(ev.subject_id)
            p = ev.provenance
            srcs = [p.source_id] if p.source_id else []
            self.edge(ev.state, acct, mid, _MATCH_BASIS[ev.match_basis], period=period, n=ev.record_count,
                      sources=srcs, authorities=[p.authority] if p.authority else (), refs=p.refs,
                      truncated=p.refs_truncated, note=note)
            for principal in ev.on_behalf_of:
                if principal in self.subjects and principal != ev.subject_id:
                    self.edge("acted_for", acct, self.account(principal), "delegation_authority", period=period,
                              n=ev.record_count, sources=srcs, refs=p.refs, truncated=p.refs_truncated)
                elif principal not in self.subjects:
                    self.nodes[acct].others.add(f"principal:{principal}")

    def correlations(self, results: Iterable[Correlation], named: Mapping[tuple, tuple[str | None, str | None]]
                     ) -> None:
        for result in results:
            for chain in result.chains:
                ids: dict[str, str] = {}
                for o in chain.observations:
                    oid = "obs:" + self.digest("observation", "|".join(sorted(
                        f"{r.source_id}/{r.source_event_id}/{r.raw_locator}" for r in o.refs)))
                    ids[o.obs_id] = oid
                    if oid in self.nodes:  # the same observation in another stored summary
                        continue
                    self.nodes[oid] = _Node(kind="observation")
                    self.nodes[oid].add(o.at, len(o.refs))
                    if o.subject_id in self.subjects:
                        self.edge("recorded_for", oid, self.account(o.subject_id), "same_record", o.at,
                                  refs=o.refs, sources=o.source_ids, n=len(o.refs))
                    for r in o.refs:
                        found = named.get((r.source_id, "id", r.source_event_id)) or named.get(
                            (r.source_id, "loc", r.raw_locator))
                        for kind, nid in zip(("names_device", "names_resource"), found or (), strict=False):
                            if nid:
                                self.edge(kind, oid, nid, "same_record", o.at, r, (r.source_id,))
                obs = {o.obs_id: o for o in chain.observations}
                for lk in chain.links:
                    a, b = obs[lk.earlier], obs[lk.later]
                    labels = ", ".join(dict.fromkeys(k.label for k in lk.keys))
                    self.edge("linked", ids[a.obs_id], ids[b.obs_id], _LINK_BASIS[lk.strength],
                              period=Interval(start=a.at, end=b.at + _TICK), n=None, refs=a.refs + b.refs,
                              sources=a.source_ids + b.source_ids,
                              note=f"share {labels}; order {lk.order}; sources independent: "
                                   f"{'yes' if lk.independent else 'no'}")

    # -- output --

    def ownership(self, node: _Node) -> tuple[Ownership | None, Interval | None]:
        if node.kind not in ("device", "resource"):
            return None, None
        spans = list(node.holders.values())
        if len(spans) <= 1:
            return "single", None
        overlaps = [(max(a.first, b.first), min(a.last, b.last)) for a, b in combinations(spans, 2)
                    if a.first <= b.last and b.first <= a.last]
        if not overlaps:
            return "sequential", None
        return "shared", Interval(start=min(o[0] for o in overlaps), end=max(o[1] for o in overlaps) + _TICK)

    def graph(self, inputs: Inputs) -> Graph:
        nodes, shared, owner = [], [], {}
        for nid in sorted(self.nodes):
            n = self.nodes[nid]
            own, overlap = self.ownership(n)
            owner[nid] = own
            accounts = tuple(sorted(h for h in n.holders if not h.startswith("other:")))
            nodes.append(Node(node_id=nid, kind=n.kind, label=n.label, first_seen=n.first, last_seen=n.last,
                              records=n.records, account_types=tuple(sorted(n.account_types)), ownership=own,
                              accounts=accounts, other_identities=len(n.others),
                              unattributed_records=n.unattributed))
            if own in ("shared", "sequential"):
                shared.append(SharedInfrastructure(node_id=nid, kind=n.kind, ownership=own, accounts=accounts,
                                                   other_identities=len(n.others), overlap=overlap))
        edges = []
        for (kind, src, dst, basis), e in sorted(self.edges.items()):
            period = e.period or Interval(start=e.first, end=e.last + _TICK)
            sources = tuple(sorted(e.sources))
            edges.append(Edge(
                edge_id="e:" + self.digest("edge", f"{kind}|{src}|{dst}|{basis}"), kind=kind, source=src,
                target=dst, period=period, source_ids=sources,
                lineages=tuple(sorted({lineage_root(s, self.derived_from) for s in sources})),
                records=e.records if e.counted else None, refs=tuple(e.refs), refs_truncated=e.truncated,
                basis=basis, authorities=tuple(sorted(e.authorities)),
                ambiguous=kind in ("used_on", "accessed") and owner.get(dst) != "single", note=e.note))
        return Graph(nodes=tuple(nodes), edges=tuple(edges), shared=tuple(shared), inputs=inputs,
                     other_interactions=self.other_interactions)


def build(frame: pl.DataFrame, cfg: GraphConfig, *, subjects: Collection[str], interval: Interval, salt: str,
          derived_from: Mapping[str, str] | None = None, review: AIReview | None = None,
          correlations: Iterable[Correlation] = (), sources: tuple[SourceRead, ...] = ()) -> Graph:
    """The case-scoped graph of one run. `subjects` are the run's approved subjects: nothing else becomes a node."""
    correlations = list(correlations)
    b = _Builder(cfg, salt, derived_from or {}, subjects, interval)
    if review is not None:
        b.agents = {ev.subject_id for ev in review.evidence
                    if ev.identity_kind == "delegated_agent" and ev.subject_id in b.subjects}
    named = b.events(frame)
    if review is not None:
        b.aigov(review)
    b.correlations(correlations, named)
    return b.graph(Inputs(sources=sources, rows=frame.height, correlation_summaries=len(correlations),
                          aigov_review=review is not None))
