"""12C agent tool activity: tool invocations in agent-session records, summarized per acting identity.

Rows of declared agent_session sources matched by an approved ToolRule are grouped by acting identity (user,
service, delegated agent with the principals it acted for at the time, or unresolved), tool category and tool
name. Tool names are the text the records carried, bounded in length and never executed or interpreted. Counts are
rows read in the run's scope; whether those reads were complete is reported per source by the caller.
"""

import re
from collections import defaultdict
from collections.abc import Sequence

import polars as pl

from argus.contracts import Contract, EventRef, Interval, UtcDatetime

from .catalog import DelegationRecord
from .observe import ObservationMapping, anchored
from .review import EvidenceProvenance, IdentityKind, _identity

MAX_TOOL_CHARS = 120


class ToolActivity(Contract):
    subject_id: str | None  # None when the record's identity did not resolve
    identity_kind: IdentityKind
    resolution_status: str
    on_behalf_of: tuple[str, ...] = ()
    tool_category: str
    tool: str | None  # inert text from the record, truncated to MAX_TOOL_CHARS; None if the rule names no tool
    tool_truncated: bool = False
    first_seen: UtcDatetime
    last_seen: UtcDatetime
    record_count: int
    provenance: EvidenceProvenance


class CategoryCount(Contract):
    tool_category: str
    record_count: int


class AgentRollup(Contract):
    """One acting identity: invocations per tool category over the time range seen."""

    subject_id: str | None
    identity_kind: IdentityKind
    on_behalf_of: tuple[str, ...]
    categories: tuple[CategoryCount, ...]
    record_count: int
    first_seen: UtcDatetime
    last_seen: UtcDatetime


class AgentActivity(Contract):
    interval: Interval
    observation_mapping: str
    sources: tuple[str, ...]  # declared agent_session sources
    rules_configured: bool
    rows_in_scope: int  # agent-session rows inside the interval
    tool_rows: int  # of which matched a tool rule
    items: tuple[ToolActivity, ...]
    agents: tuple[AgentRollup, ...]


def _classify(rows: pl.DataFrame, mapping: ObservationMapping) -> pl.DataFrame:
    parts, rest = [], rows
    for rule in mapping.tool_rules:
        cond = pl.col("source_id") == rule.source_id
        for col, p in (("action", rule.action_pattern), ("resource", rule.resource_pattern)):
            if p is not None:
                cond &= pl.col(col).str.contains(anchored(p)).fill_null(False)
        hit, rest = rest.filter(cond), rest.filter(~cond)
        named = rule.resource_pattern is not None and "tool" in re.compile(rule.resource_pattern).groupindex
        tool = (pl.col("resource").str.extract_groups(anchored(rule.resource_pattern)).struct.field("tool")
                if named else pl.lit(None, pl.String))
        parts.append(hit.with_columns(rule_id=pl.lit(rule.id), tool_category=pl.lit(rule.tool_category), tool=tool))
    if parts:
        return pl.concat(parts)
    return rows.clear().with_columns(rule_id=pl.lit(None, pl.String), tool_category=pl.lit(None, pl.String),
                                     tool=pl.lit(None, pl.String))


def agent_activity(frame: pl.DataFrame, mapping: ObservationMapping, interval: Interval,
                   delegations: Sequence[DelegationRecord] = (), max_refs: int = 100) -> AgentActivity:
    """`frame`: the same resolved event frame the 12A review reads (resolved_subject, account_type,
    resolution_status)."""
    sources = tuple(s.source_id for s in mapping.sources if s.category == "agent_session")
    rows = frame.with_row_index("_row").filter(
        pl.col("source_id").is_in(sources) & (pl.col("ts_utc") >= interval.start) & (pl.col("ts_utc") < interval.end))
    hits = _identity(_classify(rows, mapping), delegations)
    keys = ["resolved_subject", "identity_kind", "resolution_status", "on_behalf_of", "tool_category", "tool",
            "source_id", "rule_id"]
    agg = (hits.sort("ts_utc", "_row").group_by(keys, maintain_order=True)
           .agg(first=pl.col("ts_utc").min(), last=pl.col("ts_utc").max(), n=pl.len(),
                mv=pl.col("mapping_version").drop_nulls().unique().sort(),
                refs=pl.struct("source_id", "source_event_id", "raw_locator").head(max_refs)))
    items = []
    for r in agg.iter_rows(named=True):
        tool = r["tool"]
        items.append(ToolActivity(
            subject_id=r["resolved_subject"], identity_kind=r["identity_kind"], resolution_status=r["resolution_status"],
            on_behalf_of=tuple(r["on_behalf_of"]), tool_category=r["tool_category"],
            tool=tool[:MAX_TOOL_CHARS] if tool is not None else None,
            tool_truncated=tool is not None and len(tool) > MAX_TOOL_CHARS,
            first_seen=r["first"], last_seen=r["last"], record_count=r["n"],
            provenance=EvidenceProvenance(source_id=r["source_id"], rule_id=r["rule_id"],
                                          observation_mapping=mapping.mapping_version,
                                          event_mapping_versions=tuple(r["mv"]),
                                          refs=tuple(EventRef(**x) for x in r["refs"]),
                                          refs_truncated=r["n"] > max_refs)))
    items.sort(key=lambda i: (i.subject_id or "", i.identity_kind, i.tool_category, i.tool or "", i.first_seen))
    return AgentActivity(interval=interval, observation_mapping=mapping.mapping_version, sources=sources,
                         rules_configured=bool(mapping.tool_rules), rows_in_scope=rows.height, tool_rows=hits.height,
                         items=tuple(items), agents=rollup(items))


def rollup(items: Sequence[ToolActivity]) -> tuple[AgentRollup, ...]:
    groups: dict[tuple, list[ToolActivity]] = defaultdict(list)
    for i in items:
        groups[(i.subject_id, i.identity_kind)].append(i)
    out = []
    for (subject, kind), its in sorted(groups.items(), key=lambda kv: (kv[0][0] or "", kv[0][1])):
        cats: dict[str, int] = defaultdict(int)
        for i in its:
            cats[i.tool_category] += i.record_count
        out.append(AgentRollup(
            subject_id=subject, identity_kind=kind,
            on_behalf_of=tuple(sorted({p for i in its for p in i.on_behalf_of})),
            categories=tuple(CategoryCount(tool_category=c, record_count=n) for c, n in sorted(cats.items())),
            record_count=sum(i.record_count for i in its),
            first_seen=min(i.first_seen for i in its), last_seen=max(i.last_seen for i in its)))
    return tuple(out)
