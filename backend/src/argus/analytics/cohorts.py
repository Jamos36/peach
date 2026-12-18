"""Optional behavior-derived peer context (06C). Inside one run only: peers are other subjects of the same run and
source, taken from the frames this job already holds; nothing is fetched to build them, so scope is never widened.

Peer sets (per source x subject), from observed behavior only (no job title, department or role input):
    profile     per profile feature/key, the median of the subject's covered-day values, kept when it has
                >= min_covered_days of them (keyed counts and rates are zero on covered detailed days without the
                key; an action rate with 0 events stays unavailable)
    scaling     per source and profile feature, median/MAD across the profiled subjects; z = 0.6745 (x - m) / MAD;
                a feature with MAD 0 is dropped (it cannot separate subjects) and counted as a limitation
    distance    mean |z_a - z_b| over the features both have, needs >= min_shared_features
    peers       the k nearest subjects with distance <= max_distance, ties by subject id (deterministic)
    eligibility eligible (k peers) | limited (1..k-1 peers) | ineligible, with reasons: insufficient_coverage,
                no_profile_features, too_few_subjects (< min_subjects profiled subjects in the source),
                no_peer_within_distance

Peer comparisons (beside each individual value of an eligible subject, never replacing or changing it):
    the same source, day, feature and key of each peer; peers whose day is a gap or whose value is unavailable are
    listed with the reason and excluded. n = compared peers.
        n == 0                   -> no_covered_peers
        n < min_peer_support     -> limited_peer_support  (peer median and absolute difference only)
        peer MAD == 0            -> flat_peers            (absolute difference only)
        otherwise                -> scored                robust_z = 0.6745 (value - peer median) / peer MAD
Without config.cohorts nothing here runs and individual results are unchanged.
"""

import math
from dataclasses import dataclass
from datetime import UTC, datetime, time
from enum import StrEnum
from typing import Literal

import polars as pl
from pydantic import NonNegativeInt

from argus.contracts import Contract, Interval

from .baseline import Z_SCALE, Analysis
from .daily import DAY
from .records import CohortConfig, Feature

METHOD = "knn_median_mad_l1"
PROFILE = (Feature.events, Feature.unique_resources, Feature.distinct_applications, Feature.action_rate,
           Feature.command_family_events)
_KEYED = (Feature.action_rate.value, Feature.command_family_events.value)
_ROW = ["source_id", "subject_ref", "day", "feature", "key"]


class Peer(Contract):
    subject_ref: str
    distance: float
    shared_features: NonNegativeInt


class PeerSet(Contract):
    source_id: str
    subject_ref: str
    eligibility: Literal["eligible", "limited", "ineligible"]
    reasons: tuple[str, ...] = ()  # why ineligible or limited
    method: str = METHOD
    covered_days: NonNegativeInt
    profile_features: tuple[str, ...] = ()  # "feature" or "feature:key", after scaling
    comparable_subjects: NonNegativeInt  # profiled subjects of this run and source, the subject included
    size: NonNegativeInt
    peers: tuple[Peer, ...] = ()
    limitations: tuple[str, ...] = ()


class PeerLabel(StrEnum):
    scored = "scored"
    flat_peers = "flat_peers"
    limited_peer_support = "limited_peer_support"
    no_covered_peers = "no_covered_peers"


class PeerGap(Contract):
    subject_ref: str
    reason: str  # the peer's gap reason, its unavailability reason, or no_value


class PeerComparison(Contract):
    """Peer context of one individual value (source x subject x day x feature x key). Shown beside it only."""

    source_id: str
    subject_ref: str
    period: Interval
    feature: Feature
    key: str | None = None
    value: float
    eligibility: Literal["eligible", "limited"]
    peer_set_size: NonNegativeInt
    comparable_subjects: NonNegativeInt
    peer_support: NonNegativeInt  # peers with a value that day
    coverage_share: float  # peer_support / peer_set_size
    peers_compared: tuple[str, ...]
    peers_excluded: tuple[PeerGap, ...] = ()
    peer_median: float | None = None
    peer_mad: float | None = None
    robust_z: float | None = None
    abs_diff: float | None = None
    label: PeerLabel
    limitations: tuple[str, ...] = ()


@dataclass(frozen=True)
class CohortResult:
    peer_sets: tuple[PeerSet, ...]
    comparisons: tuple[PeerComparison, ...]


