"""SourceAdapter over one approved, read-only SQL view (03D).

Each unit of work opens a connection whose transactions are read-only, runs one templated query with bound
parameters, rolls back and closes. Pages use a (timestamp, tiebreaker) keyset cursor bound to the view
version.
"""

import asyncio
import json
import re
from collections import Counter
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from argus.contracts import (
    CONTRACT_VERSIONS,
    AggregateBucket,
    AggregateRequest,
    AggregateResult,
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
    Provenance,
    SourceCapabilities,
    SourceHealth,
    SourceRequest,
    config_hash,
)
from argus.db import SourceConfig
from argus.net import EgressDenied, check_endpoint
from argus.settings import Settings

from ..common import (
    RecordMapper,
    bucket_step,
    coverage,
    decode_cursor,
    encode_cursor,
    floor_time,
    require_approved,
)
from .dialects import DIALECTS, Dialect, SqlOptions, TlsRequired
from .view import ApprovedView, Key, Templates, ViewCheck, check_columns

ADAPTER = "sql"
ADAPTER_VERSION = "0.1.0"
_LOCATOR = "key:"


class SqlUnavailable(RuntimeError):
    """The source cannot be queried. `code` is a stable reason; never carries query text or values."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code, self.detail = code, detail


Connect = Callable[[], Any]

UNAUTHORIZED = "unauthorized"
# Permission or authentication denials (04D), read from the driver error's code fields, never its message text:
# PostgreSQL SQLSTATE (psycopg `e.sqlstate`): 42501 insufficient_privilege, 28000/28P01 invalid authorization;
# MySQL error numbers (pymysql `e.args[0]`): 1142/1143 table/column access denied, 1044 database access denied,
# 1045 login denied; ODBC SQLSTATE (pyodbc `e.args[0]`): 28000 invalid authorization, and 42000 (syntax error
# *or* access violation) only with a SQL Server permission error number: 229/230 object/column permission
# denied, 262 statement permission denied, 300 VIEW SERVER STATE etc., 916 database access, 4060 cannot open
# database.
_PG_DENIED = frozenset({"42501", "28000", "28P01"})
_MYSQL_DENIED = frozenset({1142, 1143, 1044, 1045})
_MSSQL_DENIED = frozenset({229, 230, 262, 300, 916, 4060})
_ODBC_NATIVE = re.compile(r"\((\d{1,6})\)")


def _denied(e: BaseException) -> bool:
    """True when a DB-API driver error is a permission or authentication denial. Inspects code fields only; the
    ODBC message is searched for the native error number and is never kept."""
    state = getattr(e, "sqlstate", None)
    if isinstance(state, str):
        return state in _PG_DENIED
    args = getattr(e, "args", ())
    first = args[0] if args else None
    if isinstance(first, int) and not isinstance(first, bool):
        return first in _MYSQL_DENIED
    if isinstance(first, str) and len(first) == 5 and first.isalnum():
        if first == "28000":
            return True
        if first == "42000" and len(args) > 1 and isinstance(args[1], str):
            return any(int(n) in _MSSQL_DENIED for n in _ODBC_NATIVE.findall(args[1]))
    return False


def driver_error(code: str, e: BaseException) -> "SqlUnavailable":
    """Payload-free SqlUnavailable for a driver exception: `unauthorized` for a denial, else `code`; the detail is
    the exception class name only (driver messages may echo values)."""
    return SqlUnavailable(UNAUTHORIZED if _denied(e) else code, type(e).__name__)


class SqlSession:
    """Connection factory plus single-query units of work for one source and dialect."""

    def __init__(
        self, source: SourceConfig, dialect: Dialect, settings: Settings, connect: Connect | None = None
    ):
        self.source, self.dialect, self.settings = source, dialect, settings
        self._connect = connect
        self.unavailable: str | None = None
        if connect is None:
            driver = dialect.load_driver()
            if isinstance(driver, str):
                self.unavailable = driver
            else:
                self._driver = driver
                self._opts = SqlOptions.model_validate(source.options)

    def connect(self) -> Any:
        if self._connect is not None:
            return self._connect()
        if self.unavailable:
            raise SqlUnavailable("driver_unavailable", self.unavailable)
        try:
            # Database hosts obey the same egress allowlist as HTTP endpoints (scheme is a placeholder).
            check_endpoint(f"https://{self._opts.host}:{self._opts.port}/", self.settings)
        except EgressDenied as e:
            raise SqlUnavailable("egress_denied", str(e)) from e
        try:  # plaintext (or unverified TLS) only for hosts the operator listed for plain http
            check_endpoint(f"http://{self._opts.host}:{self._opts.port}/", self.settings)
            plaintext_ok = True
        except EgressDenied:
            plaintext_ok = False
        ca = self._opts.ca_file or (str(self.settings.ca_bundle) if self.settings.ca_bundle else None)
        password = (
            self.settings.read_secret(self.source.secret_ref).get_secret_value()
            if self.source.secret_ref
            else ""
        )
        try:
            return self.dialect.connect(self._driver, self._opts, password, ca_file=ca, plaintext_ok=plaintext_ok)
        except TlsRequired as e:
            raise SqlUnavailable("tls_required", str(e)) from e

    def run(self, sql: str, params: list[object] | None = None) -> tuple[list[tuple], list[str]]:
        """Run one read-only query; returns rows and column names. Driver errors become SqlUnavailable with the
        exception class only (driver messages may echo values)."""
        try:
            conn = self.connect()
        except SqlUnavailable:
            raise
        except Exception as e:
            raise driver_error("connect_failed", e) from e
        try:
            cur = conn.cursor()
            if self.dialect.begin:
                cur.execute(self.dialect.begin)
            cur.execute(sql, params or [])
            names = [d[0] for d in cur.description or ()]
            return [tuple(r) for r in cur.fetchall()], names
        except Exception as e:
            raise driver_error("query_failed", e) from e
        finally:
            try:
                conn.rollback()  # never commit
            finally:
                conn.close()


def _failed_state(e: "SqlUnavailable") -> CoverageState:
    return CoverageState.unauthorized if e.code == UNAUTHORIZED else CoverageState.failed


def check_view(view: ApprovedView, session: SqlSession) -> ViewCheck:
    """Compare the view's actual columns (from a zero-row probe) with the mapping. Use before approval."""
    _, names = session.run(Templates(view, session.dialect).probe())
    return check_columns(view, names)


