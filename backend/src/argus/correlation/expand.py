"""Context expansion around an anchor (09A): link hops from the anchor's observations, bounded fan-out and depth,
connected chains in temporal order. Everything stays inside the given window (already clipped to the run scope).
"""

from collections import defaultdict
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

import polars as pl

from argus.contracts import Interval

from .links import Prepared, co_occurrences, link, prepare
from .model import (
    STRENGTH_RANK,
    Anchor,
    Chain,
    Correlation,
    CorrelationConfig,
    Counts,
    Link,
    Observation,
    SourceRead,
    Truncation,
    same_record,
)

_TICK = timedelta(microseconds=1)


def seeds(prep: Prepared, anchor: Anchor) -> list[str]:
    """Anchor observations: those holding an anchor reference; otherwise (candidate, or a finding whose references
    were not read) the anchor subject's observations inside the anchor period."""
    hit = [o.obs_id for o in prep.observations if any(same_record(a, r) for a in anchor.refs for r in o.refs)]
    if hit or anchor.kind == "event":
        return hit
    return [o.obs_id for o in prep.observations if anchor.period.contains(o.at) and (
        anchor.subject_id is None or o.subject_id == anchor.subject_id
        or anchor.subject_id in prep.raw_subjects[o.obs_id])]


def _independent(observations: list[Observation]) -> int:
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent.setdefault(x, x) != x:
            x = parent[x]
        return x

    for o in observations:
        first, *rest = (find(lin) for lin in o.lineages)
        for r in rest:
            parent[find(r)] = first
    return len({find(x) for x in parent})


def expand(prep: Prepared, links: list[Link], start: list[str], cfg: CorrelationConfig
           ) -> tuple[list[Chain], int, bool, bool]:
    """(chains, links followed, fan-out truncated, depth truncated)."""
    adj: dict[str, list[Link]] = defaultdict(list)
    for lk in links:
        adj[lk.earlier].append(lk)
        adj[lk.later].append(lk)
    depth = {s: 0 for s in start}
    followed: dict[str, Link] = {}
    frontier, fan_cut, depth_cut = list(start), False, False
    while frontier:
        nxt = []
        for node in frontier:
            ranked = sorted(adj[node], key=lambda lk: (STRENGTH_RANK[lk.strength], lk.delta_seconds, lk.link_id))
            if depth[node] >= cfg.max_depth:
                depth_cut = depth_cut or any(lk.link_id not in followed for lk in ranked)
                continue
            fan_cut = fan_cut or len(ranked) > cfg.max_fan_out
            for lk in ranked[:cfg.max_fan_out]:
                followed[lk.link_id] = lk
                other = lk.later if lk.earlier == node else lk.earlier
                if other not in depth:
                    depth[other] = depth[node] + 1
                    nxt.append(other)
        frontier = nxt
    parent = {n: n for n in depth}

    def find(x: str) -> str:
        while parent[x] != x:
            x = parent[x]
        return x

    for lk in followed.values():
        parent[find(lk.later)] = find(lk.earlier)
    members: dict[str, list[Observation]] = defaultdict(list)
    for n in depth:
        members[find(n)].append(prep.by_id[n])
    chains = []
    for obs in members.values():
        obs.sort(key=lambda o: (o.at, int(o.obs_id[4:])))
        ids = {o.obs_id for o in obs}
        chains.append(Chain(
            chain_id="", observations=tuple(obs),
            links=tuple(sorted((lk for lk in followed.values() if lk.earlier in ids),
                               key=lambda lk: (prep.by_id[lk.earlier].at, lk.link_id))),
            anchored=tuple(o.obs_id for o in obs if o.obs_id in start),
            span=Interval(start=obs[0].at, end=obs[-1].at + _TICK), independent_lineages=_independent(obs)))
    chains.sort(key=lambda c: (c.span.start, c.observations[0].obs_id))
    chains = [c.model_copy(update={"chain_id": f"chain-{i}"}) for i, c in enumerate(chains, 1)]
    return chains, len(followed), fan_cut, depth_cut


def correlate(frame: pl.DataFrame, anchor: Anchor, window: Interval, cfg: CorrelationConfig,
              derived_from: Mapping[str, str], *, salt: str, window_clipped: bool = False,
              co_occurrence: bool = False, sources: tuple[SourceRead, ...] = ()) -> Correlation:
    """Links and chains around `anchor` from the frame rows inside `window` (rows outside are ignored)."""
    inside = frame.filter((pl.col("ts_utc") >= window.start) & (pl.col("ts_utc") < window.end))
    prep = prepare(inside, cfg, derived_from)
    linked = link(prep, cfg, salt)
    chains, followed, fan_cut, depth_cut = expand(prep, linked.links, seeds(prep, anchor), cfg)
    co, co_cut = co_occurrences(prep, linked.links, cfg) if co_occurrence else (None, False)
    present = set(inside["source_id"].drop_nulls().unique()) | {s.source_id for s in sources}
    return Correlation(
        anchor=anchor, window=window, window_clipped=window_clipped,
        counts=Counts(rows=prep.rows, duplicates_removed=prep.duplicates_removed,
                      copies_collapsed=prep.copies_collapsed, observations=len(prep.observations),
                      links=len(linked.links), links_followed=followed, chains=len(chains),
                      unlinked_skew_unset=linked.unlinked_skew_unset, unlinked_uncertain=linked.unlinked_uncertain),
        chains=tuple(chains), co_occurrences=None if co is None else tuple(co),
        truncation=Truncation(retrieval=any(s.state == "truncated" for s in sources), fan_out=fan_cut,
                              depth=depth_cut, co_occurrence=co_cut),
        sources=sources, unconfigured_sources=tuple(sorted(present - cfg.clock_skew_seconds.keys())),
        computed_at=datetime.now(UTC))
