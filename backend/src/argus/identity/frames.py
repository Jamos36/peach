"""Vectorized identity steps on pipeline event frames (columns per argus.pipeline.schema.EVENT_SCHEMA).

resolve_frame   adds identity_namespace, resolved_subject, account_type, resolution_status (same result as
                Directory.resolve at each row's ts_utc: both read the directory's constant-resolution segments)
dedup_exact     removes exact duplicates within a source, with counts
link_copies     links probable cross-source copies into copy_group (never removes them)
independent_corroboration   distinct independent source lineages behind a set of observations
"""

from collections.abc import Mapping
from datetime import timedelta

import polars as pl

from argus.contracts import Contract

from .directory import Directory, Resolved

_UTC = pl.Datetime("us", "UTC")
# Normalized content compared when a record has no source_event_id. Locators, provenance and mapping version are
# excluded: a replayed export line is the same record even when it was read from a different place or time.
CONTENT_COLUMNS = (
    "tenant", "ts_utc", "original_offset_minutes", "precision", "subject_ref", "device_ref", "action", "resource",
    "outcome", "process_name", "process_pid", "process_parent_name", "process_parent_pid",
    "process_command_line_truncated",
)
ID_KEY = ("source_id", "tenant", "source_event_id")


class ResolutionCounts(Contract):
    resolved: int
    unresolved: dict[str, int]  # reason -> rows


class DedupCounts(Contract):
    input_rows: int
    removed_by_id: int
    removed_by_content: int
    kept_rows: int


class CopyCounts(Contract):
    copy_groups: int
    linked_rows: int
    ambiguous_clusters: int  # near-coincident cross-source rows left unlinked (a source repeats inside the cluster)


def _segment_table(directory: Directory) -> pl.DataFrame:
    rows = []
    for ns, key, start, end, res in directory.all_segments():
        ok = isinstance(res, Resolved)
        rows.append((ns, key, start, end, res.subject_id if ok else None, res.account_type if ok else None,
                     "resolved" if ok else res.reason))
    schema = {"identity_namespace": pl.String(), "_key": pl.String(), "_seg_start": _UTC, "_seg_end": _UTC,
              "resolved_subject": pl.String(), "account_type": pl.String(), "_seg_status": pl.String()}
    return pl.DataFrame(rows, schema=schema, orient="row").sort("_seg_start")


def resolve_frame(frame: pl.DataFrame, directory: Directory, source_namespaces: Mapping[str, str]
                  ) -> tuple[pl.DataFrame, ResolutionCounts]:
    """Resolve subject_ref at ts_utc through the namespace of each row's source. Row order is kept."""
    ns_map = pl.DataFrame({"source_id": list(source_namespaces), "identity_namespace": list(source_namespaces.values())},
                          schema={"source_id": pl.String(), "identity_namespace": pl.String()})
    folded = list(directory.case_insensitive)
    left = (
        frame.with_row_index("_row")
        .join(ns_map, on="source_id", how="left")
        .with_columns(_key=pl.when(pl.col("identity_namespace").is_in(folded))
                      .then(pl.col("subject_ref").str.to_lowercase()).otherwise(pl.col("subject_ref")))
    )
    segs = _segment_table(directory)
    known = segs.select("identity_namespace", "_key").unique().with_columns(_known=pl.lit(True))
    out = (
        left.sort("ts_utc")
        .join_asof(segs, left_on="ts_utc", right_on="_seg_start", by=["identity_namespace", "_key"],
                   strategy="backward", check_sortedness=False)
        .join(known, on=["identity_namespace", "_key"], how="left")
    )
    inside = pl.col("_seg_start").is_not_null() & (pl.col("_seg_end").is_null() | (pl.col("ts_utc") < pl.col("_seg_end")))
    status = (
        pl.when(pl.col("subject_ref").is_null()).then(pl.lit("missing_alias"))
        .when(pl.col("identity_namespace").is_null()).then(pl.lit("unmapped_source"))
        .when(pl.col("_known").is_null()).then(pl.lit("unknown_alias"))
        .when(~inside).then(pl.lit("outside_effective_dates"))
        .otherwise(pl.col("_seg_status"))
    )
    resolved = status == "resolved"
    out = (
        out.with_columns(resolution_status=status)
        .with_columns(resolved_subject=pl.when(resolved).then(pl.col("resolved_subject")),
                      account_type=pl.when(resolved).then(pl.col("account_type")))
        .sort("_row")
        .select(*frame.columns, "identity_namespace", "resolved_subject", "account_type", "resolution_status")
    )
    by = dict(out.group_by("resolution_status").len().iter_rows())
    return out, ResolutionCounts(resolved=by.pop("resolved", 0), unresolved=dict(sorted(by.items())))


