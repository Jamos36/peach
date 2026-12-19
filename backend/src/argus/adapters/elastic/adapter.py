"""Elasticsearch / OpenSearch SourceAdapter over the REST API (httpx via argus.net, no vendor SDK).

Scope is enforced in the query (terms on the subject field, [start, end) range on the timestamp field, optional
tenant term) and re-checked on every returned hit; hits outside scope are dropped and counted, never returned.
Ordering is (timestamp, tiebreaker): `_shard_doc` inside an Elasticsearch point in time (PIT), otherwise a
configured unique keyword field. Pages follow `search_after`. A PIT is a snapshot with an explicit keep-alive:
its expiry is reported as `cursor_expired` with truncated coverage, never a silent restart. PITs are deleted
when a stream finishes and on cancel.

Mapping validation (04D): a renamed or removed subject or timestamp field makes the scoped query match nothing,
which would read as zero activity. Whenever an aggregate or a stream finds no record at all for the request,
`_field_caps` (fields: subject, timestamp and tenant when mapped; include_unmapped) is asked over the configured
indices and over the indices holding data in the request interval (index_filter); a field absent there, or
unmapped in any of them, fails the request with `mapping_field_missing` (coverage failed, never zero). The health
test runs the same check over all configured indices. Field names only; no record values are read.
"""

import hashlib
import re
import ssl
from collections import Counter
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Literal

import httpx
from pydantic import Field, PositiveFloat, PositiveInt, field_validator

from argus.contracts import (
    CONTRACT_VERSIONS,
    AggregateRequest,
    AggregateResult,
    Contract,
    CoverageState,
    Estimate,
    EventRef,
    EvidenceResult,
    EvidenceStatus,
    HealthStatus,
    Interval,
    Notice,
    Page,
    PageCounts,
    Provenance,
    SourceCapabilities,
    SourceHealth,
    SourceRequest,
)
from argus.db import SourceConfig
from argus.net import async_egress_client
from argus.settings import Settings

from ..common import (
    EPOCH,
    FieldMapping,
    RecordMapper,
    SourceError,
    bucket_step,
    coverage,
    decode_cursor,
    encode_cursor,
    explicit_buckets,
    flatten,
    request_json,
    require_approved,
)

ADAPTER = "elastic"
ADAPTER_VERSION = "0.1.0"
_EXPIRED = frozenset({"search_context_missing_exception"})
MAPPING_FIELD_MISSING = "mapping_field_missing"
_INDEX = re.compile(r"^[a-z0-9.][a-z0-9._*+-]*$")
# First versions with PIT usable for search_after: ES 7.12 (_shard_doc tiebreaker), OpenSearch 2.4.
_PIT_SINCE = {"elasticsearch": (7, 12), "opensearch": (2, 4)}


class ElasticOptions(Contract):
    """`SourceConfig.options` for kind "elastic". Every bound is site configuration; there are no defaults."""

    url: str
    flavor: Literal["elasticsearch", "opensearch"]
    index: str  # comma-separated specific indices, aliases or data streams the role may read
    scheme: Literal["apikey", "basic"]  # secret file holds the encoded API key, or "user:password"
    tiebreaker_field: str | None = None  # unique keyword field; required for OpenSearch and without PIT
    page_size: PositiveInt = Field(le=10_000)
    pit_keep_alive_seconds: PositiveInt
    timeout_seconds: PositiveFloat
    max_buckets: PositiveInt  # composite aggregation buckets per request; result truncated beyond
    max_bucket_pages: PositiveInt
    ca_file: str | None = None

    @field_validator("index")
    @classmethod
    def _specific(cls, v: str) -> str:
        parts = v.split(",")
        if any(p in ("*", "_all") or not _INDEX.match(p) for p in parts):
            raise ValueError("index must list specific indices, aliases or patterns, not all indices")
        return v