def _complete(analysis: Analysis) -> pl.DataFrame:
    """Values plus the zero rows of keyed features on covered detailed days without the key (internal use)."""
    c = pl.col
    v = analysis.values.select(*_ROW, "value", "reason")
    keys = v.filter(c("feature").is_in(_KEYED)).select("source_id", "feature", "key").unique()
    detailed = analysis.days.filter(c("detailed")).select("source_id", "subject_ref", "day", "events")
    zero = (keys.join(detailed, on="source_id").join(v, on=_ROW, how="anti", nulls_equal=True)
            .with_columns(value=pl.when((c("feature") != Feature.action_rate.value) | (c("events") > 0))
                          .then(pl.lit(0.0)),
                          reason=pl.when((c("feature") == Feature.action_rate.value) & (c("events") == 0))
                          .then(pl.lit("zero_denominator")).otherwise(pl.lit(None, pl.String())))
            .select(*_ROW, "value", "reason"))
    return pl.concat([v, zero.cast(v.schema)])


def _peer_sets(analysis: Analysis, full: pl.DataFrame, cfg: CohortConfig) -> list[PeerSet]:
    c = pl.col
    covered = (analysis.days.group_by("source_id", "subject_ref")
               .agg(covered_days=c("covered").sum().cast(pl.Int64)))
    ok = covered.filter(c("covered_days") >= cfg.min_covered_days)
    dim = pl.when(c("key").is_null()).then(c("feature")).otherwise(pl.concat_str(c("feature"), pl.lit(":"), c("key")))
    prof = (full.filter(c("feature").is_in([f.value for f in PROFILE]) & c("value").is_not_null())
            .join(ok.select("source_id", "subject_ref"), on=["source_id", "subject_ref"], how="semi")
            .with_columns(dim=dim).group_by("source_id", "subject_ref", "dim")
            .agg(x=c("value").median(), n=pl.len()).filter(c("n") >= cfg.min_covered_days))
    scale = prof.group_by("source_id", "dim").agg(m=c("x").median(), s=(c("x") - c("x").median()).abs().median())
    flat = dict(scale.filter(c("s") == 0).group_by("source_id").agg(n=pl.len()).iter_rows())
    z = (prof.join(scale.filter(c("s") > 0), on=["source_id", "dim"])
         .with_columns(z=Z_SCALE * (c("x") - c("m")) / c("s")).select("source_id", "subject_ref", "dim", "z"))
    dims: dict[tuple[str, str], list[str]] = {}
    for s, subj, d in z.sort("dim").select("source_id", "subject_ref", "dim").iter_rows():
        dims.setdefault((s, subj), []).append(d)
    pairs = (z.join(z, on=["source_id", "dim"], suffix="_p").filter(c("subject_ref") != c("subject_ref_p"))
             .group_by("source_id", "subject_ref", "subject_ref_p")
             .agg(shared=pl.len().cast(pl.Int64), distance=(c("z") - c("z_p")).abs().mean()))
    near: dict[tuple[str, str], list[Peer]] = {}
    for s, subj, peer, shared, dist in pairs.sort("source_id", "subject_ref", "distance", "subject_ref_p").iter_rows():
        if shared >= cfg.min_shared_features and math.isfinite(dist) and dist <= cfg.max_distance:
            near.setdefault((s, subj), []).append(Peer(subject_ref=peer, distance=dist, shared_features=shared))
    profiled: dict[str, int] = {}
    for s, _ in dims:
        profiled[s] = profiled.get(s, 0) + 1

    out = []
    for s, subj, n_days in covered.sort("source_id", "subject_ref").iter_rows():
        n_cmp = profiled.get(s, 0)
        limits = (f"profile_features_flat_dropped={flat[s]}",) if flat.get(s) else ()
        base = {"source_id": s, "subject_ref": subj, "covered_days": n_days, "comparable_subjects": n_cmp,
                "profile_features": tuple(dims.get((s, subj), ())), "limitations": limits}
        reason = ("insufficient_coverage" if n_days < cfg.min_covered_days
                  else "no_profile_features" if (s, subj) not in dims
                  else "too_few_subjects" if n_cmp < cfg.min_subjects
                  else "no_peer_within_distance" if not near.get((s, subj)) else None)
        if reason:
            out.append(PeerSet(eligibility="ineligible", reasons=(reason,), size=0, **base))
            continue
        peers = tuple(near[(s, subj)][: cfg.k])
        limited = len(peers) < cfg.k
        out.append(PeerSet(eligibility="limited" if limited else "eligible",
                           reasons=("fewer_peers_than_k",) if limited else (), size=len(peers), peers=peers, **base))
    return out


