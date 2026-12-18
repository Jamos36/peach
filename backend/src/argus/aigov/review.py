"""12A review: catalog versions and effective grants joined to repository, file, process, gateway and agent-session
observations, as five distinct evidence states per subject x model.

A state is "observed" only from its own kind of evidence, "not_observed" only when every declared source able to see
it was examined for the whole interval for that subject, and "unknown" otherwise. No scores, no threat labels.
"""

from collections import defaultdict
from collections.abc import Collection, Iterable, Sequence
from datetime import datetime
from typing import Literal

import polars as pl

from argus.adapters.common import MappingNotApproved
from argus.contracts import Contract, CoverageRecord, CoverageState, EventRef, Interval, UtcDatetime
from argus.identity import Directory
from argus.identity.scope import _gaps, _merge

from .catalog import CatalogEntry, DelegationRecord, GrantRecord, ModelCatalog
from .observe import COVERED_BY, GROUPS, STATE_OF, STATES, EvidenceState, ObservationMapping, anchored

IdentityKind = Literal["user", "service", "delegated_agent", "unresolved"]
MatchBasis = Literal["hash", "route", "name_version", "name", "ambiguous", "unmatched", "grant"]
StateValue = Literal["observed", "not_observed", "unknown"]
_STRENGTH = {"hash": "strong", "route": "strong", "name_version": "weak", "name": "weak", "ambiguous": "none",
             "unmatched": "none", "grant": "strong"}  # grant: the grant names the catalog entry, repository or route


class ModelRef(Contract):
    """A catalog entry (catalog_id set) or, when unmatched, the artifact as the records described it."""

    catalog_id: str | None = None
    model: str | None = None
    version: str | None = None
    sha256: str | None = None
    route: str | None = None


class Observed(Contract):
    """What the records themselves said about the artifact (inert text from normalized fields)."""

    sha256: str | None = None
    model: str | None = None
    version: str | None = None
    route: str | None = None


class EvidenceProvenance(Contract):
    source_id: str | None = None
    rule_id: str | None = None
    observation_mapping: str | None = None
    event_mapping_versions: tuple[str, ...] = ()
    refs: tuple[EventRef, ...] = ()
    refs_truncated: bool = False
    authority: str | None = None  # grants: the grant export/view
    grant: GrantRecord | None = None
    via_group: str | None = None


class AIEvidence(Contract):
    state: EvidenceState
    subject_id: str | None  # None when the record's identity did not resolve
    identity_kind: IdentityKind | None  # None for grants (they name a subject, not an acting account)
    resolution_status: str
    on_behalf_of: tuple[str, ...] = ()  # delegated agents: principals in effect when observed
    model: ModelRef
    observed: Observed = Observed()
    match_basis: MatchBasis
    match_strength: Literal["strong", "weak", "none"]
    hash_conflict: bool = False  # matched by name, but the record's hash is not one the catalog lists
    candidates: tuple[str, ...] = ()  # ambiguous matches: every catalog_id that fit
    category: str | None = None
    device_ref: str | None = None
    runtime: str | None = None  # process name for executed evidence
    first_seen: UtcDatetime | None = None
    last_seen: UtcDatetime | None = None
    record_count: int | None = None
    effective: Interval | None = None  # grants: effective window clipped to the review interval
    provenance: EvidenceProvenance


class AISummary(Contract):
    subject_id: str
    identity_kinds: tuple[IdentityKind, ...]
    model: ModelRef
    states: dict[EvidenceState, StateValue]
    basis: dict[EvidenceState, str]  # why each state has its value (coverage basis)


class ReviewCounts(Contract):
    rows_in_scope: int  # rows of declared sources inside the interval
    classified_rows: int
    unclassified_rows: int
    unresolved_rows: int  # classified rows whose identity did not resolve


class AIReview(Contract):
    interval: Interval
    catalog_version: str
    observation_mapping: str
    evidence: tuple[AIEvidence, ...]
    summaries: tuple[AISummary, ...]
    counts: ReviewCounts


# ---- matching ---------------------------------------------------------------------------------------------------

