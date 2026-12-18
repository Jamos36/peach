"""SourceAdapter over one staged file export.

Every row read is exactly one of: accepted (mapped and inside the request scope), excluded (valid but outside
the requested subjects or interval; filtered here, never returned) or rejected (malformed, counted by reason).
"""

import asyncio
import heapq
import json
import os
import re
from collections import Counter
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from pydantic import model_validator

from argus.contracts import (
    CONTRACT_VERSIONS,
    AggregateBucket,
    AggregateRequest,
    AggregateResult,
    Contract,
    CoverageRecord,
    CoverageState,
    Estimate,
    EventRef,
    EvidenceResult,
    EvidenceStatus,
    HealthStatus,
    Interval,
    NormalizedEvent,
    Notice,
    Page,
    PageCounts,
    ProcessInfo,
    Provenance,
    SourceCapabilities,
    SourceHealth,
    SourceRequest,
)

from .config import FieldMapping, FileFormat, ImportBounds, MappingNotApproved
from .reader import RowReader, Values
from .staging import FileRejected, StagedFile

ADAPTER = "file_export"
ADAPTER_VERSION = "0.1.0"
STAGE = "retrieval"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_US = timedelta(microseconds=1)
_PIDS = {"process.pid", "process.parent_pid"}
_LOCATOR = re.compile(r"row:([1-9][0-9]*)")


class ImportCounts(Contract):
    """Reconciliation of one full scan. accepted + excluded + rejected == rows_read always holds."""

    source_id: str
    file_sha256: str
    mapping_version: str
    rows_read: int
    accepted: int
    excluded: int
    rejected: int
    excluded_by_reason: dict[str, int]
    rejected_by_reason: dict[str, int]
    truncated: bool  # max_rows reached with rows remaining unread
    failure: str | None = None  # whole-file failure code; counts cover rows read before it

    @model_validator(mode="after")
    def _reconciles(self) -> "ImportCounts":
        if (
            self.accepted + self.excluded + self.rejected != self.rows_read
            or sum(self.excluded_by_reason.values()) != self.excluded
            or sum(self.rejected_by_reason.values()) != self.rejected
        ):
            raise ValueError("row accounting does not reconcile")
        return self


@dataclass
class _Tally:
    rows_read: int = 0
    excluded: Counter[str] = field(default_factory=Counter)
    rejected: Counter[str] = field(default_factory=Counter)
    per_subject: Counter[str] = field(default_factory=Counter)  # accepted rows
    truncated: bool = False


def _floor(ts: datetime, step: timedelta) -> datetime:
    return _EPOCH + (ts - _EPOCH) // step * step


