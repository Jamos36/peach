"""SourceAdapter over one staged file export.

Every row read is exactly one of: accepted (mapped and inside the request scope), excluded (valid but outside
the requested subjects or interval; filtered here, never returned) or rejected (malformed, counted by reason).

Coverage (04D, 09C): an export the service account may not read (`UnreadableFile`, or a permission error while
reading) is `unauthorized`, never zero. A request reaching outside the approved definition's declared covered
period (`covered_from`, `covered_to`) is `absent` with reason `outside_export_period` (counts unknown, never
zero). Rejected rows are attributed to the request when their timestamp parsed inside its interval, or when no
timestamp could be read (unknown day: reported to every request); rejections dated elsewhere are left to the
requests covering their day. Resume cursors are signed with the deployment key and bound to the request scope.
"""

import asyncio
import hashlib
import heapq
import os
import re
from array import array
from bisect import bisect_left
from collections import Counter
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from pydantic import model_validator

from argus.contracts import (
    CONTRACT_VERSIONS,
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
    NormalizedEvent,
    Notice,
    Page,
    PageCounts,
    Provenance,
    SourceCapabilities,
    SourceHealth,
    SourceRequest,
)
from argus.settings import Settings

from ..common import (
    EPOCH,
    STAGE,
    CursorInvalid,
    FieldMapping,
    RecordMapper,
    Values,
    bucket_step,
    decode_cursor,
    encode_cursor,
    explicit_buckets,
    floor_time,
    require_approved,
)
from .config import FileFormat, ImportBounds
from .reader import RowReader
from .staging import UNAUTHORIZED, FileRejected, StagedFile, UnreadableFile

ADAPTER = "file_export"
ADAPTER_VERSION = "0.1.0"
_EPOCH = EPOCH
_US = timedelta(microseconds=1)
_LOCATOR = re.compile(r"row:([1-9][0-9]*)")
OUTSIDE_EXPORT_PERIOD = "outside_export_period"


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
    # rejected rows attributed to this request: timestamp inside its interval, or no readable timestamp
    rejected_here: int = 0