class _Index:
    def __init__(self, catalog: ModelCatalog):
        self.by_id = {e.catalog_id: e for e in catalog.entries}
        self.hash, self.route, self.nv, self.name = (defaultdict(list) for _ in range(4))
        for e in catalog.entries:
            for h in e.sha256:
                self.hash[h].append(e)
            for r in e.routes:
                self.route[r].append(e)
            self.nv[(e.model, e.version)].append(e)
            self.name[e.model].append(e)

    def match(self, o: Observed) -> tuple[CatalogEntry | None, MatchBasis, tuple[str, ...], bool]:
        tries = [("hash", o.sha256 and self.hash.get(o.sha256.lower())), ("route", o.route and self.route.get(o.route))]
        if o.model:
            tries.append(("name_version", self.nv.get((o.model, o.version))) if o.version
                         else ("name", self.name.get(o.model)))
        for basis, found in tries:
            if found and len(found) == 1:
                return found[0], basis, (), basis.startswith("name") and bool(o.sha256)
            if found:
                return None, "ambiguous", tuple(sorted(e.catalog_id for e in found)), False
        return None, "unmatched", (), False


def _ref(entry: CatalogEntry | None, o: Observed) -> ModelRef:
    if entry:
        return ModelRef(catalog_id=entry.catalog_id, model=entry.model, version=entry.version)
    return ModelRef(**o.model_dump())


# ---- classification ---------------------------------------------------------------------------------------------

def _classify(rows: pl.DataFrame, mapping: ObservationMapping) -> pl.DataFrame:
    """First matching rule per row: adds rule_id, category and the named resource groups."""
    parts, rest = [], rows
    for rule in mapping.rules:
        cond = pl.col("source_id") == rule.source_id
        for col, p in (("action", rule.action_pattern), ("resource", rule.resource_pattern),
                       ("process_name", rule.process_name_pattern)):
            if p is not None:
                cond &= pl.col(col).str.contains(anchored(p)).fill_null(False)
        hit, rest = rest.filter(cond), rest.filter(~cond)
        groups = set(pl.Series([], dtype=pl.String).str.extract_groups(anchored(rule.resource_pattern))
                     .struct.fields) & GROUPS if rule.resource_pattern else set()
        extracted = pl.col("resource").str.extract_groups(anchored(rule.resource_pattern)) if groups else None
        parts.append(hit.with_columns(
            rule_id=pl.lit(rule.id), category=pl.lit(rule.category),
            **{g: extracted.struct.field(g) if g in groups else pl.lit(None, pl.String) for g in sorted(GROUPS)}))
    return pl.concat(parts) if parts else rows.clear().with_columns(
        rule_id=pl.lit(None, pl.String), category=pl.lit(None, pl.String),
        **{g: pl.lit(None, pl.String) for g in sorted(GROUPS)})


def _identity(hits: pl.DataFrame, delegations: Sequence[DelegationRecord]) -> pl.DataFrame:
    utc = hits.schema["ts_utc"]
    d = pl.DataFrame([(r.agent_subject_id, r.principal_subject_id, r.effective_from, r.effective_to)
                      for r in delegations],
                     schema={"resolved_subject": pl.String, "_principal": pl.String, "_from": utc, "_to": utc},
                     orient="row")
    active = (hits.select("_row", "resolved_subject", "ts_utc").join(d, on="resolved_subject")
              .filter((pl.col("_from") <= pl.col("ts_utc")) & (pl.col("_to").is_null() | (pl.col("ts_utc") < pl.col("_to"))))
              .group_by("_row").agg(on_behalf_of=pl.col("_principal").unique().sort()))
    out = hits.join(active, on="_row", how="left")
    resolved = pl.col("resolution_status") == "resolved"
    return out.with_columns(
        identity_kind=pl.when(~resolved).then(pl.lit("unresolved"))
        .when(pl.col("on_behalf_of").is_not_null()).then(pl.lit("delegated_agent"))
        .when(pl.col("account_type") == "service").then(pl.lit("service"))
        .otherwise(pl.lit("user"))
    ).with_columns(pl.col("on_behalf_of").fill_null(pl.lit([], pl.List(pl.String))))