def _finite(x: float | None) -> float | None:
    return x if x is not None and math.isfinite(x) else None


def _comparisons(analysis: Analysis, full: pl.DataFrame, sets: list[PeerSet], cfg: CohortConfig
                 ) -> list[PeerComparison]:
    c = pl.col
    usable = {(p.source_id, p.subject_ref): p for p in sets if p.eligibility != "ineligible"}
    links = pl.DataFrame([(s, subj, peer.subject_ref) for (s, subj), p in usable.items() for peer in p.peers],
                         schema={"source_id": pl.String(), "subject_ref": pl.String(), "peer": pl.String()},
                         orient="row")
    target = analysis.values.filter(c("value").is_not_null()).select(*_ROW, "value")
    peer_vals = full.rename({"subject_ref": "peer", "value": "pv", "reason": "pv_reason"})
    peer_days = analysis.days.select("source_id", c("subject_ref").alias("peer"), "day", "covered",
                                     c("reason").alias("day_reason"))
    on = ["source_id", "peer", "day", "feature", "key"]
    x = (target.join(links, on=["source_id", "subject_ref"])
         .join(peer_vals, on=on, how="left", nulls_equal=True)
         .join(peer_days, on=["source_id", "peer", "day"], how="left")
         .with_columns(why=pl.when(c("pv").is_not_null()).then(pl.lit(None, pl.String()))
                       .when(c("covered").is_null()).then(pl.lit("not_processed"))
                       .when(~c("covered")).then(c("day_reason"))
                       .otherwise(c("pv_reason").fill_null("no_value")))
         .sort(*_ROW, "peer", nulls_last=True))
    g = x.group_by(*_ROW, "value", maintain_order=True).agg(
        n=c("pv").count().cast(pl.Int64), median=c("pv").median(),
        mad=(c("pv") - c("pv").median()).abs().median(),
        compared=c("peer").filter(c("pv").is_not_null()),
        excluded=c("peer").filter(c("pv").is_null()), why=c("why").filter(c("pv").is_null()))

    out = []
    for r in g.iter_rows(named=True):
        p = usable[(r["source_id"], r["subject_ref"])]
        n, med, mad = r["n"], _finite(r["median"]), _finite(r["mad"])
        label = (PeerLabel.no_covered_peers if n == 0 else PeerLabel.limited_peer_support
                 if n < cfg.min_peer_support else PeerLabel.flat_peers if mad == 0 else PeerLabel.scored)
        z = _finite(Z_SCALE * (r["value"] - med) / mad) if label is PeerLabel.scored else None
        if label is PeerLabel.scored and z is None:
            label = PeerLabel.flat_peers
        limits = list(p.limitations) + list(p.reasons)
        if r["excluded"]:
            limits.append(f"peers_excluded={len(r['excluded'])}")
        if 0 < n < cfg.min_peer_support:
            limits.append("peer_support_below_min")
        start = datetime.combine(r["day"], time(), UTC)
        out.append(PeerComparison(
            source_id=r["source_id"], subject_ref=r["subject_ref"], period=Interval(start=start, end=start + DAY),
            feature=r["feature"], key=r["key"], value=r["value"], eligibility=p.eligibility,
            peer_set_size=p.size, comparable_subjects=p.comparable_subjects, peer_support=n,
            coverage_share=n / p.size, peers_compared=tuple(r["compared"]),
            peers_excluded=tuple(PeerGap(subject_ref=s, reason=w) for s, w in zip(r["excluded"], r["why"],
                                                                                  strict=True)),
            peer_median=med, peer_mad=mad if n else None, robust_z=z,
            abs_diff=_finite(r["value"] - med) if med is not None else None, label=label, limitations=tuple(limits)))
    return out


def peer_context(analysis: Analysis, config: CohortConfig) -> CohortResult:
    """Peer sets for every source x subject of this analysis and peer comparisons for the values of the subjects
    with peers. Reads only `analysis` (this run's subjects); `analysis` itself is not changed."""
    full = _complete(analysis)
    sets = _peer_sets(analysis, full, config)
    return CohortResult(tuple(sets), tuple(_comparisons(analysis, full, sets, config)))
