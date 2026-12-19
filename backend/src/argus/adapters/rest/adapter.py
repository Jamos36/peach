"""SourceAdapter over one approved internal REST connector (03E).

Every request goes through the egress client, stays on the base URL's origin (redirects elsewhere are
rejected),
waits for the per-source token bucket and retries only transient failures within the connector's hard bounds.
"""

import asyncio
import email.utils
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime

import httpx

from argus.contracts import (
    CONTRACT_VERSIONS,
    AggregateRequest,
    AggregateResult,
    CoverageState,
    Estimate,
    EventRef,
    EvidenceResult,
    EvidenceStatus,
    HealthStatus,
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
from argus.net import EgressDenied, async_egress_client, check_endpoint
from argus.settings import Settings

from ..common import (
    MappingNotApproved,
    Now,
    RecordMapper,
    SourceError,
    coverage,
    declared_retention_start,
    decode_cursor,
    encode_cursor,
    explicit_buckets,
    flatten,
    utc_now,
)
from .config import RestConnector

ADAPTER = "rest"
ADAPTER_VERSION = "0.1.0"
MAX_REDIRECTS = 3

Sleep = Callable[[float], Awaitable[None]]


class TokenBucket:
    """Requests per second with a burst allowance. Callers reserve a token, then wait out any deficit."""

    def __init__(self, rate: float, burst: int, clock: Callable[[], float] = time.monotonic):
        self.rate, self.burst, self.clock = rate, burst, clock
        self.tokens, self.last = float(burst), clock()

    async def acquire(self, sleep: Sleep) -> None:
        now = self.clock()
        self.tokens = min(self.burst, self.tokens + (now - self.last) * self.rate) - 1
        self.last = now
        if self.tokens < 0:
            await sleep(-self.tokens / self.rate)


_BUCKETS: dict[tuple[str, float, int], TokenBucket] = {}  # one bucket per source and limit, across instances


def _at(body: object, path: str | None) -> object:
    """Value at a dotted JSON path, or None."""
    if not path:
        return None
    for part in path.split("."):
        if not isinstance(body, dict):
            return None
        body = body.get(part)
    return body


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("Retry-After")
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        return max(0.0, (email.utils.parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds())
    except (TypeError, ValueError):
        return None


class RestAdapter:
    def __init__(
        self,
        source: SourceConfig,
        connector: RestConnector,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Sleep = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        now: Now = utc_now,
    ):
        """`now`: wall clock for the declared retention floor (connector.retention_days)."""
        if not (connector.approved and connector.approved_by):
            raise MappingNotApproved(f"connector {connector.id}:{connector.version} is not approved")
        if connector.auth and not source.secret_ref:
            raise ValueError("connector auth needs SourceConfig.secret_ref")
        origin = check_endpoint(connector.base_url, settings)  # EgressDenied when not allowlisted
        self.source, self.c, self.settings, self.transport, self._sleep = (
            source,
            connector,
            settings,
            transport,
            sleep,
        )
        self._origin = (origin.scheme, origin.host, origin.port)
        self._mapper = RecordMapper(
            connector.mapping,
            source.id,
            Provenance(adapter=ADAPTER, adapter_version=ADAPTER_VERSION, retrieved_at=datetime.now(UTC)),
        )
        self._tag = config_hash(connector.model_dump(mode="json"))[:16]
        rl = connector.rate_limit
        self._bucket = _BUCKETS.setdefault(
            (source.id, rl.requests_per_second, rl.burst),
            TokenBucket(rl.requests_per_second, rl.burst, clock),
        )
        self._cancelled: set[str] = set()
        self._now = now

    @property
    def source_id(self) -> str:
        return self.source.id

    # --- protocol ---------------------------------------------------------------------------------

    def capabilities(self) -> SourceCapabilities:
        return SourceCapabilities(
            source_id=self.source_id,
            adapter=ADAPTER,
            contract_version=CONTRACT_VERSIONS["source_adapter"],
            aggregate=False,
            stream=True,
            evidence_lookup=False,
            cancel=True,
            snapshot_pagination=False,
            fields=("timestamp", "subject_ref", *sorted(self.c.mapping.fields)),
            max_page_size=self.c.page_size,
            retention_start=declared_retention_start(self.c.retention_days, self._now),
        )

    async def health(self) -> SourceHealth:
        """Probe the health endpoint, then the capabilities endpoint when configured: a field list there must
        contain every mapped field."""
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
            async with self._client() as client:
                await self._get(client, self.c.health_path, [])
                if self.c.capabilities_path:
                    body, _ = await self._get(client, self.c.capabilities_path, [])
                    listed = _at(body, self.c.capabilities_fields_path)
                    if self.c.capabilities_fields_path and not isinstance(listed, list):
                        return status(HealthStatus.degraded, "capabilities response has no field list")
                    if isinstance(listed, list) and (
                        missing := sorted(self.c.mapping.columns - set(map(str, listed)))
                    ):
                        return status(
                            HealthStatus.degraded,
                            f"source does not offer mapped fields: {', '.join(missing)}",
                        )
        except SourceError as e:
            return status(
                HealthStatus.unauthorized if e.code == "unauthorized" else HealthStatus.unavailable, e.code
            )
        return status(HealthStatus.ok)

    async def estimate(self, request: SourceRequest) -> Estimate:
        """Source-reported total for the scope (one page-size-1 request) when the connector has a total path."""
        self._check(request)
        if not self.c.total_path:
            return Estimate(source_id=self.source_id, basis="source reports no total")
        try:
            async with self._client() as client:
                body, _ = await self._get(client, self.c.events_path, self._params(request, 1, None))
        except SourceError as e:
            return Estimate(source_id=self.source_id, basis="unavailable", warnings=(self._notice(e),))
        total = _at(body, self.c.total_path)
        if not isinstance(total, int) or isinstance(total, bool) or total < 0:
            return Estimate(source_id=self.source_id, basis="source total missing or invalid")
        return Estimate(
            source_id=self.source_id,
            rows=total,
            queries=max(1, -(-total // self.c.page_size)),
            basis="source-reported total",
        )

    async def aggregate(self, request: AggregateRequest) -> AggregateResult:
        """No native aggregation: every bucket count is unknown, never zero."""
        self._check(request)
        return AggregateResult(
            buckets=explicit_buckets(request, Counter(), complete=False),
            coverage=coverage(request, CoverageState.unknown, "aggregation not supported by this connector"),
            truncated=False,
            warnings=(
                Notice(code="aggregate_unsupported", message="connector has no aggregation; stream instead"),
            ),
        )

    async def stream_pages(self, request: SourceRequest) -> AsyncIterator[Page]:
        self._check(request)
        pos, emitted = self._decode_cursor(request)
        fresh, limit, style = request.cursor is None, request.budget.max_rows, self.c.pagination.style
        size = min(request.page_size or self.c.page_size, self.c.page_size)
        keep = set(request.fields)
        seen: set[object] = {pos} if pos is not None else set()
        per_subject: Counter[str] = Counter()
        pages = 0
        async with self._client() as client:
            while request.run_id not in self._cancelled:
                take = size if limit is None else max(0, min(size, limit - emitted))
                if pages >= self.c.max_pages or take == 0:
                    code = "max_pages" if take else "max_rows"
                    yield Page(
                        events=(),
                        counts=PageCounts(returned=0),
                        truncated=True,
                        coverage=coverage(request, CoverageState.truncated, f"{code} bound reached"),
                        warnings=(Notice(code=code, message=f"{code} bound reached; continue from cursor"),),
                        next_cursor=self._encode_cursor(request, pos, emitted),
                        resumable=True,
                    )
                    return
                try:
                    url = pos if style == "link" and pos else self.c.events_path
                    params = [] if style == "link" and pos else self._params(request, take, pos)
                    body, response = await self._get(client, url, params)
                    items = _at(body, self.c.items_path)
                    if not isinstance(items, list):
                        raise SourceError("invalid_response", response.status_code)
                except SourceError as e:
                    yield Page(
                        events=(),
                        counts=PageCounts(returned=0),
                        truncated=False,
                        warnings=(self._notice(e),),
                        coverage=coverage(
                            request,
                            CoverageState.unauthorized if e.code == "unauthorized" else CoverageState.failed,
                            e.code,
                        ),
                        next_cursor=self._encode_cursor(request, pos, emitted),
                        resumable=True,
                    )
                    return
                pages += 1
                events, rejected, excluded = [], Counter(), 0
                for item in items:
                    ev = (
                        self._mapper.map(flatten(item), keep, None)
                        if isinstance(item, dict)
                        else "non_object_item"
                    )
                    if isinstance(ev, str):
                        rejected[ev] += 1
                    elif ev.subject_ref not in request.subject_refs or not request.interval.contains(
                        ev.timestamp
                    ):
                        excluded += (
                            1  # the source answered outside the scope we asked for: dropped, never widened
                        )
                    else:
                        events.append(ev)
                        per_subject[ev.subject_ref] += 1
                emitted += len(items)
                if style == "token":
                    nxt = _at(body, self.c.pagination.next_token_path)
                    nxt = None if nxt in (None, "") else str(nxt)
                elif style == "link":
                    nxt = response.links.get("next", {}).get("url")
                total = _at(body, self.c.total_path)
                if style == "offset":
                    nxt = (pos or 0) + len(items)
                    if len(items) < take or (isinstance(total, int) and nxt >= total):
                        nxt = None
                warnings = self._page_notices(rejected, excluded)
                counts = PageCounts(
                    returned=len(events),
                    rejected=rejected.total(),
                    matched_total=total if isinstance(total, int) and total >= 0 else None,
                )
                if nxt is not None and nxt in seen | {pos}:
                    warnings.append(
                        Notice(
                            code="repeated_page_token",
                            message=(
                                "source returned a page token already used in this stream; pages after it "
                                "were not retrieved. Check the connector's next-token path and the source's "
                                "paging, then rerun."
                            ),
                        )
                    )
                    yield Page(
                        events=tuple(events),
                        counts=counts,
                        truncated=True,
                        warnings=tuple(warnings),
                        coverage=coverage(
                            request,
                            CoverageState.truncated,
                            "repeated_page_token: paging stopped early; results are partial",
                        ),
                        resumable=False,
                    )
                    return
                seen.add(pos)
                pos = nxt
                budget_hit = pos is not None and limit is not None and emitted >= limit
                done = pos is None or budget_hit
                state, reason = (
                    (CoverageState.truncated, "request budget max_rows reached")
                    if budget_hit
                    else (CoverageState.examined, None)
                )
                yield Page(
                    events=tuple(events),
                    counts=counts,
                    truncated=budget_hit,
                    warnings=tuple(warnings),
                    coverage=coverage(
                        request, state, reason, per_subject if fresh and not budget_hit else None
                    )
                    if done
                    else (),
                    next_cursor=self._encode_cursor(request, pos, emitted) if pos is not None else None,
                    resumable=True,
                )
                if done:
                    return

    async def evidence_lookup(self, ref: EventRef, request: SourceRequest) -> EvidenceResult:
        self._check(request)
        return EvidenceResult(
            ref=ref,
            status=EvidenceStatus.unavailable,
            reason="evidence lookup is not supported by this connector",
        )

    async def cancel(self, run_id: str) -> None:
        self._cancelled.add(run_id)

    # --- internals --------------------------------------------------------------------------------

    def _check(self, request: SourceRequest) -> None:
        if request.source_id != self.source_id:
            raise ValueError("request is for another source")

    def _client(self) -> httpx.AsyncClient:
        headers = {"Accept": "application/json"}
        if self.c.auth:
            try:
                token = self.settings.read_secret(self.source.secret_ref).get_secret_value()
            except (OSError, ValueError):
                raise SourceError("secret_unavailable") from None
            headers[self.c.auth.header] = f"Bearer {token}" if self.c.auth.kind == "bearer" else token

        async def same_origin(request: httpx.Request) -> None:
            if (request.url.scheme, request.url.host, request.url.port) != self._origin:
                raise SourceError("off_domain_redirect")

        return async_egress_client(
            self.settings,
            transport=self.transport,
            base_url=self.c.base_url,
            headers=headers,
            timeout=self.c.timeouts.httpx(),
            follow_redirects=True,
            max_redirects=MAX_REDIRECTS,
            event_hooks={"request": [same_origin]},
        )

    def _params(self, request: SourceRequest, take: int, pos: object) -> list[tuple[str, str]]:
        p, pg = self.c.params, self.c.pagination

        def fmt(t: datetime) -> str:
            if p.time_format == "iso8601":
                return t.isoformat().replace("+00:00", "Z")
            return str(int(t.timestamp() * (1000 if p.time_format == "epoch_millis" else 1)))

        subjects = (
            [(p.subject_param, s) for s in request.subject_refs]
            if p.subject_style == "repeat"
            else [(p.subject_param, ",".join(request.subject_refs))]
        )
        out = [
            *subjects,
            (p.start_param, fmt(request.interval.start)),
            (p.end_param, fmt(request.interval.end)),
            (pg.page_size_param, str(take)),
        ]
        if pg.style == "token" and pos is not None:
            out.append((pg.token_param, str(pos)))
        elif pg.style == "offset":
            out.append((pg.offset_param, str(pos or 0)))
        return out

    async def _get(self, client: httpx.AsyncClient, url: str, params: list) -> tuple[dict, httpx.Response]:
        """GET with rate limiting and bounded retries of transient failures. Raises payload-free SourceError."""
        r = self.c.retry
        for attempt in range(1, r.max_attempts + 1):
            await self._bucket.acquire(self._sleep)
            wait, status = None, None
            try:
                response = await client.get(url, params=params or None)
            except EgressDenied:
                raise SourceError("egress_denied") from None
            except httpx.TooManyRedirects:
                raise SourceError("too_many_redirects") from None
            except httpx.TimeoutException:
                code = "timeout"
            except httpx.HTTPError:
                code = "transport_error"
            else:
                status = response.status_code
                if status in r.retry_statuses:
                    code, wait = f"http_{status}", _retry_after(response)
                elif status in (401, 403):
                    raise SourceError("unauthorized", status)
                elif status >= 300:
                    raise SourceError(f"http_{status}", status)
                else:
                    try:
                        body = response.json()
                    except ValueError:
                        raise SourceError("invalid_response", status) from None
                    if not isinstance(body, dict):
                        raise SourceError("invalid_response", status)
                    return body, response
            if attempt == r.max_attempts:
                raise SourceError(f"{code}_retries_exhausted", status)
            if wait is not None and wait > r.retry_after_cap_seconds:
                raise SourceError("retry_after_exceeds_cap", status)
            await self._sleep(
                wait
                if wait is not None
                else min(r.backoff_initial_seconds * 2 ** (attempt - 1), r.backoff_max_seconds)
            )
        raise AssertionError("unreachable")

    @staticmethod
    def _page_notices(rejected: Counter, excluded: int) -> list[Notice]:
        out = []
        if rejected:
            out.append(
                Notice(
                    code="rows_rejected",
                    message="records rejected on this page: "
                    + ", ".join(f"{k}={v}" for k, v in sorted(rejected.items())),
                )
            )
        if excluded:
            out.append(
                Notice(
                    code="outside_scope",
                    message=f"{excluded} records outside the requested subjects or "
                    "interval were returned by the source and dropped",
                )
            )
        return out

    @staticmethod
    def _notice(e: SourceError) -> Notice:
        return Notice(code=e.code, message="source request failed; no partial page was produced")

    def _encode_cursor(self, request: SourceRequest, pos: object, emitted: int) -> str:
        return encode_cursor(self.settings, request, {"v": self._tag, "n": emitted, "pos": pos})

    def _decode_cursor(self, request: SourceRequest) -> tuple[object, int]:
        if request.cursor is None:
            return None, 0
        state = decode_cursor(self.settings, request, request.cursor)
        n, pos = state.get("n"), state.get("pos")
        ok_pos = pos is None or (
            isinstance(pos, int) and not isinstance(pos, bool)
            if self.c.pagination.style == "offset"
            else isinstance(pos, str)
        )
        if state.get("v") != self._tag or not isinstance(n, int) or n < 0 or not ok_pos:
            raise ValueError("cursor does not belong to this connector version")
        return pos, n
