"""Scoped retrieval for context expansion (09A): events read live through the run's bound adapters (07B
EvidenceScope), inside the frozen subjects, sources and interval only, into a resolved event frame held in memory.

The requested window is clipped to the scope interval (never widened); rows an adapter returns outside the scope are
dropped and counted. Each source reads at most max_events // sources rows (at least one); more is reported truncated.
"""

import asyncio
import contextlib
import sqlite3
from collections.abc import Mapping

import polars as pl

from argus.contracts import Interval, NormalizedEvent, RunPlan, SourceRequest
from argus.identity import scope_aliases
from argus.inference.scoped import EvidenceScope
from argus.jobs.binding import DirectoryProvider, load_source
from argus.pipeline import to_frame

from .model import SourceRead


def clip(window: Interval, scope: Interval) -> tuple[Interval | None, bool]:
    """(window inside the scope interval or None when they do not overlap, whether it was cut)."""
    lo, hi = max(window.start, scope.start), min(window.end, scope.end)
    clipped = (lo, hi) != (window.start, window.end)
    return (Interval(start=lo, end=hi) if lo < hi else None), clipped


def subject_map(conn: sqlite3.Connection, plan: RunPlan, directory: DirectoryProvider | None
                ) -> dict[tuple[str, str], str]:
    """(source id, subject reference) -> approved subject id, as the run binds subjects to each source."""
    out: dict[tuple[str, str], str] = {}
    for source_id in plan.source_ids:
        cfg = load_source(conn, source_id)
        if cfg.options.get("subject_identity") == "direct":
            out.update({(source_id, s): s for s in plan.subject_ids})
        elif (d := directory() if directory else None) is not None:
            ns = cfg.options.get("identity_namespace")
            for q in scope_aliases(d, plan.subject_ids, plan.interval, {source_id: ns}).queries:
                out[(source_id, q.alias)] = q.subject_id
    return out


def resolved_frame(events: list[NormalizedEvent], subjects: Mapping[tuple[str, str], str]) -> pl.DataFrame:
    f = to_frame(events)
    ids = [subjects.get((e.source_id, e.subject_ref)) for e in events]
    return f.with_columns(resolved_subject=pl.Series(ids, dtype=pl.String()),
                          resolution_status=pl.Series(["resolved" if i else "unknown_alias" for i in ids],
                                                      dtype=pl.String()))


async def _read(scope: EvidenceScope, source_id: str, window: Interval, cap: int, timeout: float
                ) -> tuple[list[NormalizedEvent], SourceRead]:
    src = scope.sources[source_id]
    req = SourceRequest(run_id=scope.run_id, source_id=source_id, subject_refs=src.subject_refs, fields=src.fields,
                        tenant=src.tenant, interval=window, page_size=cap)
    kept: list[NormalizedEvent] = []
    withheld, more = 0, False
    pages = src.adapter.stream_pages(req)
    try:
        while (page := await asyncio.wait_for(anext(pages, None), timeout)) is not None:
            inside = [e for e in page.events if scope.admits(e, source_id) and window.contains(e.timestamp)]
            withheld += len(page.events) - len(inside)
            kept.extend(inside)
            if len(kept) >= cap or page.truncated:
                more = len(kept) > cap or page.truncated or page.next_cursor is not None
                break
    except Exception as e:  # noqa: BLE001 - reported by code only
        return [], SourceRead(source_id=source_id, state="unavailable", reason=getattr(e, "code", None)
                              if isinstance(getattr(e, "code", None), str) else type(e).__name__)
    finally:
        with contextlib.suppress(Exception):
            await pages.aclose()
    return kept[:cap], SourceRead(source_id=source_id, state="truncated" if more else "complete",
                                  rows=min(len(kept), cap), withheld=withheld)


async def retrieve(scope: EvidenceScope, window: Interval, max_events: int, timeout: float
                   ) -> tuple[list[NormalizedEvent], tuple[SourceRead, ...]]:
    """Events of every scope source inside `window` (which must lie inside the scope interval)."""
    if not (scope.interval.start <= window.start and window.end <= scope.interval.end):
        raise ValueError("window outside the scope interval")
    cap = max(max_events // max(len(scope.sources), 1), 1)
    results = [await _read(scope, s, window, cap, timeout) for s in sorted(scope.sources)]
    return [e for events, _ in results for e in events], tuple(r for _, r in results)