def _observations(frame: pl.DataFrame, catalog: ModelCatalog, mapping: ObservationMapping, interval: Interval,
                  delegations: Sequence[DelegationRecord], max_refs: int) -> tuple[list[AIEvidence], ReviewCounts]:
    declared = [s.source_id for s in mapping.sources]
    rows = frame.with_row_index("_row").filter(
        pl.col("source_id").is_in(declared) & (pl.col("ts_utc") >= interval.start) & (pl.col("ts_utc") < interval.end))
    hits = _identity(_classify(rows, mapping), delegations)
    index = _Index(catalog)
    keys = ["category", "rule_id", "source_id", "resolved_subject", "resolution_status", "identity_kind",
            "on_behalf_of", "device_ref", "_runtime", *sorted(GROUPS)]
    agg = (hits.with_columns(_runtime=pl.when(pl.col("category") == "process").then(pl.col("process_name")))
           .sort("ts_utc", "_row")
           .group_by(keys, maintain_order=True)
           .agg(first=pl.col("ts_utc").min(), last=pl.col("ts_utc").max(), n=pl.len(),
                mv=pl.col("mapping_version").drop_nulls().unique().sort(),
                refs=pl.struct("source_id", "source_event_id", "raw_locator").head(max_refs)))
    out = []
    for r in agg.iter_rows(named=True):
        observed = Observed(**{g: r[g] for g in GROUPS})
        entry, basis, candidates, conflict = index.match(observed)
        out.append(AIEvidence(
            state=STATE_OF[r["category"]], subject_id=r["resolved_subject"], identity_kind=r["identity_kind"],
            resolution_status=r["resolution_status"], on_behalf_of=tuple(r["on_behalf_of"]),
            model=_ref(entry, observed), observed=observed, match_basis=basis, match_strength=_STRENGTH[basis],
            hash_conflict=conflict, candidates=candidates, category=r["category"], device_ref=r["device_ref"],
            runtime=r["_runtime"], first_seen=r["first"], last_seen=r["last"], record_count=r["n"],
            provenance=EvidenceProvenance(
                source_id=r["source_id"], rule_id=r["rule_id"], observation_mapping=mapping.mapping_version,
                event_mapping_versions=tuple(r["mv"]), refs=tuple(EventRef(**x) for x in r["refs"]),
                refs_truncated=r["n"] > max_refs)))
    counts = ReviewCounts(rows_in_scope=rows.height, classified_rows=hits.height,
                          unclassified_rows=rows.height - hits.height,
                          unresolved_rows=hits.filter(pl.col("identity_kind") == "unresolved").height)
    return out, counts


# ---- grants -----------------------------------------------------------------------------------------------------

def _clip(*windows: tuple[datetime, datetime | None]) -> Interval | None:
    start = max(s for s, _ in windows)
    ends = [e for _, e in windows if e is not None]
    return Interval(start=start, end=min(ends)) if ends and start < min(ends) else None


def _authorized(grants: Sequence[GrantRecord], catalog: ModelCatalog, interval: Interval, subjects: Collection[str],
                directory: Directory | None) -> list[AIEvidence]:
    out = []
    iv = (interval.start, interval.end)
    for g in grants:
        targets = [e for e in catalog.entries
                   if (g.target_kind, g.target) in {("model", e.catalog_id), ("repository", e.repository),
                                                    *(("route", r) for r in e.routes)}]
        if g.principal_kind == "subject":
            holders = [(g.principal, None, (g.effective_from, g.effective_to))]
        else:
            holders = [(m.subject_id, g.principal, (m.effective_from, m.effective_to))
                       for m in directory.memberships if m.group == g.principal]
        for subject, group, window in holders:
            effective = _clip(iv, (g.effective_from, g.effective_to), window)
            if subject not in subjects or effective is None:
                continue
            out += [AIEvidence(state="authorized", subject_id=subject, identity_kind=None,
                               resolution_status="resolved", model=_ref(e, Observed()),
                               match_basis="grant", match_strength="strong",
                               effective=effective,
                               provenance=EvidenceProvenance(authority=g.authority, grant=g, via_group=group))
                    for e in targets]
    return out


# ---- summaries --------------------------------------------------------------------------------------------------