class FileExportAdapter:
    def __init__(self, staged: StagedFile, fmt: FileFormat, mapping: FieldMapping, bounds: ImportBounds):
        if not (mapping.approved and mapping.approved_by):
            raise MappingNotApproved(f"mapping {mapping.mapping_version} is not approved")
        self.staged, self.fmt, self.mapping, self.bounds = staged, fmt, mapping, bounds
        self._zone = ZoneInfo(mapping.timezone) if mapping.timezone else None
        self._provenance = Provenance(
            adapter=ADAPTER,
            adapter_version=ADAPTER_VERSION,
            retrieved_at=datetime.now(UTC),
            snapshot_ref=f"sha256:{staged.sha256}",
        )
        self._cancelled = False

    # --- protocol ---------------------------------------------------------------------------------

    def capabilities(self) -> SourceCapabilities:
        return SourceCapabilities(
            source_id=self.staged.source_id,
            adapter=ADAPTER,
            contract_version=CONTRACT_VERSIONS["source_adapter"],
            aggregate=True,  # computed by scanning the staged copy, not natively
            stream=True,
            evidence_lookup=True,
            cancel=True,
            snapshot_pagination=True,  # cursors are bound to the staged copy's sha256
            fields=("timestamp", "subject_ref", *sorted(self.mapping.fields)),
            max_page_size=self.bounds.max_page_size,
        )

    async def health(self) -> SourceHealth:
        now = datetime.now(UTC)
        original = self.staged.original
        if not (original.is_file() and os.access(original, os.R_OK)):
            return SourceHealth(
                source_id=self.staged.source_id,
                status=HealthStatus.unavailable,
                checked_at=now,
                reason="designated file missing or unreadable",
            )
        if not self.staged.path.is_file():
            return SourceHealth(
                source_id=self.staged.source_id,
                status=HealthStatus.degraded,
                checked_at=now,
                reason="staged copy removed",
            )
        return SourceHealth(source_id=self.staged.source_id, status=HealthStatus.ok, checked_at=now)

    async def estimate(self, request: SourceRequest) -> Estimate:
        self._check(request)
        return Estimate(
            source_id=self.staged.source_id,
            rows=None,
            transfer_bytes=self.staged.size,
            queries=None,
            basis="staged file size; rows are unknown until scanned",
        )

    async def account(self, request: SourceRequest) -> ImportCounts:
        """Full scan reconciliation of accepted, excluded and rejected rows for this scope."""
        self._check(request)
        tally, failure = _Tally(), None
        try:
            await asyncio.to_thread(lambda: sum(1 for _ in self._scan(request, tally)))
        except FileRejected as e:
            failure = e.reason
        return ImportCounts(
            source_id=self.staged.source_id,
            file_sha256=self.staged.sha256,
            mapping_version=self.mapping.mapping_version,
            rows_read=tally.rows_read,
            accepted=tally.per_subject.total(),
            excluded=tally.excluded.total(),
            rejected=tally.rejected.total(),
            excluded_by_reason=dict(tally.excluded),
            rejected_by_reason=dict(tally.rejected),
            truncated=tally.truncated,
            failure=failure,
        )

    async def aggregate(self, request: AggregateRequest) -> AggregateResult:
        self._check(request)
        if tuple(request.group_by) != ("subject_ref",):
            raise ValueError("file_export aggregates by subject_ref only")
        step = timedelta(days=1) if request.bucket == "day" else timedelta(hours=1)
        tally = _Tally()
        try:
            counts = await asyncio.to_thread(
                lambda: Counter(
                    (e.subject_ref, _floor(e.timestamp, step)) for _, e in self._scan(request, tally)
                )
            )
        except FileRejected as e:
            return AggregateResult(
                buckets=(),
                coverage=self._coverage(request, tally, failure=e.reason),
                truncated=False,
                warnings=(self._failure_notice(e.reason),),
            )
        iv, buckets, t = request.interval, [], _floor(request.interval.start, step)
        while t < iv.end:
            bucket_iv = Interval(start=max(t, iv.start), end=min(t + step, iv.end))
            for s in request.subject_refs:
                # a truncated scan leaves every bucket's true count unknown
                count = None if tally.truncated else counts[(s, t)]
                buckets.append(AggregateBucket(key=(("subject_ref", s),), interval=bucket_iv, count=count))
            t += step
        return AggregateResult(
            buckets=tuple(buckets),
            coverage=self._coverage(request, tally),
            truncated=tally.truncated,
            warnings=self._notices(tally),
        )

    async def stream_pages(self, request: SourceRequest) -> AsyncIterator[Page]:
        """Pages ordered by (UTC timestamp, row number). Each page rescans the staged copy and keeps only the
        next page in memory. File-wide rejected counts are reported on the first page of a fresh stream."""
        self._check(request)
        after, emitted = self._decode_cursor(request.cursor)
        limit = request.budget.max_rows
        size = min(request.page_size or self.bounds.max_page_size, self.bounds.max_page_size)
        first = request.cursor is None
        while not self._cancelled:
            take = size if limit is None else max(0, min(size, limit - emitted))
            tally = _Tally()
            try:
                top = await asyncio.to_thread(self._next_rows, request, tally, after, take)
            except FileRejected as e:
                yield Page(
                    events=(),
                    counts=PageCounts(returned=0),
                    coverage=self._coverage(request, tally, failure=e.reason),
                    truncated=False,
                    warnings=(self._failure_notice(e.reason),),
                    resumable=False,
                )
                return
            more = len(top) > take
            rows = top[:take]
            emitted += len(rows)
            if rows:
                after = (rows[-1][0], rows[-1][1])
            budget_hit = more and limit is not None and emitted >= limit
            done = not more or budget_hit
            yield Page(
                events=tuple(e for _, _, e in rows),
                counts=PageCounts(
                    returned=len(rows),
                    matched_total=None if tally.truncated else tally.per_subject.total(),
                    rejected=tally.rejected.total() if first else 0,
                ),
                coverage=self._coverage(request, tally, budget_hit=budget_hit) if done else (),
                truncated=tally.truncated or budget_hit,
                warnings=self._notices(tally) if first else (),
                next_cursor=self._encode_cursor(after, emitted) if more else None,
                resumable=True,
            )
            first = False
            if done:
                return

    async def evidence_lookup(self, ref: EventRef, request: SourceRequest) -> EvidenceResult:
        self._check(request)
        match = _LOCATOR.fullmatch(ref.raw_locator or "")
        if ref.source_id != self.staged.source_id or not match:
            return EvidenceResult(
                ref=ref, status=EvidenceStatus.not_found, reason="not a locator of this source"
            )
        if not self.staged.path.is_file():
            return EvidenceResult(ref=ref, status=EvidenceStatus.expired, reason="staged copy removed")
        return await asyncio.to_thread(self._lookup, ref, int(match[1]), request)

    async def cancel(self, run_id: str) -> None:
        if run_id == self.staged.run_id:
            self._cancelled = True
            self.cleanup()

    def cleanup(self) -> None:
        self.staged.cleanup()

    # --- internals --------------------------------------------------------------------------------

    def _check(self, request: SourceRequest) -> None:
        if request.source_id != self.staged.source_id or request.run_id != self.staged.run_id:
            raise ValueError("request is for another source or run")

    def _rows(self) -> RowReader:
        if not self.staged.path.is_file():
            raise FileRejected("staged_copy_unavailable")
        return RowReader(self.staged.path, self.fmt, self.bounds, self.mapping.columns)

    def _scan(self, request: SourceRequest, tally: _Tally) -> Iterator[tuple[int, NormalizedEvent]]:
        reader = self._rows()
        for n, values, reason in reader:
            if self._cancelled:
                raise FileRejected("cancelled")
            tally.rows_read += 1
            outcome, result = self._classify(n, values, reason, request)
            if outcome == "rejected":
                tally.rejected[result] += 1
            elif outcome == "excluded":
                tally.excluded[result] += 1
            else:
                tally.per_subject[result.subject_ref] += 1
                yield n, result
        tally.truncated = reader.truncated

    def _next_rows(
        self, request: SourceRequest, tally: _Tally, after: tuple[datetime, int] | None, take: int
    ) -> list[tuple[datetime, int, NormalizedEvent]]:
        rows = (
            (e.timestamp, n, e)
            for n, e in self._scan(request, tally)
            if after is None or (e.timestamp, n) > after
        )
        return heapq.nsmallest(take + 1, rows, key=lambda r: (r[0], r[1]))

    def _lookup(self, ref: EventRef, row: int, request: SourceRequest) -> EvidenceResult:
        try:
            for n, values, reason in self._rows():
                if n == row:
                    outcome, result = self._classify(n, values, reason, request)
                    if outcome == "accepted":
                        return EvidenceResult(ref=ref, status=EvidenceStatus.found, event=result)
                    if outcome == "excluded":
                        return EvidenceResult(
                            ref=ref,
                            status=EvidenceStatus.unauthorized,
                            reason="row is outside the requested scope",
                        )
                    return EvidenceResult(
                        ref=ref, status=EvidenceStatus.not_found, reason=f"row rejected: {result}"
                    )
        except FileRejected as e:
            return EvidenceResult(ref=ref, status=EvidenceStatus.unavailable, reason=e.reason)
        return EvidenceResult(
            ref=ref, status=EvidenceStatus.not_found, reason="row not within the read bound"
        )

    def _classify(
        self, row: int, values: Values | None, reason: str | None, request: SourceRequest
    ) -> tuple[str, str | NormalizedEvent]:
        if values is None:
            return "rejected", reason or "unreadable"
        event = self._map(row, values, set(request.fields))
        if isinstance(event, str):
            return "rejected", event
        if event.subject_ref not in request.subject_refs:
            return "excluded", "outside_subjects"
        if not request.interval.contains(event.timestamp):
            return "excluded", "outside_interval"
        return "accepted", event

    def _map(self, row: int, values: Values, keep: set[str]) -> NormalizedEvent | str:
        """Map one row, or return a rejection reason. All mapped values are validated whatever is requested,
        so accounting does not depend on the requested fields."""
        m = self.mapping
        if any(values.get(c) in (None, "") for c in (m.timestamp_field, m.subject_field, *m.required)):
            return "missing_required"
        parsed = self._timestamp(values[m.timestamp_field])
        if isinstance(parsed, str):
            return parsed
        subject = values[m.subject_field]
        if isinstance(subject, dict | list):
            return "non_scalar_value"
        out: dict[str, object] = {}
        for target in sorted(m.fields):
            v = values.get(m.fields[target])
            if v is None or v == "":
                continue
            if isinstance(v, dict | list):
                return "non_scalar_value"
            if target in _PIDS:
                if isinstance(v, bool) or not (isinstance(v, int) or (isinstance(v, str) and v.isdigit())):
                    return "invalid_value"
                v = int(v)
            elif not isinstance(v, str):
                v = json.dumps(v)
            if target.split(".")[0] in keep:
                out[target] = v
        process = {k.removeprefix("process."): out.pop(k) for k in list(out) if k.startswith("process.")}
        ts, offset = parsed
        return NormalizedEvent(
            source_id=self.staged.source_id,
            timestamp=ts,
            original_offset_minutes=offset,
            timestamp_precision=m.precision,
            subject_ref=subject if isinstance(subject, str) else json.dumps(subject),
            process=ProcessInfo(**process) if process else None,
            mapping_version=m.mapping_version,
            provenance=self._provenance,
            raw_locator=f"row:{row}",
            **out,
        )

    def _timestamp(self, value: object) -> tuple[datetime, int] | str:
        if not isinstance(value, str):
            return "invalid_timestamp"
        for fmt in self.mapping.timestamp_formats:
            try:
                dt = datetime.fromisoformat(value) if fmt == "iso8601" else datetime.strptime(value, fmt)
                break
            except ValueError:
                continue
        else:
            return "invalid_timestamp"
        if dt.tzinfo is None:
            if self._zone is None:
                return "naive_timestamp"  # never assumed UTC
            early, late = dt.replace(tzinfo=self._zone, fold=0), dt.replace(tzinfo=self._zone, fold=1)
            if early.utcoffset() != late.utcoffset():
                back = early.astimezone(UTC).astimezone(self._zone).replace(tzinfo=None)
                return "ambiguous_local_time" if back == dt else "nonexistent_local_time"
            dt = early
        return dt.astimezone(UTC), dt.utcoffset() // timedelta(minutes=1)

    def _coverage(
        self, request: SourceRequest, tally: _Tally, *, failure: str | None = None, budget_hit: bool = False
    ) -> tuple[CoverageRecord, ...]:
        if failure:
            state, reason = CoverageState.failed, failure
        elif tally.truncated:
            state, reason = CoverageState.truncated, "max_rows bound reached before end of file"
        elif budget_hit:
            state, reason = CoverageState.truncated, "request budget max_rows reached"
        else:
            state, reason = CoverageState.examined, None
        return tuple(
            CoverageRecord(
                source_id=self.staged.source_id,
                subject_ref=s,
                interval=request.interval,
                stage=STAGE,
                state=state,
                reason=reason,
                # per-subject returned rows are not tracked across a budget cut: unknown
                processed_records=None if failure or budget_hit else tally.per_subject[s],
            )
            for s in request.subject_refs
        )

    @staticmethod
    def _failure_notice(reason: str) -> Notice:
        return Notice(code=reason, message="file could not be imported")

    @staticmethod
    def _notices(tally: _Tally) -> tuple[Notice, ...]:
        notices = []
        if total := tally.rejected.total():
            notices.append(Notice(code="rows_rejected", message=f"{total} malformed rows rejected"))
        if tally.truncated:
            notices.append(Notice(code="max_rows", message="max_rows bound reached; remaining rows not read"))
        return tuple(notices)

    def _encode_cursor(self, after: tuple[datetime, int] | None, emitted: int) -> str:
        key = "" if after is None else f"{(after[0] - _EPOCH) // _US}.{after[1]}"
        return f"{self.staged.sha256[:16]}.{emitted}.{key}"

    def _decode_cursor(self, cursor: str | None) -> tuple[tuple[datetime, int] | None, int]:
        if cursor is None:
            return None, 0
        parts = cursor.split(".")
        try:
            if parts[0] != self.staged.sha256[:16] or len(parts) not in (3, 4):
                raise ValueError
            emitted = int(parts[1])
            after = None if len(parts) == 3 else (_EPOCH + int(parts[2]) * _US, int(parts[3]))
        except (ValueError, IndexError) as e:
            raise ValueError("cursor does not belong to this staged file") from e
        return after, emitted
