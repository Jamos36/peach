"""Identity resolution and deduplication (04C), job-scoped: nothing here persists per-person data.

Directory (from load_directory / load_records over an approved export or view):
    d.resolve(alias, namespace, at) -> Resolved(subject_id, account_type, authorities) | Unresolved(reason)
    d.memberships_at(subject, at), d.membership_changes(subject, start, end), d.flags(), d.counts()
Scope (analysis step 1):
    scope_aliases(d, approved_subjects, interval, {source_id: namespace}) -> AliasScope(queries, excluded,
    shortages as absent CoverageRecords, unknown_subjects)
Frames (pipeline EVENT_SCHEMA columns):
    resolve_frame -> dedup_exact -> link_copies; independent_corroboration(frame, derived_from)
"""

from .directory import (
    AliasFlag,
    AliasRecord,
    Directory,
    DirectoryCounts,
    DirectoryMapping,
    LoadReport,
    MembershipChange,
    MembershipRecord,
    Resolution,
    Resolved,
    RowMapping,
    Unresolved,
    load_directory,
    load_records,
)
from .frames import (
    CopyCounts,
    DedupCounts,
    ResolutionCounts,
    dedup_exact,
    independent_corroboration,
    lineage_root,
    link_copies,
    resolve_frame,
)
from .scope import AliasQuery, AliasScope, ExcludedAlias, scope_aliases

__all__ = [
    "AliasFlag", "AliasQuery", "AliasRecord", "AliasScope", "CopyCounts", "DedupCounts", "Directory",
    "DirectoryCounts", "DirectoryMapping", "ExcludedAlias", "LoadReport", "MembershipChange", "MembershipRecord",
    "Resolution", "ResolutionCounts", "Resolved", "RowMapping", "Unresolved", "dedup_exact", "independent_corroboration",
    "lineage_root", "link_copies", "load_directory", "load_records", "resolve_frame", "scope_aliases",
]