def dedup_exact(frame: pl.DataFrame) -> tuple[pl.DataFrame, DedupCounts]:
    """Keep the first of rows sharing (source_id, tenant, source_event_id); rows without an ID are duplicates only
    when every normalized content column matches within the same source. Order is kept.

    shortcut: two genuinely distinct ID-less records with identical content and timestamp precision collapse into
    one; the removed count is reported so the loss is visible.
    """
    f = frame.with_row_index("_row")
    has_id = pl.col("source_event_id").is_not_null()
    content = ["source_id", *(c for c in CONTENT_COLUMNS if c in frame.columns)]
    by_id = f.filter(has_id).unique(subset=list(ID_KEY), keep="first", maintain_order=True)
    by_content = f.filter(~has_id).unique(subset=content, keep="first", maintain_order=True)
    out = pl.concat([by_id, by_content]).sort("_row").drop("_row")
    n_id = f.filter(has_id).height
    return out, DedupCounts(input_rows=frame.height, removed_by_id=n_id - by_id.height,
                            removed_by_content=(frame.height - n_id) - by_content.height, kept_rows=out.height)


def link_copies(frame: pl.DataFrame, tolerance: timedelta) -> tuple[pl.DataFrame, CopyCounts]:
    """Link resolved rows with the same subject, action and resource whose timestamps all fall within
    `tolerance`, one row per source, two or more sources. Linked rows stay; they gain copy_group and copy_basis.
    Needs resolve_frame columns. Clusters where a source repeats are left unlinked (no guess which row is the copy).
    """
    key = ["resolved_subject", "action", "resource"]
    f = frame.with_row_index("_row")
    eligible = (pl.col("resolution_status") == "resolved") & pl.all_horizontal(pl.col(k).is_not_null() for k in key)
    e = f.filter(eligible).sort([*key, "ts_utc"])
    gap = pl.col("ts_utc").diff().over(key)
    e = e.with_columns(_cluster=(gap.is_null() | (gap > tolerance)).cum_sum())
    stats = e.group_by("_cluster").agg(
        _n=pl.len(), _sources=pl.col("source_id").n_unique(), _span=pl.col("ts_utc").max() - pl.col("ts_utc").min())
    stats = stats.with_columns(_linked=(pl.col("_n") >= 2) & (pl.col("_sources") == pl.col("_n"))
                               & (pl.col("_span") <= tolerance))
    ambiguous = stats.filter(~pl.col("_linked") & (pl.col("_sources") >= 2)).height
    groups = stats.filter("_linked").sort("_cluster").with_columns(
        copy_group=pl.int_range(1, pl.len() + 1, dtype=pl.UInt32),
        copy_basis=pl.format("same resolved subject, action and resource; {} sources within {}s", "_sources",
                             pl.lit(tolerance.total_seconds())))
    links = e.join(groups.select("_cluster", "copy_group", "copy_basis"), on="_cluster").select(
        "_row", "copy_group", "copy_basis")
    out = f.join(links, on="_row", how="left").sort("_row").drop("_row")
    return out, CopyCounts(copy_groups=groups.height, linked_rows=links.height, ambiguous_clusters=ambiguous)


def lineage_root(source_id: str, derived_from: Mapping[str, str]) -> str:
    """Follow `derived_from` (source -> upstream source it ingests) to the original source."""
    seen = {source_id}
    while source_id in derived_from:
        source_id = derived_from[source_id]
        if source_id in seen:
            raise ValueError("source lineage has a cycle")
        seen.add(source_id)
    return source_id


def independent_corroboration(frame: pl.DataFrame, derived_from: Mapping[str, str]) -> int:
    """Distinct independent source lineages among the observations in `frame`.

    Replays and repeated rows add nothing (lineages are counted, not rows); a derived source (e.g. a SIEM ingesting
    an EDR) shares its upstream's lineage; lineages joined by a probable copy (copy_group) are not counted as
    independent of each other.
    """
    roots = {s: lineage_root(s, derived_from) for s in frame["source_id"].drop_nulls().unique()}
    parent = {r: r for r in roots.values()}

    def find(x: str) -> str:
        while parent[x] != x:
            x = parent[x]
        return x

    if "copy_group" in frame.columns:
        pairs = frame.filter(pl.col("copy_group").is_not_null()).select("copy_group", "source_id").unique()
        for _, members in pairs.group_by("copy_group"):
            first, *rest = (find(roots[s]) for s in members["source_id"])
            for r in rest:
                parent[find(r)] = first
    return len({find(r) for r in parent})
