"""Fixed, versioned Polars schema for normalized events in analysis frames.

Bump FRAME_VERSION on any column change. Nulls are kept as nulls. Only normalized fields are carried; the
process command line text is deliberately left out (inert text that may hold secrets; analyses here need its
truncation flag only), so spill files never hold it.
"""

from collections.abc import Iterable

import polars as pl

from argus.contracts import NormalizedEvent

FRAME_VERSION = 1

_UTC = pl.Datetime("us", "UTC")
EVENT_SCHEMA: dict[str, pl.DataType] = {
    "source_id": pl.String(),
    "tenant": pl.String(),
    "source_event_id": pl.String(),
    "ts_utc": _UTC,
    "original_offset_minutes": pl.Int32(),
    "precision": pl.String(),
    "subject_ref": pl.String(),
    "device_ref": pl.String(),
    "action": pl.String(),
    "resource": pl.String(),
    "outcome": pl.String(),
    "process_name": pl.String(),
    "process_pid": pl.Int64(),
    "process_parent_name": pl.String(),
    "process_parent_pid": pl.Int64(),
    "process_command_line_truncated": pl.Boolean(),
    "schema_version": pl.Int16(),
    "mapping_version": pl.String(),
    "raw_locator": pl.String(),
    "provenance_adapter": pl.String(),
    "provenance_adapter_version": pl.String(),
    "provenance_retrieved_at": _UTC,
    "provenance_snapshot_ref": pl.String(),
}


def _row(e: NormalizedEvent) -> tuple:
    p, v = e.process, e.provenance
    return (
        e.source_id, e.tenant, e.source_event_id, e.timestamp, e.original_offset_minutes,
        e.timestamp_precision.value, e.subject_ref, e.device_ref, e.action, e.resource, e.outcome,
        p and p.name, p and p.pid, p and p.parent_name, p and p.parent_pid, p and p.command_line_truncated,
        e.schema_version, e.mapping_version, e.raw_locator,
        v.adapter, v.adapter_version, v.retrieved_at, v.snapshot_ref,
    )


def to_frame(events: Iterable[NormalizedEvent]) -> pl.DataFrame:
    """Normalized events -> frame with EVENT_SCHEMA (UTC microsecond timestamps, nulls preserved)."""
    return pl.DataFrame([_row(e) for e in events], schema=EVENT_SCHEMA, orient="row")