def _complete(coverage: Sequence[CoverageRecord], source_id: str, subject: str, interval: Interval) -> bool:
    recs = [c for c in coverage if c.source_id == source_id and c.subject_ref in (subject, None)
            and c.interval.start < interval.end and interval.start < c.interval.end]
    if any(c.state is not CoverageState.examined for c in recs):
        return False
    spans = _merge((c.interval.start, c.interval.end) for c in recs)
    return not _gaps(spans, interval.start, interval.end)


def _state(state: EvidenceState, seen: set[str], subject: str, entry: CatalogEntry | None,
           mapping: ObservationMapping, coverage: Sequence[CoverageRecord], interval: Interval,
           grants_loaded: bool) -> tuple[StateValue, str]:
    if state in seen:
        return "observed", "observed"
    if state == "authorized":
        if not grants_loaded:
            return "unknown", "grants_not_loaded"
        return ("not_observed", "grants_loaded") if entry else ("unknown", "catalog_unmatched")
    sources = [s for s in mapping.sources if s.category in COVERED_BY[state]]
    if state == "transferred":
        if entry is None or entry.repository is None:
            return "unknown", "repository_unknown"
        sources = [s for s in sources if entry.repository in s.repositories]
        if not sources:
            return "unknown", "no_source_for_repository"
    if not sources:
        return "unknown", "no_source_configured"
    incomplete = [s.source_id for s in sources if not _complete(coverage, s.source_id, subject, interval)]
    if incomplete:
        return "unknown", "incomplete_coverage:" + ",".join(incomplete)
    return "not_observed", "covered:" + ",".join(s.source_id for s in sources)


def review(frame: pl.DataFrame, catalog: ModelCatalog, mapping: ObservationMapping, interval: Interval,
           coverage: Iterable[CoverageRecord], *, grants: Sequence[GrantRecord] | None = None,
           directory: Directory | None = None, delegations: Sequence[DelegationRecord] = (),
           subjects: Collection[str] | None = None, max_refs: int = 100) -> AIReview:
    """`frame`: pipeline event frame after identity.resolve_frame. `coverage`: records whose subject_ref is the
    resolved subject_id (or None for source-wide). `grants` None means no grant source was loaded (authorized
    stays unknown). Grants yield evidence only for `subjects`, default the subjects observed in `frame`."""
    if not (mapping.approved and mapping.approved_by):
        raise MappingNotApproved(f"observation mapping {mapping.mapping_version} is not approved")
    if grants and directory is None and any(g.principal_kind == "group" for g in grants):
        raise ValueError("group grants need the directory's memberships")
    coverage = tuple(coverage)
    evidence, counts = _observations(frame, catalog, mapping, interval, delegations, max_refs)
    seen_subjects = {e.subject_id for e in evidence if e.subject_id}
    evidence += _authorized(grants or (), catalog, interval, set(subjects) if subjects is not None else seen_subjects,
                            directory)

    by_id = {e.catalog_id: e for e in catalog.entries}
    pairs: dict[tuple[str, ModelRef], list[AIEvidence]] = defaultdict(list)
    for e in evidence:
        if e.subject_id:
            pairs[(e.subject_id, e.model)].append(e)
    summaries = []
    for (subject, model), items in sorted(pairs.items(), key=lambda kv: (kv[0][0], kv[0][1].model_dump_json())):
        seen = {e.state for e in items}
        entry = by_id.get(model.catalog_id) if model.catalog_id else None
        results = {s: _state(s, seen, subject, entry, mapping, coverage, interval, grants is not None) for s in STATES}
        summaries.append(AISummary(
            subject_id=subject, model=model,
            identity_kinds=tuple(sorted({e.identity_kind for e in items if e.identity_kind})),
            states={s: v for s, (v, _) in results.items()}, basis={s: b for s, (_, b) in results.items()}))
    evidence.sort(key=lambda e: (e.subject_id or "", e.state, e.first_seen or e.effective.start, e.model.model_dump_json()))
    return AIReview(interval=interval, catalog_version=catalog.version, observation_mapping=mapping.mapping_version,
                    evidence=tuple(evidence), summaries=tuple(summaries), counts=counts)
