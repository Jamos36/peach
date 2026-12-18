"""12C history: approved policy exceptions over time and provenance changes between catalog snapshots.

Both are context shown beside the evidence. Neither changes an evidence state, a match or a summary.

    exception_status(effective_from, effective_to, state, at) -> requested / refused / withdrawn / not_yet_effective
        / in_effect / expired
    catalog_digest(catalog) -> content digest of one loaded catalog
    provenance_changes(snapshots, catalog_ids) -> field changes between consecutive snapshots for those entries
"""

import hashlib
from collections.abc import Collection, Sequence
from datetime import datetime
from itertools import pairwise
from typing import Literal

from argus.contracts import Contract, Interval, UtcDatetime

from .catalog import CatalogEntry, ModelCatalog

ExceptionState = Literal["requested", "approved", "refused", "withdrawn"]
ExceptionStatus = Literal["requested", "refused", "withdrawn", "not_yet_effective", "in_effect", "expired"]
ChangeField = Literal["entry", "sha256", "repository", "license", "approval_status", "model", "version", "routes",
                      "authority"]


def exception_status(effective_from: datetime, effective_to: datetime | None, state: ExceptionState,
                     at: datetime) -> ExceptionStatus:
    """Only an approved exception has an effect status; an approved one past its end is labelled expired."""
    if state != "approved":
        return state
    if at < effective_from:
        return "not_yet_effective"
    if effective_to is not None and at >= effective_to:
        return "expired"
    return "in_effect"


def overlaps(effective_from: datetime, effective_to: datetime | None, interval: Interval) -> bool:
    return effective_from < interval.end and (effective_to is None or interval.start < effective_to)


# ---- catalog snapshots ------------------------------------------------------------------------------------------

class CatalogSnapshot(Contract):
    digest: str
    version: str
    first_loaded_at: UtcDatetime  # when a review first loaded this content; not an effective date
    entries: tuple[CatalogEntry, ...]


def catalog_digest(catalog: ModelCatalog) -> str:
    canon = ModelCatalog(version=catalog.version,
                         entries=tuple(sorted(catalog.entries, key=lambda e: e.catalog_id)))
    return hashlib.sha256(canon.model_dump_json().encode()).hexdigest()


class ProvenanceChange(Contract):
    catalog_id: str
    field: ChangeField  # entry: added to or removed from the catalog
    before: str | None  # as the operator wrote it; lists joined by ", "
    after: str | None
    from_version: str
    to_version: str
    from_digest: str
    to_digest: str
    from_loaded_at: UtcDatetime
    to_loaded_at: UtcDatetime


_FIELDS: tuple[ChangeField, ...] = ("model", "version", "sha256", "repository", "license", "approval_status",
                                    "routes", "authority")


def _text(v: object) -> str | None:
    if v is None:
        return None
    if isinstance(v, tuple):
        return ", ".join(v) if v else None
    return str(v)


def provenance_changes(snapshots: Sequence[CatalogSnapshot], catalog_ids: Collection[str]
                       ) -> tuple[ProvenanceChange, ...]:
    """Differences between consecutive snapshots (in first-loaded order) for the given catalog ids."""
    out = []
    ordered = sorted(snapshots, key=lambda s: (s.first_loaded_at, s.digest))
    for a, b in pairwise(ordered):
        ea = {e.catalog_id: e for e in a.entries}
        eb = {e.catalog_id: e for e in b.entries}
        common = {"from_version": a.version, "to_version": b.version, "from_digest": a.digest, "to_digest": b.digest,
                  "from_loaded_at": a.first_loaded_at, "to_loaded_at": b.first_loaded_at}
        for cid in sorted(set(catalog_ids)):
            x, y = ea.get(cid), eb.get(cid)
            if x is None and y is None:
                continue
            if x is None or y is None:
                out.append(ProvenanceChange(catalog_id=cid, field="entry", before="listed" if x else None,
                                            after="listed" if y else None, **common))
                continue
            for f in _FIELDS:
                before, after = _text(getattr(x, f)), _text(getattr(y, f))
                if before != after:
                    out.append(ProvenanceChange(catalog_id=cid, field=f, before=before, after=after, **common))
    return tuple(out)