class ElasticAdapter:
    def __init__(
        self,
        source: SourceConfig,
        mapping: FieldMapping,
        settings: Settings,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        if source.kind != ADAPTER or not source.secret_ref:
            raise ValueError("source must be kind 'elastic' with a secret_ref")
        require_approved(mapping)
        self.source, self.mapping, self.settings, self.transport = source, mapping, settings, transport
        self.opts = ElasticOptions.model_validate(source.options)
        self._pit: bool | None = None  # probed PIT support
        self._pits: dict[str, set[str]] = {}  # run_id -> open PIT ids
        self._cancelled: set[str] = set()

    # --- protocol ---------------------------------------------------------------------------------

    def capabilities(self) -> SourceCapabilities:
        return SourceCapabilities(
            source_id=self.source.id,
            adapter=ADAPTER,
            contract_version=CONTRACT_VERSIONS["source_adapter"],
            aggregate=True,
            stream=True,
            evidence_lookup=True,
            cancel=True,
            snapshot_pagination=bool(self._pit),  # known after health() or the first request
            fields=("timestamp", "subject_ref", *sorted(self.mapping.fields)),
            max_page_size=self.opts.page_size,
        )

    async def health(self) -> SourceHealth:
        now = datetime.now(UTC)
        try:
            async with self._client() as client:
                self._pit = None
                await self._probe(client)
                missing = await self.missing_fields(client, None)
        except SourceError as e:
            status = HealthStatus.unauthorized if e.code == "unauthorized" else HealthStatus.unavailable
            return SourceHealth(source_id=self.source.id, status=status, checked_at=now, reason=e.code)
        if missing:
            return SourceHealth(source_id=self.source.id, status=HealthStatus.degraded, checked_at=now,
                                reason=f"{MAPPING_FIELD_MISSING}: {', '.join(missing)}")
        return SourceHealth(source_id=self.source.id, status=HealthStatus.ok, checked_at=now,
                            last_success_at=now)

    async def estimate(self, request: SourceRequest) -> Estimate:
        """Native `_count` over exactly the request scope."""
        query = self._query(request)
        try:
            async with self._client() as client:
                body = await request_json(client, "POST", f"/{self.opts.index}/_count", json={"query": query})
        except SourceError as e:
            return Estimate(source_id=self.source.id, basis="unavailable",
                            warnings=(Notice(code=e.code, message="native count failed"),))
        count = body.get("count")
        if _shards_failed(body) or not isinstance(count, int) or count < 0:
            return Estimate(source_id=self.source.id, queries=1, basis="native _count incomplete",
                            warnings=(Notice(code="shard_failures", message="count missed some shards"),))
        return Estimate(source_id=self.source.id, rows=count, queries=1, basis="native _count over request scope")

    async def aggregate(self, request: AggregateRequest) -> AggregateResult:
        """Composite aggregation (subject terms x UTC date_histogram), paged by after_key."""
        step = bucket_step(request)
        m, counts, after, truncated, notices = self.mapping, Counter(), None, False, []
        sources = [
            {"subject": {"terms": {"field": m.subject_field}}},
            {"bucket": {"date_histogram": {"field": m.timestamp_field, "time_zone": "UTC",
                                           "calendar_interval": "1d" if step == timedelta(days=1) else "1h"}}},
        ]
        body = {"size": 0, "track_total_hits": False, "query": self._query(request)}
        try:
            async with self._client() as client:
                for _ in range(self.opts.max_bucket_pages):
                    comp = {"size": self.opts.max_buckets, "sources": sources} | ({"after": after} if after else {})
                    res = await request_json(client, "POST", f"/{self.opts.index}/_search",
                                             json=body | {"aggs": {"scope": {"composite": comp}}})
                    if _shards_failed(res) or res.get("timed_out"):
                        truncated = True
                        notices.append(Notice(code="shard_failures", message="aggregation missed some shards"))
                        break
                    agg = (res.get("aggregations") or {}).get("scope") or {}
                    for b in agg.get("buckets") or []:
                        key = b.get("key") or {}
                        subject, start = key.get("subject"), _from_millis(key.get("bucket"))
                        if subject not in request.subject_refs or start is None or not isinstance(
                                b.get("doc_count"), int):
                            raise SourceError("invalid_response")
                        counts[(subject, start)] += b["doc_count"]
                    after = agg.get("after_key")
                    if not agg.get("buckets") or not after:
                        break
                else:
                    truncated = True
                    notices.append(Notice(code="max_bucket_pages", message="bucket page limit reached"))
                if not truncated and not counts and (missing := await self.missing_fields(client, request.interval)):
                    raise _FieldsMissing(missing)
        except _FieldsMissing as e:
            return AggregateResult(buckets=(), coverage=coverage(request, CoverageState.failed, MAPPING_FIELD_MISSING),
                                   truncated=False, warnings=(e.notice(),))
        except SourceError as e:
            state = CoverageState.unauthorized if e.code == "unauthorized" else CoverageState.failed
            return AggregateResult(buckets=(), coverage=coverage(request, state, e.code), truncated=False,
                                   warnings=(Notice(code=e.code, message="aggregation failed"),))
        per_subject = Counter()
        for (s, _), n in counts.items():
            per_subject[s] += n
        cov = (coverage(request, CoverageState.truncated, "aggregation incomplete") if truncated
               else coverage(request, CoverageState.examined, per_subject=per_subject))
        return AggregateResult(buckets=explicit_buckets(request, counts, complete=not truncated), coverage=cov,
                               truncated=truncated, warnings=tuple(notices))

    async def retention_floor(self, request: SourceRequest) -> datetime | None:
        """Retention floor (04D): `min` aggregation of the timestamp field over the configured indices (tenant
        term when given; every subject, no hits returned). None when the indices hold no record or the answer
        is incomplete (shard failures, timeout). Raises SourceError when the request fails."""
        self._check(request)
        filters = []
        if request.tenant is not None:
            if "tenant" not in self.mapping.fields:
                raise ValueError("tenant scope requested but the mapping has no tenant field")
            filters.append({"term": {self.mapping.fields["tenant"]: request.tenant}})
        body = {"size": 0, "track_total_hits": False, "query": {"bool": {"filter": filters}},
                "aggs": {"retention_floor": {"min": {"field": self.mapping.timestamp_field}}}}
        async with self._client() as client:
            res = await request_json(client, "POST", f"/{self.opts.index}/_search", json=body)
        if _shards_failed(res) or res.get("timed_out"):
            return None
        value = ((res.get("aggregations") or {}).get("retention_floor") or {}).get("value")
        if isinstance(value, bool) or not isinstance(value, int | float):
            return None
        return EPOCH + timedelta(milliseconds=value)

    async def stream_pages(self, request: SourceRequest) -> AsyncIterator[Page]:
        """Pages in (timestamp, tiebreaker) order. The cursor carries the PIT id, search_after values and
        per-subject counts; it is bound to the request scope."""
        self._check(request)
        first = request.cursor is None
        st = {"pit": None, "after": None, "emitted": 0, "exp": None, "counts": {}, "partial": None}
        if not first:
            st = decode_cursor(self.settings, request, request.cursor)
        limit, run = request.budget.max_rows, request.run_id
        size = min(request.page_size or self.opts.page_size, self.opts.page_size)
        keep_alive = timedelta(seconds=self.opts.pit_keep_alive_seconds)
        try:
            client = self._client()
        except SourceError as e:
            yield _failed(request, e, request.cursor, None)
            return
        async with client:
            try:
                pit_supported = await self._probe(client)
                if first and pit_supported:
                    st["pit"] = await self._open_pit(client)
                    st["exp"] = (datetime.now(UTC) + keep_alive).timestamp()
            except SourceError as e:
                yield _failed(request, e, request.cursor, None)
                return
            if st["pit"]:
                self._pits.setdefault(run, set()).add(st["pit"])
                if datetime.now(UTC).timestamp() >= st["exp"]:
                    yield self._expired(request, st)
                    return
            mapper = RecordMapper(self.mapping, self.source.id, Provenance(
                adapter=ADAPTER, adapter_version=ADAPTER_VERSION, retrieved_at=datetime.now(UTC),
                snapshot_ref=_snapshot_ref(st["pit"])))
            keep, counts = set(request.fields), Counter(st["counts"])
            while run not in self._cancelled:
                take = size if limit is None else max(0, min(size, limit - st["emitted"]))
                try:
                    body = await request_json(client, "POST", self._search_path(st),
                                              json=self._search_body(request, st, take + 1, first))
                except SourceError as e:
                    if e.error_type in _EXPIRED:
                        yield self._expired(request, st)
                        return
                    yield _failed(request, e, encode_cursor(self.settings, request, st), _ts(st["exp"]))
                    return
                hits = (body.get("hits") or {}).get("hits")
                if not isinstance(hits, list):
                    yield _failed(request, SourceError("invalid_response"), encode_cursor(self.settings, request, st),
                                  _ts(st["exp"]))
                    return
                if st["pit"]:
                    self._renew_pit(run, st, body.get("pit_id"), keep_alive)
                if _shards_failed(body) or body.get("timed_out"):
                    st["partial"] = "shard failures or timeout: some records may be missing"
                more, page = len(hits) > take, hits[:take]
                events, rejected, excluded = [], Counter(), 0
                for h in page:
                    ev = mapper.map(flatten(h.get("_source")), keep, f"{h.get('_index')}/{h.get('_id')}")
                    if isinstance(ev, str):
                        rejected[ev] += 1
                    elif ev.subject_ref not in request.subject_refs or not request.interval.contains(ev.timestamp):
                        excluded += 1
                    else:
                        events.append(ev)
                        counts[ev.subject_ref] += 1
                if page:
                    st["after"] = page[-1].get("sort")
                st["emitted"] += len(events)
                st["counts"] = dict(counts)
                budget_hit = more and limit is not None and st["emitted"] >= limit
                done = not more or budget_hit
                warnings = _page_notices(body if first else None, rejected, excluded, st["partial"] if done else None)
                if done and not budget_hit and not counts and not page:
                    try:  # nothing at all for the scope: a renamed filter field must not read as zero
                        missing = await self.missing_fields(client, request.interval)
                    except SourceError as e:
                        yield _failed(request, e, None, None)
                        return
                    if missing:
                        if st["pit"]:
                            await self._close_pit(client, st["pit"])
                            self._pits.get(run, set()).discard(st["pit"])
                        yield Page(events=(), counts=PageCounts(returned=0), truncated=False, resumable=False,
                                   coverage=coverage(request, CoverageState.failed, MAPPING_FIELD_MISSING),
                                   warnings=(_FieldsMissing(missing).notice(),))
                        return
                if done and st["pit"]:
                    if not await self._close_pit(client, st["pit"]):
                        warnings += (Notice(code="snapshot_cleanup_failed",
                                            message="point in time not deleted; it expires at its keep-alive"),)
                    self._pits.get(run, set()).discard(st["pit"])
                yield Page(
                    events=tuple(events),
                    counts=PageCounts(returned=len(events), matched_total=_exact_total(body) if first else None,
                                      rejected=rejected.total()),
                    coverage=self._final_coverage(request, st, counts, budget_hit) if done else (),
                    truncated=bool(done and (budget_hit or st["partial"])),
                    warnings=warnings,
                    next_cursor=None if done else encode_cursor(self.settings, request, st),
                    resumable=True,
                    cursor_expires_at=None if done else _ts(st["exp"]),
                )
                first = False
                if done:
                    return

    async def evidence_lookup(self, ref: EventRef, request: SourceRequest) -> EvidenceResult:
        """Re-fetch one hit by index and _id, inside the request scope only (never an unscoped get)."""
        self._check(request)
        index, sep, doc_id = (ref.raw_locator or "").partition("/")
        if ref.source_id != self.source.id or not sep or not index or not doc_id:
            return EvidenceResult(ref=ref, status=EvidenceStatus.not_found, reason="not a locator of this source")
        query = self._query(request)
        query["bool"]["filter"] += [{"ids": {"values": [doc_id]}}, {"term": {"_index": index}}]
        body = {"size": 1, "query": query, "_source": self.mapping.source_fields(request.fields)}
        try:
            async with self._client() as client:
                res = await request_json(client, "POST", f"/{self.opts.index}/_search", json=body)
        except SourceError as e:
            status = EvidenceStatus.unauthorized if e.code == "unauthorized" else EvidenceStatus.unavailable
            return EvidenceResult(ref=ref, status=status, reason=e.code)
        hits = (res.get("hits") or {}).get("hits") or []
        if not hits:
            return EvidenceResult(ref=ref, status=EvidenceStatus.not_found, reason="not found within request scope")
        mapper = RecordMapper(self.mapping, self.source.id, Provenance(
            adapter=ADAPTER, adapter_version=ADAPTER_VERSION, retrieved_at=datetime.now(UTC)))
        ev = mapper.map(flatten(hits[0].get("_source")), set(request.fields), ref.raw_locator)
        if isinstance(ev, str):
            return EvidenceResult(ref=ref, status=EvidenceStatus.not_found, reason=f"record rejected: {ev}")
        return EvidenceResult(ref=ref, status=EvidenceStatus.found, event=ev)

    async def cancel(self, run_id: str) -> None:
        """Stop streams of this run and delete their open PITs."""
        self._cancelled.add(run_id)
        pits = self._pits.pop(run_id, set())
        if pits:
            try:
                async with self._client() as client:
                    for pit in pits:
                        await self._close_pit(client, pit)
            except SourceError:
                pass  # unreleased PITs expire at their keep-alive

    async def missing_fields(self, client: httpx.AsyncClient, interval: Interval | None) -> tuple[str, ...]:
        """Mapped filter fields (subject, timestamp, tenant) the configured indices lack, by `_field_caps`
        (include_unmapped): absent from every index, or, with `interval`, unmapped in any index holding data in
        it (index_filter on the timestamp range; no such index: nothing to check). Raises SourceError."""
        m = self.mapping
        wanted = [m.subject_field, m.timestamp_field] + ([m.fields["tenant"]] if "tenant" in m.fields else [])
        params = {"fields": ",".join(wanted), "include_unmapped": "true"}
        path = f"/{self.opts.index}/_field_caps"
        res = await request_json(client, "POST", path, params=params, json={})
        missing = [f for f in wanted if not _mapped_somewhere((res.get("fields") or {}).get(f))]
        if missing or interval is None:
            return tuple(missing)
        rng = {"gte": _iso(interval.start), "lt": _iso(interval.end), "format": "strict_date_optional_time"}
        res = await request_json(client, "POST", path, params=params,
                                 json={"index_filter": {"range": {m.timestamp_field: rng}}})
        if not res.get("indices"):
            return ()  # no index holds records in the interval: an examined zero is true
        caps = res.get("fields") or {}
        return tuple(f for f in wanted if not _mapped_everywhere(caps.get(f)))

    # --- internals --------------------------------------------------------------------------------

    def _check(self, request: SourceRequest) -> None:
        if request.source_id != self.source.id:
            raise ValueError("request is for another source")

    def _client(self) -> httpx.AsyncClient:
        try:
            secret = self.settings.read_secret(self.source.secret_ref).get_secret_value()
        except (OSError, ValueError):
            raise SourceError("secret_unavailable") from None
        headers, auth = {"Accept": "application/json"}, None
        if self.opts.scheme == "apikey":
            headers["Authorization"] = f"ApiKey {secret}"
        else:
            user, _, password = secret.partition(":")
            auth = httpx.BasicAuth(user, password)
        kwargs = {}
        if self.transport is None and self.opts.ca_file:
            kwargs["verify"] = ssl.create_default_context(cafile=self.opts.ca_file)
        return async_egress_client(self.settings, transport=self.transport, base_url=self.opts.url,
                                   headers=headers, auth=auth, timeout=self.opts.timeout_seconds,
                                   follow_redirects=False, **kwargs)

    async def _probe(self, client: httpx.AsyncClient) -> bool:
        """GET / once: confirm the flavor and decide PIT support from the version."""
        if self._pit is None:
            version = (await request_json(client, "GET", "/")).get("version") or {}
            flavor = "opensearch" if version.get("distribution") == "opensearch" else "elasticsearch"
            if flavor != self.opts.flavor:
                raise SourceError("flavor_mismatch")
            number = tuple(int(x) for x in re.findall(r"\d+", str(version.get("number", "")))[:2])
            if len(number) < 2:
                raise SourceError("invalid_response")
            pit = number >= _PIT_SINCE[flavor]
            if (flavor == "opensearch" or not pit) and not self.opts.tiebreaker_field:
                raise SourceError("tiebreaker_field_required")
            self._pit = pit
        return self._pit

    def _query(self, request: SourceRequest) -> dict:
        m, iv = self.mapping, request.interval
        filters: list[dict] = [
            {"terms": {m.subject_field: list(request.subject_refs)}},
            {"range": {m.timestamp_field: {"gte": _iso(iv.start), "lt": _iso(iv.end),
                                           "format": "strict_date_optional_time"}}},
        ]
        if request.tenant is not None:
            if "tenant" not in m.fields:
                raise ValueError("tenant scope requested but the mapping has no tenant field")
            filters.append({"term": {m.fields["tenant"]: request.tenant}})
        return {"bool": {"filter": filters}}

    def _search_path(self, st: dict) -> str:
        return "/_search" if st["pit"] else f"/{self.opts.index}/_search"

    def _search_body(self, request: SourceRequest, st: dict, size: int, first: bool) -> dict:
        es_pit = st["pit"] and self.opts.flavor == "elasticsearch"
        tiebreak = {"_shard_doc": "asc"} if es_pit else {self.opts.tiebreaker_field: "asc"}
        body = {
            "size": size,
            "query": self._query(request),
            "sort": [{self.mapping.timestamp_field: "asc"}, tiebreak],
            "_source": self.mapping.source_fields(request.fields),
            "track_total_hits": first,
        }
        if st["pit"]:
            body["pit"] = {"id": st["pit"], "keep_alive": f"{self.opts.pit_keep_alive_seconds}s"}
        if st["after"] is not None:
            body["search_after"] = st["after"]
        return body

    async def _open_pit(self, client: httpx.AsyncClient) -> str:
        params = {"keep_alive": f"{self.opts.pit_keep_alive_seconds}s"}
        if self.opts.flavor == "elasticsearch":
            pit = (await request_json(client, "POST", f"/{self.opts.index}/_pit", params=params)).get("id")
        else:
            pit = (await request_json(client, "POST", f"/{self.opts.index}/_search/point_in_time",
                                      params=params)).get("pit_id")
        if not isinstance(pit, str) or not pit:
            raise SourceError("invalid_response")
        return pit

    async def _close_pit(self, client: httpx.AsyncClient, pit: str) -> bool:
        try:
            if self.opts.flavor == "elasticsearch":
                await request_json(client, "DELETE", "/_pit", json={"id": pit})
            else:
                await request_json(client, "DELETE", "/_search/point_in_time", json={"pit_id": [pit]})
        except SourceError as e:
            return e.code == "not_found"  # already gone
        return True

    def _renew_pit(self, run: str, st: dict, new_id: object, keep_alive: timedelta) -> None:
        if isinstance(new_id, str) and new_id and new_id != st["pit"]:
            self._pits.setdefault(run, set()).discard(st["pit"])
            self._pits[run].add(new_id)
            st["pit"] = new_id
        st["exp"] = (datetime.now(UTC) + keep_alive).timestamp()

    def _expired(self, request: SourceRequest, st: dict) -> Page:
        self._pits.get(request.run_id, set()).discard(st["pit"])
        return Page(
            events=(),
            counts=PageCounts(returned=0),
            coverage=coverage(request, CoverageState.truncated, "cursor_expired: remaining records not retrieved",
                              per_subject=None),
            truncated=True,
            warnings=(Notice(code="cursor_expired", message="snapshot expired before the stream finished; "
                                                             "remaining records were not retrieved and the "
                                                             "stream was not restarted"),),
            resumable=False,
        )

    @staticmethod
    def _final_coverage(request: SourceRequest, st: dict, counts: Counter, budget_hit: bool):
        if st["partial"]:
            return coverage(request, CoverageState.truncated, st["partial"], counts)
        if budget_hit:
            return coverage(request, CoverageState.truncated, "request budget max_rows reached", counts)
        return coverage(request, CoverageState.examined, per_subject=counts)


class _FieldsMissing(Exception):
    def __init__(self, fields: tuple[str, ...]):
        super().__init__(MAPPING_FIELD_MISSING)
        self.fields = fields

    def notice(self) -> Notice:
        return Notice(code=MAPPING_FIELD_MISSING,
                      message=f"mapped fields missing in the source indices: {', '.join(self.fields)}")


def _mapped_somewhere(caps: object) -> bool:
    return isinstance(caps, dict) and any(t != "unmapped" for t in caps)


def _mapped_everywhere(caps: object) -> bool:
    return _mapped_somewhere(caps) and "unmapped" not in caps


def _failed(request: SourceRequest, e: SourceError, cursor: str | None, expires: datetime | None) -> Page:
    state = CoverageState.unauthorized if e.code == "unauthorized" else CoverageState.failed
    return Page(
        events=(),
        counts=PageCounts(returned=0),
        coverage=coverage(request, state, e.code),
        truncated=False,
        warnings=(Notice(code=e.code, message="source request failed; resume from next_cursor if given"),),
        next_cursor=cursor,
        resumable=cursor is not None,
        cursor_expires_at=expires if cursor else None,
    )


def _page_notices(body: dict | None, rejected: Counter, excluded: int, partial: str | None) -> tuple[Notice, ...]:
    out = []
    total = ((body or {}).get("hits") or {}).get("total")
    if isinstance(total, dict) and total.get("relation") == "gte":
        out.append(Notice(code="total_lower_bound", message=f"native total is at least {total.get('value')}"))
    if n := rejected.total():
        out.append(Notice(code="rows_rejected", message=f"{n} unmappable records rejected: "
                          + ", ".join(f"{k}={v}" for k, v in sorted(rejected.items()))))
    if excluded:
        out.append(Notice(code="out_of_scope_dropped", message=f"{excluded} records outside scope dropped"))
    if partial:
        out.append(Notice(code="partial_results", message=partial))
    return tuple(out)


def _exact_total(body: dict) -> int | None:
    total = (body.get("hits") or {}).get("total")
    if isinstance(total, dict) and total.get("relation") == "eq" and isinstance(total.get("value"), int):
        return total["value"]
    return None


def _shards_failed(body: dict) -> bool:
    failed = (body.get("_shards") or {}).get("failed", 0)
    return not isinstance(failed, int) or failed > 0


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _ts(epoch: float | None) -> datetime | None:
    return None if epoch is None else datetime.fromtimestamp(epoch, UTC)


def _from_millis(v: object) -> datetime | None:
    if isinstance(v, bool) or not isinstance(v, int):
        return None
    return EPOCH + timedelta(milliseconds=v)


def _snapshot_ref(pit: str | None) -> str | None:
    return None if pit is None else "pit:" + hashlib.sha256(pit.encode()).hexdigest()[:16]