class _Index:
    """Aggregate index (19B) of one subject and field set over the immutable staged copy, built by one full scan: per
    subject, the sorted UTC microsecond timestamps of its mapped rows (any interval), plus the file-wide rejected
    counts and read-bound truncation. Rows are mapped exactly as a scan maps them and the interval is applied
    at query time, so any aggregate request for the same subjects and fields is answered exactly from it."""

    def __init__(self, times: dict[str, array], rejected: Counter[str], rows_read: int, truncated: bool,
                 rejected_times: array | None = None, rejected_undated: int = 0):
        self.times, self.rejected, self.rows_read, self.truncated = times, rejected, rows_read, truncated
        # rejected rows: sorted times of those whose timestamp parsed, and the count of those without one
        self.rejected_times, self.rejected_undated = rejected_times or array("q"), rejected_undated

    def rejected_in(self, lo: datetime, hi: datetime) -> int:
        t = self.rejected_times
        return self.rejected_undated + bisect_left(t, (hi - _EPOCH) // _US) - bisect_left(t, (lo - _EPOCH) // _US)

    def count(self, subject: str, lo: datetime, hi: datetime) -> int:
        t = self.times.get(subject)
        if t is None:
            return 0
        return bisect_left(t, (hi - _EPOCH) // _US) - bisect_left(t, (lo - _EPOCH) // _US)


_TOO_LARGE = object()  # the subject set has more indexed rows than allowed: aggregate scans the staged copy


class FileExportAdapter:
    def __init__(self, staged: StagedFile, fmt: FileFormat, mapping: FieldMapping, bounds: ImportBounds, *,
                 settings: Settings, read_ahead_pages: int = 1, aggregate_index_rows: int | None = None,
                 covered_from: datetime | None = None, covered_to: datetime | None = None):
        """`settings`: deployment settings (cursor signing key under state_dir). `covered_from` / `covered_to`:
        the export's declared covered period from the approved definition (aware UTC; either may be open).
        Performance tunables (19B, docs/perf/tuning.md; results are identical whatever their values):
        `read_ahead_pages`: pages served from one scan of the staged copy (memory: that many pages of events);
        1 rescans the copy for every page. `aggregate_index_rows`: most mapped in-scope rows held in the
        aggregate index (8 bytes each), None: no index, every aggregate call scans the copy."""
        require_approved(mapping)
        if read_ahead_pages < 1 or (aggregate_index_rows is not None and aggregate_index_rows < 1):
            raise ValueError("read_ahead_pages and aggregate_index_rows must be positive")
        for t in (covered_from, covered_to):
            if t is not None and t.utcoffset() != timedelta(0):
                raise ValueError("covered period bounds must be aware UTC datetimes")
        if covered_from is not None and covered_to is not None and covered_from >= covered_to:
            raise ValueError("covered_from must be before covered_to")
        self.settings, self.covered_from, self.covered_to = settings, covered_from, covered_to
        self.staged, self.fmt, self.mapping, self.bounds = staged, fmt, mapping, bounds
        self.read_ahead_pages, self.aggregate_index_rows = read_ahead_pages, aggregate_index_rows
        self._indexes: dict[tuple[frozenset[str], frozenset[str]], _Index | object] = {}
        self._provenance = Provenance(
            adapter=ADAPTER,
            adapter_version=ADAPTER_VERSION,
            retrieved_at=datetime.now(UTC),
            snapshot_ref=f"sha256:{staged.sha256}",
        )
        self._mapper = RecordMapper(mapping, staged.source_id, self._provenance)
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
        if original.is_file() and (isinstance(self.staged, UnreadableFile) or not os.access(original, os.R_OK)):
            return SourceHealth(
                source_id=self.staged.source_id,
                status=HealthStatus.unauthorized,
                checked_at=now,
                reason="designated file not readable by the service account",
            )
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
        step = bucket_step(request)
        if (indexed := await asyncio.to_thread(self._indexed_aggregate, request, step)) is not None:
            return indexed
        tally = _Tally()
        try:
            counts = await asyncio.to_thread(
                lambda: Counter(
                    (e.subject_ref, floor_time(e.timestamp, step)) for _, e in self._scan(request, tally)
                )
            )
        except FileRejected as e:
            return AggregateResult(
                buckets=(),
                coverage=self._coverage(request, tally, failure=e.reason),
                truncated=False,
                warnings=(self._failure_notice(e.reason),),
            )
        return self._aggregate_result(request, tally, counts)

    def _aggregate_result(
        self, request: AggregateRequest, tally: _Tally, counts: Counter[tuple[str, datetime]]
    ) -> AggregateResult:
        buckets = explicit_buckets(request, counts, complete=not tally.truncated)
        if self._outside(request.interval):  # buckets reaching outside the export's covered period: unknown
            buckets = tuple(b.model_copy(update={"count": None}) if self._outside(b.interval) else b
                            for b in buckets)
        return AggregateResult(
            # a truncated scan leaves every bucket's true count unknown
            buckets=buckets,
            coverage=self._coverage(request, tally),
            truncated=tally.truncated,
            warnings=self._notices(tally),
        )

    def _indexed_aggregate(self, request: AggregateRequest, step: timedelta) -> AggregateResult | None:
        """The aggregate from the subject set's index, or None (no index allowed or possible, cancelled or the
        staged copy gone): the caller then scans, which reports those cases exactly as before."""
        if self.aggregate_index_rows is None or self._cancelled or not self.staged.path.is_file():
            return None
        key = (frozenset(request.subject_refs), frozenset(request.fields))
        if key not in self._indexes:
            try:
                self._indexes[key] = self._build_index(key)
            except FileRejected:
                return None  # not cached: the scan reports the failure
        index = self._indexes[key]
        if not isinstance(index, _Index):
            return None
        iv, tally, counts = request.interval, _Tally(), Counter()
        tally.rows_read, tally.rejected, tally.truncated = index.rows_read, Counter(index.rejected), index.truncated
        tally.rejected_here = index.rejected_in(iv.start, iv.end)
        t = floor_time(iv.start, step)
        while t < iv.end:
            lo, hi = max(t, iv.start), min(t + step, iv.end)
            for s in request.subject_refs:
                if n := index.count(s, lo, hi):
                    counts[(s, t)] = n
            t += step
        for s in request.subject_refs:
            tally.per_subject[s] = index.count(s, iv.start, iv.end)
        return self._aggregate_result(request, tally, counts)

    def _build_index(self, key: tuple[frozenset[str], frozenset[str]]) -> _Index | object:
        subjects, keep = key
        times: dict[str, list[int]] = {}
        rejected: Counter[str] = Counter()
        rejected_times: list[int] = []
        rows, held = 0, 0
        reader = self._rows()
        for n, values, reason in reader:
            if self._cancelled:
                raise FileRejected("cancelled")
            rows += 1
            if values is None:
                rejected[reason or "unreadable"] += 1
                continue
            event = self._mapper.map(values, set(keep), f"row:{n}")  # exactly as _classify maps it
            if isinstance(event, str):
                rejected[event] += 1
                if (at := self._reject_time(values)) is not None:
                    rejected_times.append((at - _EPOCH) // _US)
            elif event.subject_ref in subjects:
                held += 1
                if held > self.aggregate_index_rows:
                    return _TOO_LARGE
                times.setdefault(event.subject_ref, []).append((event.timestamp - _EPOCH) // _US)
        return _Index({s: array("q", sorted(t)) for s, t in times.items()}, rejected, rows, reader.truncated,
                      array("q", sorted(rejected_times)), rejected.total() - len(rejected_times))

    async def snapshot(self, request: SourceRequest) -> str | None:
        """Snapshot marker of this scope (04B): accepted and attributed rejected row counts plus a SHA-256 over
        the accepted events in file order (row locators included, provenance excluded). Payload-free; equal
        markers mean the scope's rows are unchanged. None when the read bound truncates the scan (unseen rows).
        Raises FileRejected when the staged copy cannot be read."""
        self._check(request)

        def digest() -> tuple[_Tally, str]:
            tally, h = _Tally(), hashlib.sha256()
            for _, e in self._scan(request, tally):
                h.update(e.model_dump_json(exclude={"provenance"}).encode())
                h.update(b"\n")
            return tally, h.hexdigest()

        tally, sha = await asyncio.to_thread(digest)
        if tally.truncated:
            return None
        return f"rows:{tally.per_subject.total()}:rejected:{tally.rejected_here}:sha256:{sha[:32]}"

    async def stream_pages(self, request: SourceRequest) -> AsyncIterator[Page]:
        """Pages ordered by (UTC timestamp, row number). Each scan of the staged copy keeps only the next
        read_ahead_pages pages in memory. Rejected rows attributed to the request (see module doc) are reported
        on the first page of a fresh stream. A request entirely outside the declared covered period is answered
        without reading: one empty page, coverage `absent` (outside_export_period)."""
        self._check(request)
        after, emitted = self._decode_cursor(request)
        if self._entirely_outside(request.interval):
            yield Page(events=(), counts=PageCounts(returned=0), coverage=self._coverage(request, _Tally()),
                       truncated=False, resumable=True,
                       warnings=(Notice(code=OUTSIDE_EXPORT_PERIOD,
                                        message="interval outside the export's declared covered period"),))
            return
        limit = request.budget.max_rows
        size = min(request.page_size or self.bounds.max_page_size, self.bounds.max_page_size)
        first = request.cursor is None
        while not self._cancelled:
            # one scan serves up to read_ahead_pages pages (19B); each page is what a scan of its own would give
            want = size * self.read_ahead_pages
            want = want if limit is None else max(0, min(want, limit - emitted))
            tally = _Tally()
            try:
                top = await asyncio.to_thread(self._next_rows, request, tally, after, want)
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
            pos = 0
            for _ in range(self.read_ahead_pages):
                if self._cancelled:
                    return
                take = size if limit is None else max(0, min(size, limit - emitted))
                rows = top[pos : pos + take]
                pos += len(rows)
                more = len(top) > pos  # top holds want + 1 rows when more remain past the served pages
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
                        rejected=tally.rejected_here if first else 0,
                    ),
                    coverage=self._coverage(request, tally, budget_hit=budget_hit) if done else (),
                    truncated=tally.truncated or budget_hit,
                    warnings=self._notices(tally) if first else (),
                    next_cursor=self._encode_cursor(request, after, emitted) if more else None,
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
        if isinstance(self.staged, UnreadableFile):
            raise FileRejected(UNAUTHORIZED)
        if not self.staged.path.is_file():
            raise FileRejected("staged_copy_unavailable")
        return RowReader(self.staged.path, self.fmt, self.bounds, self.mapping.columns, root=self.staged.root)

    def _outside(self, iv) -> bool:
        """Some of `iv` lies outside the declared covered period."""
        return (self.covered_from is not None and iv.start < self.covered_from) or (
            self.covered_to is not None and iv.end > self.covered_to)

    def _entirely_outside(self, iv) -> bool:
        return (self.covered_from is not None and iv.end <= self.covered_from) or (
            self.covered_to is not None and iv.start >= self.covered_to)

    def _reject_time(self, values: Values | None) -> datetime | None:
        """UTC time of a rejected row when its timestamp field still parses under the mapping, else None."""
        if values is None:
            return None
        v = values.get(self.mapping.timestamp_field)
        if v is None or v == "":
            return None
        parsed = self._mapper.timestamp(v)
        return None if isinstance(parsed, str) else parsed[0]

    def _scan(self, request: SourceRequest, tally: _Tally) -> Iterator[tuple[int, NormalizedEvent]]:
        reader = self._rows()
        for n, values, reason in reader:
            if self._cancelled:
                raise FileRejected("cancelled")
            tally.rows_read += 1
            outcome, result = self._classify(n, values, reason, request)
            if outcome == "rejected":
                tally.rejected[result] += 1
                at = self._reject_time(values)
                if at is None or request.interval.contains(at):
                    tally.rejected_here += 1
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
            status = EvidenceStatus.unauthorized if e.reason == UNAUTHORIZED else EvidenceStatus.unavailable
            return EvidenceResult(ref=ref, status=status, reason=e.reason)
        return EvidenceResult(
            ref=ref, status=EvidenceStatus.not_found, reason="row not within the read bound"
        )

    def _classify(
        self, row: int, values: Values | None, reason: str | None, request: SourceRequest
    ) -> tuple[str, str | NormalizedEvent]:
        if values is None:
            return "rejected", reason or "unreadable"
        event = self._mapper.map(values, set(request.fields), f"row:{row}")
        if isinstance(event, str):
            return "rejected", event
        if event.subject_ref not in request.subject_refs:
            return "excluded", "outside_subjects"
        if not request.interval.contains(event.timestamp):
            return "excluded", "outside_interval"
        return "accepted", event

    def _coverage(
        self, request: SourceRequest, tally: _Tally, *, failure: str | None = None, budget_hit: bool = False
    ) -> tuple[CoverageRecord, ...]:
        outside = self._outside(request.interval)
        if failure:
            state = CoverageState.unauthorized if failure == UNAUTHORIZED else CoverageState.failed
            reason = failure
        elif tally.truncated:
            state, reason = CoverageState.truncated, "max_rows bound reached before end of file"
        elif budget_hit:
            state, reason = CoverageState.truncated, "request budget max_rows reached"
        elif outside:
            state, reason = CoverageState.absent, OUTSIDE_EXPORT_PERIOD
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
                processed_records=None if failure or budget_hit or outside else tally.per_subject[s],
            )
            for s in request.subject_refs
        )

    @staticmethod
    def _failure_notice(reason: str) -> Notice:
        if reason == UNAUTHORIZED:
            return Notice(code=reason, message="file not readable by the service account")
        return Notice(code=reason, message="file could not be imported")

    @staticmethod
    def _notices(tally: _Tally) -> tuple[Notice, ...]:
        notices = []
        if total := tally.rejected.total():
            notices.append(Notice(code="rows_rejected", message=f"{tally.rejected_here} malformed rows rejected in "
                                  f"this interval or without a readable timestamp ({total} in the file)"))
        if tally.truncated:
            notices.append(Notice(code="max_rows", message="max_rows bound reached; remaining rows not read"))
        return tuple(notices)

    def _encode_cursor(self, request: SourceRequest, after: tuple[datetime, int] | None, emitted: int) -> str:
        """Signed with the deployment key, bound to the request scope and the staged copy's hash."""
        state: dict = {"f": self.staged.sha256[:16], "n": emitted}
        if after is not None:
            state |= {"t": (after[0] - _EPOCH) // _US, "r": after[1]}
        return encode_cursor(self.settings, request, state)

    def _decode_cursor(self, request: SourceRequest) -> tuple[tuple[datetime, int] | None, int]:
        """(after, emitted) of a cursor issued for this scope and staged copy; CursorInvalid otherwise."""
        if request.cursor is None:
            return None, 0
        st = decode_cursor(self.settings, request, request.cursor)

        def count(v: object) -> bool:
            return isinstance(v, int) and not isinstance(v, bool) and v >= 0

        if st.get("f") != self.staged.sha256[:16] or not count(st.get("n")):
            raise CursorInvalid
        if "t" not in st and "r" not in st:
            return None, st["n"]
        t, r = st.get("t"), st.get("r")
        if not (isinstance(t, int) and not isinstance(t, bool)) or not count(r):
            raise CursorInvalid
        try:
            return (_EPOCH + t * _US, r), st["n"]
        except OverflowError:
            raise CursorInvalid from None