class SqlViewAdapter:
    def __init__(
        self,
        source: SourceConfig,
        view: ApprovedView,
        settings: Settings,
        *,
        connect: Connect | None = None,
        dialect: Dialect | None = None,
    ):
        require_approved(view.mapping)
        self.source, self.view = source, view
        self.dialect = dialect or DIALECTS[view.dialect]
        self.session = SqlSession(source, self.dialect, settings, connect)
        self.t = Templates(view, self.dialect)
        self._zone = ZoneInfo(view.mapping.timezone) if view.mapping.timezone else None
        self._tag = config_hash(view.model_dump(mode="json"))[:16]
        self._mapper = RecordMapper(
            view.mapping,
            source.id,
            Provenance(adapter=ADAPTER, adapter_version=ADAPTER_VERSION, retrieved_at=datetime.now(UTC)),
        )
        self._cancelled: set[str] = set()

    @property
    def source_id(self) -> str:
        return self.source.id

    # --- protocol ---------------------------------------------------------------------------------

    def capabilities(self) -> SourceCapabilities:
        on = self.session.unavailable is None  # an absent driver disables this adapter only
        return SourceCapabilities(
            source_id=self.source_id,
            adapter=f"{ADAPTER}.{self.dialect.name}",
            contract_version=CONTRACT_VERSIONS["source_adapter"],
            aggregate=on,
            stream=on,
            evidence_lookup=on,
            cancel=True,
            snapshot_pagination=False,
            fields=("timestamp", "subject_ref", *sorted(self.view.mapping.fields)) if on else (),
            max_page_size=self.view.max_page_size,
        )

    async def health(self) -> SourceHealth:
        now = datetime.now(UTC)

        def status(s: HealthStatus, reason: str | None = None) -> SourceHealth:
            return SourceHealth(
                source_id=self.source_id,
                status=s,
                checked_at=now,
                reason=reason,
                last_success_at=now if s is HealthStatus.ok else None,
            )

        try:
            check = await asyncio.to_thread(check_view, self.view, self.session)
        except SqlUnavailable as e:
            return status(HealthStatus.unauthorized if e.code == UNAUTHORIZED else HealthStatus.unavailable, str(e))
        if not check.ok:
            return status(HealthStatus.degraded, f"view lacks mapped columns: {', '.join(check.missing)}")
        return status(HealthStatus.ok)

    async def estimate(self, request: SourceRequest) -> Estimate:
        self._check(request)
        try:
            rows, _ = await asyncio.to_thread(
                self.session.run, *self.t.count(request.subject_refs, *self._bounds(request.interval))
            )
        except SqlUnavailable as e:
            return Estimate(source_id=self.source_id, basis="unavailable", warnings=(self._notice(e),))
        n = int(rows[0][0])
        return Estimate(
            source_id=self.source_id,
            rows=n,
            queries=max(1, -(-n // self.view.max_page_size)),
            basis="native COUNT over the approved view",
            warnings=self._zone_notices(),
        )

    async def aggregate(self, request: AggregateRequest) -> AggregateResult:
        """One grouped COUNT per UTC bucket. Bucket bounds are bound parameters, so no dialect date functions
        or session time zones affect bucketing."""
        self._check(request)
        step = bucket_step(request)
        cap = request.budget.max_queries_per_source
        iv, t, buckets, ran, totals = (
            request.interval,
            floor_time(request.interval.start, step),
            [],
            0,
            Counter(),
        )
        warnings: list[Notice] = list(self._zone_notices())
        failure: SqlUnavailable | None = None
        while t < iv.end:
            biv = Interval(start=max(t, iv.start), end=min(t + step, iv.end))
            counts: dict[str, int] | None = None
            if failure is None and (cap is None or ran < cap) and request.run_id not in self._cancelled:
                try:
                    rows, _ = await asyncio.to_thread(
                        self.session.run, *self.t.count_by_subject(request.subject_refs, *self._bounds(biv))
                    )
                    counts = {str(s): int(n) for s, n in rows}
                    ran += 1
                except SqlUnavailable as e:
                    failure = e
            for s in request.subject_refs:
                c = None if counts is None else counts.get(s, 0)
                if c is not None:
                    totals[s] += c
                buckets.append(AggregateBucket(key=(("subject_ref", s),), interval=biv, count=c))
            t += step
        complete = all(b.count is not None for b in buckets)
        if failure:
            warnings.append(self._notice(failure))
            state, reason = _failed_state(failure), failure.code
        elif not complete:
            warnings.append(
                Notice(
                    code="query_budget",
                    message="query budget or cancellation left buckets uncounted; their counts are unknown",
                )
            )
            state, reason = CoverageState.truncated, "max_queries_per_source reached or run cancelled"
        else:
            state, reason = CoverageState.examined, None
        return AggregateResult(
            buckets=tuple(buckets),
            coverage=coverage(request, state, reason, totals if complete else None),
            truncated=not complete and failure is None,
            warnings=tuple(warnings),
        )

    async def snapshot(self, request: SourceRequest) -> str | None:
        """Snapshot marker of this scope (04B): hash of the view version, COUNT, MIN/MAX tiebreaker and MAX
        timestamp in scope. Detects inserts, deletes and key changes; an in-place update of non-key columns
        that keeps the count and extremes is not detected. Raises SqlUnavailable when the query fails."""
        self._check(request)
        rows, _ = await asyncio.to_thread(
            self.session.run, *self.t.snapshot(request.subject_refs, *self._bounds(request.interval))
        )
        n, lo, hi, last = rows[0]
        return "sql:" + config_hash([self._tag, int(n), str(lo), str(hi), str(last)])[:32]

    async def retention_floor(self, request: SourceRequest) -> datetime | None:
        """Retention floor (04D): MIN of the timestamp column over the whole approved view, as UTC. None when the
        view is empty or the value does not parse under the mapping. Raises SqlUnavailable when the query fails."""
        self._check(request)
        rows, _ = await asyncio.to_thread(self.session.run, *self.t.floor())
        value = rows[0][0] if rows else None
        if value is None:
            return None
        parsed = self._mapper.timestamp(value.isoformat() if isinstance(value, datetime) else str(value))
        return None if isinstance(parsed, str) else parsed[0]

    async def stream_pages(self, request: SourceRequest) -> AsyncIterator[Page]:
        """Pages ordered by (timestamp, tiebreaker) as stored in the view."""
        self._check(request)
        after, emitted = self._decode_cursor(request)
        fresh = request.cursor is None
        limit = request.budget.max_rows
        size = min(request.page_size or self.view.max_page_size, self.view.max_page_size)
        keep = set(request.fields)
        lo, hi = self._bounds(request.interval)
        per_subject: Counter[str] = Counter()
        first = True
        while request.run_id not in self._cancelled:
            take = size if limit is None else max(0, min(size, limit - emitted))
            if take == 0:
                yield Page(
                    events=(),
                    counts=PageCounts(returned=0),
                    truncated=True,
                    resumable=False,
                    coverage=coverage(
                        request, CoverageState.truncated, "request budget max_rows reached", None
                    ),
                    warnings=(Notice(code="max_rows", message="request budget max_rows reached"),),
                )
                return
            try:
                rows, _ = await asyncio.to_thread(
                    self.session.run, *self.t.page(request.subject_refs, lo, hi, after, take + 1)
                )
            except SqlUnavailable as e:
                yield Page(
                    events=(),
                    counts=PageCounts(returned=0),
                    truncated=False,
                    warnings=(self._notice(e),),
                    coverage=coverage(request, _failed_state(e), e.code, None),
                    next_cursor=request.cursor if first else self._encode_cursor(request, after, emitted),
                    resumable=True,
                )  # retry from the last completed page
                return
            more = len(rows) > take
            rows = rows[:take]
            events, rejected = [], Counter()
            for r in rows:
                ev = self._map(r, keep, request.interval)
                if isinstance(ev, str):
                    rejected[ev] += 1
                else:
                    events.append(ev)
                    per_subject[ev.subject_ref] += 1
            emitted += len(rows)
            if rows:
                after = self._key(rows[-1])
            budget_hit = more and limit is not None and emitted >= limit
            done = not more or budget_hit
            warnings = [*(self._zone_notices() if first else ())]
            if rejected:
                warnings.append(
                    Notice(
                        code="rows_rejected",
                        message="rows rejected on this page: "
                        + ", ".join(f"{k}={v}" for k, v in sorted(rejected.items())),
                    )
                )
            if budget_hit:
                state, reason = CoverageState.truncated, "request budget max_rows reached"
            else:
                state, reason = CoverageState.examined, None
            yield Page(
                events=tuple(events),
                counts=PageCounts(returned=len(events), rejected=rejected.total()),
                coverage=coverage(request, state, reason, per_subject if fresh and not budget_hit else None)
                if done
                else (),
                truncated=budget_hit,
                warnings=tuple(warnings),
                next_cursor=self._encode_cursor(request, after, emitted) if more else None,
                resumable=True,
            )
            first = False
            if done:
                return

    async def evidence_lookup(self, ref: EventRef, request: SourceRequest) -> EvidenceResult:
        """Find one record by tiebreaker key, only inside the request's subjects and interval."""
        self._check(request)
        loc = ref.raw_locator or ""
        try:
            if ref.source_id != self.source_id or not loc.startswith(_LOCATOR):
                raise ValueError
            key = json.loads(loc[len(_LOCATOR) :])
            if not isinstance(key, int | str) or isinstance(key, bool):
                raise TypeError
        except (ValueError, TypeError):
            return EvidenceResult(
                ref=ref, status=EvidenceStatus.not_found, reason="not a locator of this source"
            )
        try:
            rows, _ = await asyncio.to_thread(
                self.session.run, *self.t.lookup(request.subject_refs, *self._bounds(request.interval), key)
            )
        except SqlUnavailable as e:
            status = EvidenceStatus.unauthorized if e.code == UNAUTHORIZED else EvidenceStatus.unavailable
            return EvidenceResult(ref=ref, status=status, reason=e.code)
        if not rows:
            return EvidenceResult(
                ref=ref,
                status=EvidenceStatus.not_found,
                reason="no record with this key inside the requested scope",
            )
        if len(rows) > 1:
            return EvidenceResult(
                ref=ref, status=EvidenceStatus.not_found, reason="tiebreaker key is not unique in the view"
            )
        ev = self._map(rows[0], set(request.fields), request.interval)
        if isinstance(ev, str):
            return EvidenceResult(ref=ref, status=EvidenceStatus.not_found, reason=f"row rejected: {ev}")
        return EvidenceResult(ref=ref, status=EvidenceStatus.found, event=ev)

    async def cancel(self, run_id: str) -> None:
        self._cancelled.add(run_id)

    # --- internals --------------------------------------------------------------------------------

    def _check(self, request: SourceRequest) -> None:
        if request.source_id != self.source_id:
            raise ValueError("request is for another source")

    def _bounds(self, iv: Interval) -> tuple[datetime, datetime]:
        """Interval bounds as the column stores them: aware UTC, or naive wall-clock in the mapped zone."""
        if self._zone is None:
            return iv.start, iv.end
        return tuple(t.astimezone(self._zone).replace(tzinfo=None) for t in (iv.start, iv.end))

    def _zone_notices(self) -> tuple[Notice, ...]:
        now = datetime.now(UTC)
        if (
            self._zone is None
            or len({(now + timedelta(days=d)).astimezone(self._zone).utcoffset() for d in (0, 91, 182, 273)})
            == 1
        ):
            return ()  # no DST transitions this year
        return (
            Notice(
                code="local_time_column",
                message="timestamps are naive local time; rows in an ambiguous "
                "or skipped DST hour are rejected and native counts can include them",
            ),
        )

    def _key(self, row: tuple) -> Key:
        cols = self.view.columns
        return row[cols.index(self.view.mapping.timestamp_field)], row[
            cols.index(self.view.tiebreaker_column)
        ]

    def _map(self, row: tuple, keep: set[str], interval: Interval) -> NormalizedEvent | str:
        values = dict(zip(self.view.columns, row, strict=True))
        if not isinstance(values[self.view.mapping.timestamp_field], datetime | None):
            return "invalid_timestamp"  # the timestamp column must be a native temporal type
        for k, v in values.items():
            if isinstance(v, bytes | bytearray | memoryview):
                return "binary_value"
            if isinstance(v, datetime):
                values[k] = v.isoformat()  # read back by the mapping's "iso8601" format
            elif not isinstance(v, str | int | float | bool | None):
                values[k] = str(v)  # Decimal, UUID, date, time
        key = values[self.view.tiebreaker_column]
        ev = self._mapper.map(values, keep, _LOCATOR + json.dumps(key))
        if isinstance(ev, str):
            return ev
        if not interval.contains(ev.timestamp):
            return "outside_interval_after_conversion"
        return ev if ev.source_event_id else ev.model_copy(update={"source_event_id": str(key)})

    @staticmethod
    def _notice(e: SqlUnavailable) -> Notice:
        return Notice(code=e.code, message=e.detail or "source query failed")

    def _encode_cursor(self, request: SourceRequest, after: Key | None, emitted: int) -> str:
        state: dict = {"v": self._tag, "n": emitted}
        if after is not None:
            key = (
                after[1]
                if isinstance(after[1], int | str) and not isinstance(after[1], bool)
                else str(after[1])
            )
            state |= {"ts": after[0].isoformat(), "tb": key}
        return encode_cursor(self.session.settings, request, state)

    def _decode_cursor(self, request: SourceRequest) -> tuple[Key | None, int]:
        if request.cursor is None:
            return None, 0
        state = decode_cursor(self.session.settings, request, request.cursor)
        try:
            n = state["n"]
            if state["v"] != self._tag or not isinstance(n, int) or isinstance(n, bool) or n < 0:
                raise ValueError
            if "ts" not in state:
                return None, n
            tb = state["tb"]
            if not isinstance(tb, int | str) or isinstance(tb, bool):
                raise TypeError
            return (datetime.fromisoformat(state["ts"]), tb), n
        except (ValueError, KeyError, TypeError) as e:
            raise ValueError("cursor does not belong to this view version") from e
