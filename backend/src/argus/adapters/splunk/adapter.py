"""Splunk SourceAdapter over the REST search job API (httpx via argus.net, no SDK).

A job runs an approved base search with the request scope appended: a quoted subject pre-filter, an exact
`where` on the subject field (a quoted search term can still wildcard; `where` cannot), and earliest/latest
from the request interval ([start, end), Splunk's latest is exclusive). Values are always quoted and escaped,
never interpolated raw. Results of a finished job are a fixed artifact, so offset paging is stable.

A successful HTTP response can still be incomplete: a finalized job, a resultCount at the configured site
result limit, a limit message from Splunk, or fewer retrievable rows than resultCount all mark coverage
truncated. Jobs are deleted after the last page and cancelled on cancel().

Mapping validation (04D): a renamed or removed subject field makes the scoped search match nothing, which would
read as zero activity. Whenever an aggregate or a stream job returns no result at all, one bounded validation job
runs over the same interval: the approved base search with an adapter-generated pipeline only,
`search (<template>) | head <field_check_rows> | stats count AS argus_total, count(<field>) AS argus_f<i> ...`
over the subject, timestamp and (when mapped) tenant fields. It returns counts only, never record values, and is
not subject-scoped (a subject-scoped check could not tell a renamed field from a true zero). Records present but
a mapped field counted zero in the sample: `mapping_field_missing`, coverage failed (never zero). No records at
all in the interval: the zero is true. The health test runs it over the last day.
"""

import asyncio
import re
import ssl
import time
from collections import Counter
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import httpx
from pydantic import Field, NonNegativeFloat, PositiveFloat, PositiveInt, model_validator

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
    CursorInvalid,
    FieldMapping,
    MappingNotApproved,
    Now,
    RecordMapper,
    SourceError,
    bucket_step,
    coverage,
    declared_retention_start,
    decode_cursor,
    encode_cursor,
    explicit_buckets,
    request_json,
    require_approved,
    utc_now,
)

ADAPTER = "splunk"
ADAPTER_VERSION = "0.1.0"
JOBS = "/services/search/jobs"
_FIELD = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
# Template must be a plain base search: no pipes, subsearches, macros, time overrides (current and legacy) that
# could widen scope or write, and no backslash or parentheses, so `"` always toggles a string and the template
# cannot close the parentheses the adapter wraps it in.
_UNSAFE = re.compile(r"[|`\[\]\\()]|\b(?:earliest|latest|_index_earliest|_index_latest|(?:start|end)timeu?|"
                     r"(?:days|hours|minutes|months)ago|searchtimespan\w*)\s*=", re.IGNORECASE)
_SID = re.compile(r"[A-Za-z0-9_.@-]+")
_LIMIT_MSG = re.compile(r"maxresultrows|max_count|truncat|limit|exceed", re.IGNORECASE)
MAPPING_FIELD_MISSING = "mapping_field_missing"


class SearchTemplate(Contract):
    """Approved base search (e.g. `index=uam sourcetype=proc`). The adapter appends the scope; never edits."""

    id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    approved: bool
    approved_by: str | None = None
    search: str = Field(min_length=1)

    @model_validator(mode="after")
    def _check(self) -> "SearchTemplate":
        if self.approved and not self.approved_by:
            raise ValueError("an approved search must reference its approver")
        if _UNSAFE.search(self.search) or self.search.count('"') % 2 or "\n" in self.search:
            raise ValueError("search template must be a plain base search without pipes, subsearches, macros, "
                             "backslashes, parentheses or time modifiers")
        return self


class SplunkOptions(Contract):
    """`SourceConfig.options` for kind "splunk". Every bound is site configuration; there are no defaults."""

    url: str  # management endpoint, e.g. https://splunk.internal:8089
    page_size: PositiveInt = Field(le=50_000)  # rows per results request
    max_results: PositiveInt  # rows retrieved per stream at most
    result_limit: PositiveInt  # site maxresultrows / job result cap: reaching it means the result may be cut
    poll_interval_seconds: NonNegativeFloat
    poll_timeout_seconds: PositiveFloat
    job_ttl_seconds: PositiveInt
    timeout_seconds: PositiveFloat
    ca_file: str | None = None
    # events sampled (most recent first) by the mapping validation job; bounds its cost
    field_check_rows: PositiveInt = Field(default=10_000, le=1_000_000)


def quote(value: str) -> str:
    """SPL string literal: backslash and double quote escaped; usable in search terms and eval."""
    if any(c in value for c in "\r\n\0"):
        raise ValueError("control characters are not allowed in search values")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


class SplunkAdapter:
    def __init__(
        self,
        source: SourceConfig,
        mapping: FieldMapping,
        template: SearchTemplate,
        settings: Settings,
        transport: httpx.AsyncBaseTransport | None = None,
        *,
        retention_days: int | None = None,
        now: Now = utc_now,
    ):
        """`retention_days`: the index retention declared in the approved definition (frozenTimePeriodInSecs as
        days, rounded down); days before now - retention_days are `absent` (before_retention), never zero. Unset:
        retention unknown (nothing marked absent). Splunk's own floor would need a metadata or tstats search
        outside the approved template, so it is declared, not queried."""
        if source.kind != ADAPTER or not source.secret_ref:
            raise ValueError("source must be kind 'splunk' with a secret_ref")
        if retention_days is not None and retention_days < 1:
            raise ValueError("retention_days must be positive")
        self.retention_days, self._now = retention_days, now
        require_approved(mapping)
        if not (template.approved and template.approved_by):
            raise MappingNotApproved(f"search {template.id}:{template.version} is not approved")
        if not all(_FIELD.match(f) for f in mapping.columns):
            raise ValueError("mapped Splunk field names must match [A-Za-z_][A-Za-z0-9_.]*")
        self.source, self.mapping, self.template = source, mapping, template
        self.settings, self.transport = settings, transport
        self.opts = SplunkOptions.model_validate(source.options)
        self._jobs: dict[str, set[str]] = {}  # run_id -> live search ids
        self._cancelled: set[str] = set()

    # --- protocol ---------------------------------------------------------------------------------

    def capabilities(self) -> SourceCapabilities:
        return SourceCapabilities(
            source_id=self.source.id,
            adapter=ADAPTER,
            contract_version=CONTRACT_VERSIONS["source_adapter"],
            aggregate=True,
            stream=True,
            evidence_lookup=False,  # results live only as long as the job
            cancel=True,
            snapshot_pagination=True,  # offsets into a finished job's result artifact
            fields=("timestamp", "subject_ref", *sorted(self.mapping.fields)),
            max_page_size=self.opts.page_size,
            retention_start=declared_retention_start(self.retention_days, self._now),
        )

    async def health(self) -> SourceHealth:
        now = datetime.now(UTC)
        try:
            async with self._client() as client:
                await request_json(client, "GET", "/services/server/info", params={"output_mode": "json"})
                missing = await self.missing_fields(client, Interval(start=now - timedelta(days=1), end=now),
                                                    "health")
        except SourceError as e:
            status = HealthStatus.unauthorized if e.code == "unauthorized" else HealthStatus.unavailable
            return SourceHealth(source_id=self.source.id, status=status, checked_at=now, reason=e.code)
        if missing:
            return SourceHealth(source_id=self.source.id, status=HealthStatus.degraded, checked_at=now,
                                reason=f"{MAPPING_FIELD_MISSING}: {', '.join(missing)}")
        return SourceHealth(source_id=self.source.id, status=HealthStatus.ok, checked_at=now, last_success_at=now)

    async def estimate(self, request: SourceRequest) -> Estimate:
        self._check(request)
        return Estimate(source_id=self.source.id, queries=1,
                        basis="unavailable: Splunk reports a count only after the search job runs")

    def search_string(self, request: SourceRequest, tail: str) -> str:
        m = self.mapping
        values = [quote(s) for s in request.subject_refs]
        prefilter = " OR ".join(f"{m.subject_field}={v}" for v in values)
        exact = " OR ".join(f"'{m.subject_field}'={v}" for v in values)
        tenant = ""
        if request.tenant is not None:
            if "tenant" not in m.fields:
                raise ValueError("tenant scope requested but the mapping has no tenant field")
            tenant = f" {m.fields['tenant']}={quote(request.tenant)}"
            exact = f"({exact}) AND '{m.fields['tenant']}'={quote(request.tenant)}"
        return f"search ({self.template.search}) ({prefilter}){tenant} | where {exact} | {tail}"

    async def aggregate(self, request: AggregateRequest) -> AggregateResult:
        """`stats count` per UTC bucket and subject inside the same scoped job."""
        step = int(bucket_step(request).total_seconds())
        f = self.mapping.subject_field
        search = self.search_string(request, f"eval argus_bucket=floor(_time/{step})*{step} "
                                              f"| stats count by argus_bucket {f}")
        counts, reasons = Counter(), []
        try:
            async with self._client() as client:
                sid = await self._create(client, request.run_id, request.interval, search)
                try:
                    content = await self._wait(client, sid, request.run_id)
                    reasons = self._limit_reasons(content)
                    total, offset = content["resultCount"], 0
                    while offset < total:
                        res = await self._results(client, sid, offset, min(self.opts.page_size, total - offset))
                        rows = res.get("results") or []
                        reasons += self._message_reasons(res)
                        if not rows:
                            reasons.append("fewer_rows_than_result_count")
                            break
                        for r in rows:
                            b, s, n = r.get("argus_bucket"), r.get(f), r.get("count")
                            if s not in request.subject_refs or not str(b).isdigit() or not str(n).isdigit():
                                raise SourceError("invalid_response")
                            counts[(s, EPOCH + timedelta(seconds=int(b)))] += int(n)
                        offset += len(rows)
                finally:
                    await self._delete(client, sid, request.run_id)
                if not counts and not reasons and (missing := await self.missing_fields(
                        client, request.interval, request.run_id)):
                    return AggregateResult(buckets=(), truncated=False, warnings=(_missing_notice(missing),),
                                           coverage=coverage(request, CoverageState.failed, MAPPING_FIELD_MISSING))
        except SourceError as e:
            state = CoverageState.unauthorized if e.code == "unauthorized" else CoverageState.failed
            return AggregateResult(buckets=(), coverage=coverage(request, state, e.code), truncated=False,
                                   warnings=(Notice(code=e.code, message="search job failed"),))
        truncated = bool(reasons)
        per_subject = Counter()
        for (s, _), n in counts.items():
            per_subject[s] += n
        cov = (coverage(request, CoverageState.truncated, ",".join(sorted(set(reasons)))) if truncated
               else coverage(request, CoverageState.examined, per_subject=per_subject))
        return AggregateResult(buckets=explicit_buckets(request, counts, complete=not truncated), coverage=cov,
                               truncated=truncated, warnings=_reason_notices(reasons))

    async def stream_pages(self, request: SourceRequest) -> AsyncIterator[Page]:
        """Create (or resume) the scoped job, wait for it, then page its results by offset. The cursor
        carries the search id, offset and per-subject counts; it is bound to the request scope."""
        self._check(request)
        first = request.cursor is None
        st = {"sid": None, "offset": 0, "emitted": 0, "counts": {}}
        if not first:
            st = decode_cursor(self.settings, request, request.cursor)
            # signed, but the sid lands in a URL path: re-check it as strictly as a fresh one
            if not (isinstance(st.get("sid"), str) and _SID.fullmatch(st["sid"])
                    and all(_count(st.get(k)) for k in ("offset", "emitted"))
                    and isinstance(st.get("counts"), dict) and all(map(_count, st["counts"].values()))):
                raise CursorInvalid
        limit = min(self.opts.max_results, request.budget.max_rows if request.budget.max_rows is not None
                    else self.opts.max_results)
        fields = self.mapping.source_fields(request.fields)
        tail = f"fields {', '.join(fields)} | fields - _raw | sort 0 _time"
        run, ttl = request.run_id, timedelta(seconds=self.opts.job_ttl_seconds)
        try:
            client = self._client()
        except SourceError as e:
            yield _failed(request, e, request.cursor)
            return
        async with client:
            try:
                if first:
                    st["sid"] = await self._create(client, run, request.interval, self.search_string(request, tail))
                self._jobs.setdefault(run, set()).add(st["sid"])
                content = await self._wait(client, st["sid"], run)
            except SourceError as e:
                if e.code == "not_found" and not first:
                    yield _expired(request)
                elif e.code in ("search_failed", "poll_timeout", "cancelled"):
                    await self._delete(client, st["sid"], run)
                    yield _failed(request, e, None)
                else:
                    yield _failed(request, e, encode_cursor(self.settings, request, st) if st["sid"] else None)
                return
            if run in self._cancelled:
                return
            total, reasons = content["resultCount"], self._limit_reasons(content)
            if total == 0 and not reasons:  # nothing at all: a renamed filter field must not read as zero
                try:
                    missing = await self.missing_fields(client, request.interval, run)
                except SourceError as e:
                    await self._delete(client, st["sid"], run)
                    yield _failed(request, e, None)
                    return
                if missing:
                    await self._delete(client, st["sid"], run)
                    yield Page(events=(), counts=PageCounts(returned=0), truncated=False, resumable=False,
                               coverage=coverage(request, CoverageState.failed, MAPPING_FIELD_MISSING),
                               warnings=(_missing_notice(missing),))
                    return
            provenance = Provenance(adapter=ADAPTER, adapter_version=ADAPTER_VERSION,
                                    retrieved_at=datetime.now(UTC), snapshot_ref=f"splunk-job:{st['sid']}")
            mapper = RecordMapper(self.mapping, self.source.id, provenance)
            keep, counts = set(request.fields), Counter(st["counts"])
            while run not in self._cancelled:
                take = max(0, min(self.opts.page_size, limit - st["emitted"], total - st["offset"]))
                rows: list = []
                if take:
                    try:
                        res = await self._results(client, st["sid"], st["offset"], take)
                    except SourceError as e:
                        yield _expired(request) if e.code == "not_found" else _failed(
                            request, e, encode_cursor(self.settings, request, st), datetime.now(UTC) + ttl)
                        return
                    rows = res.get("results")
                    if not isinstance(rows, list):
                        yield _failed(request, SourceError("invalid_response"), encode_cursor(self.settings, request, st))
                        return
                    reasons += self._message_reasons(res)
                    if not rows:
                        reasons.append("fewer_rows_than_result_count")
                events, rejected, excluded = [], Counter(), 0
                for r in rows:
                    ev = mapper.map(r if isinstance(r, dict) else {}, keep, None)
                    if isinstance(ev, str):
                        rejected[ev] += 1
                    elif ev.subject_ref not in request.subject_refs or not request.interval.contains(ev.timestamp):
                        excluded += 1
                    else:
                        events.append(ev)
                        counts[ev.subject_ref] += 1
                st["offset"] += len(rows)
                st["emitted"] += len(events)
                st["counts"] = dict(counts)
                more = st["offset"] < total and not (take and not rows)
                budget_hit = more and st["emitted"] >= limit
                done = not more or budget_hit
                warnings = _page_notices(rejected, excluded)
                if done:
                    warnings += _reason_notices(reasons)
                    await self._delete(client, st["sid"], run)
                yield Page(
                    events=tuple(events),
                    counts=PageCounts(returned=len(events), rejected=rejected.total(),
                                      matched_total=total if first and not reasons else None),
                    coverage=_final_coverage(request, counts, reasons, budget_hit) if done else (),
                    truncated=bool(done and (reasons or budget_hit)),
                    warnings=warnings,
                    next_cursor=None if done else encode_cursor(self.settings, request, st),
                    resumable=True,
                    cursor_expires_at=None if done else datetime.now(UTC) + ttl,
                )
                first = False
                if done:
                    return

    async def evidence_lookup(self, ref: EventRef, request: SourceRequest) -> EvidenceResult:
        self._check(request)
        return EvidenceResult(ref=ref, status=EvidenceStatus.unavailable,
                              reason="Splunk results are job-scoped; rerun the scoped search")

    async def cancel(self, run_id: str) -> None:
        """Cancel this run's live jobs (Splunk removes a cancelled job's results)."""
        self._cancelled.add(run_id)
        sids = self._jobs.pop(run_id, set())
        if sids:
            try:
                async with self._client() as client:
                    for sid in sids:
                        try:
                            await request_json(client, "POST", f"{JOBS}/{sid}/control",
                                               data={"action": "cancel", "output_mode": "json"})
                        except SourceError:
                            pass  # job already gone or expires at its ttl
            except SourceError:
                pass

    def field_check_search(self) -> str:
        """The validation search: approved base search plus an adapter-generated, value-free counting pipeline."""
        stats = ", ".join(f"count({f}) AS argus_f{i}" for i, f in enumerate(self._checked_fields()))
        return (f"search ({self.template.search}) | head {self.opts.field_check_rows} "
                f"| stats count AS argus_total, {stats}")

    async def missing_fields(self, client: httpx.AsyncClient, interval: Interval, run_id: str) -> tuple[str, ...]:
        """Mapped filter fields counted zero in a bounded sample of the approved search over `interval` while the
        sample holds records; () when they are present or no record exists. Raises SourceError."""
        wanted = self._checked_fields()
        sid = await self._create(client, run_id, interval, self.field_check_search())
        try:
            content = await self._wait(client, sid, run_id)
            rows = (await self._results(client, sid, 0, 1)).get("results") if content["resultCount"] else []
        finally:
            await self._delete(client, sid, run_id)
        if not rows:
            return ()
        row = rows[0] if isinstance(rows, list) and isinstance(rows[0], dict) else {}
        counts = [row.get(k) for k in ("argus_total", *(f"argus_f{i}" for i in range(len(wanted))))]
        if not all(isinstance(c, str | int) and not isinstance(c, bool) and str(c).isdigit() for c in counts):
            raise SourceError("invalid_response")
        if int(counts[0]) == 0:
            return ()
        return tuple(f for f, n in zip(wanted, counts[1:], strict=True) if int(n) == 0)

    def _checked_fields(self) -> list[str]:
        m = self.mapping
        return [m.subject_field, m.timestamp_field] + ([m.fields["tenant"]] if "tenant" in m.fields else [])

    # --- internals --------------------------------------------------------------------------------

    def _check(self, request: SourceRequest) -> None:
        if request.source_id != self.source.id:
            raise ValueError("request is for another source")

    def _client(self) -> httpx.AsyncClient:
        try:
            token = self.settings.read_secret(self.source.secret_ref).get_secret_value()
        except (OSError, ValueError):
            raise SourceError("secret_unavailable") from None
        kwargs = {}
        if self.transport is None and self.opts.ca_file:
            kwargs["verify"] = ssl.create_default_context(cafile=self.opts.ca_file)
        return async_egress_client(self.settings, transport=self.transport, base_url=self.opts.url,
                                   headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                                   timeout=self.opts.timeout_seconds, follow_redirects=False, **kwargs)

    async def _create(self, client: httpx.AsyncClient, run_id: str, iv: Interval, search: str) -> str:
        body = await request_json(client, "POST", JOBS, data={
            "search": search,
            "earliest_time": f"{iv.start.timestamp():.6f}",
            "latest_time": f"{iv.end.timestamp():.6f}",
            "exec_mode": "normal",
            "timeout": str(self.opts.job_ttl_seconds),
            "output_mode": "json",
        })
        sid = body.get("sid")
        if not isinstance(sid, str) or not _SID.fullmatch(sid):
            raise SourceError("invalid_response")
        self._jobs.setdefault(run_id, set()).add(sid)
        return sid

    async def _wait(self, client: httpx.AsyncClient, sid: str, run: str) -> dict:
        """Poll until done. Raises SourceError search_failed / poll_timeout / cancelled."""
        deadline = time.monotonic() + self.opts.poll_timeout_seconds
        while True:
            if run in self._cancelled:
                raise SourceError("cancelled")
            body = await request_json(client, "GET", f"{JOBS}/{sid}", params={"output_mode": "json"})
            try:
                content = body["entry"][0]["content"]
            except (KeyError, IndexError, TypeError):
                raise SourceError("invalid_response") from None
            if content.get("isFailed") or content.get("dispatchState") == "FAILED":
                raise SourceError("search_failed")
            if content.get("isDone") or content.get("dispatchState") == "DONE":
                count = content.get("resultCount")
                if isinstance(count, str) and count.isdigit():
                    count = int(count)
                if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                    raise SourceError("invalid_response")
                return content | {"resultCount": count}
            if time.monotonic() >= deadline:
                await request_json(client, "POST", f"{JOBS}/{sid}/control",
                                   data={"action": "cancel", "output_mode": "json"})
                raise SourceError("poll_timeout")
            await asyncio.sleep(self.opts.poll_interval_seconds)

    async def _results(self, client: httpx.AsyncClient, sid: str, offset: int, count: int) -> dict:
        return await request_json(client, "GET", f"{JOBS}/{sid}/results",
                                  params={"output_mode": "json", "offset": offset, "count": count})

    async def _delete(self, client: httpx.AsyncClient, sid: str | None, run: str) -> None:
        if not sid:
            return
        try:
            await request_json(client, "DELETE", f"{JOBS}/{sid}", params={"output_mode": "json"})
        except SourceError:
            pass  # expires at its ttl
        self._jobs.get(run, set()).discard(sid)

    def _limit_reasons(self, content: dict) -> list[str]:
        reasons = self._message_reasons(content)
        if content.get("isFinalized") in (True, 1, "1", "true"):
            reasons.append("job_finalized")
        if content["resultCount"] >= self.opts.result_limit:
            reasons.append("result_limit_reached")
        return reasons

    @staticmethod
    def _message_reasons(body: dict) -> list[str]:
        """Only a code is kept; message text is never copied."""
        msgs = body.get("messages") or []
        if isinstance(msgs, dict):
            msgs = [{"text": t} for v in msgs.values() for t in (v if isinstance(v, list) else [v])]
        texts = [m.get("text", "") for m in msgs if isinstance(m, dict)]
        return ["source_limit_message"] if any(isinstance(t, str) and _LIMIT_MSG.search(t) for t in texts) else []


def _count(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _final_coverage(request: SourceRequest, counts: Counter, reasons: list[str], budget_hit: bool):
    if reasons:
        return coverage(request, CoverageState.truncated, ",".join(sorted(set(reasons))), counts)
    if budget_hit:
        return coverage(request, CoverageState.truncated, "max results bound reached", counts)
    return coverage(request, CoverageState.examined, per_subject=counts)


_REASON_TEXT = {
    "job_finalized": "search was finalized before completion",
    "result_limit_reached": "result count reached the configured result limit; more records may exist",
    "source_limit_message": "Splunk reported a result limit or truncation",
    "fewer_rows_than_result_count": "fewer rows were retrievable than the job's result count",
}


def _reason_notices(reasons: list[str]) -> tuple[Notice, ...]:
    return tuple(Notice(code=r, message=_REASON_TEXT[r]) for r in sorted(set(reasons)))


def _page_notices(rejected: Counter, excluded: int) -> tuple[Notice, ...]:
    out = []
    if n := rejected.total():
        out.append(Notice(code="rows_rejected", message=f"{n} unmappable records rejected: "
                          + ", ".join(f"{k}={v}" for k, v in sorted(rejected.items()))))
    if excluded:
        out.append(Notice(code="out_of_scope_dropped", message=f"{excluded} records outside scope dropped"))
    return tuple(out)


def _missing_notice(fields: tuple[str, ...]) -> Notice:
    return Notice(code=MAPPING_FIELD_MISSING,
                  message=f"mapped fields missing in the approved search's records: {', '.join(fields)}")


def _failed(request: SourceRequest, e: SourceError, cursor: str | None, expires: datetime | None = None) -> Page:
    state = CoverageState.unauthorized if e.code == "unauthorized" else CoverageState.failed
    return Page(events=(), counts=PageCounts(returned=0), coverage=coverage(request, state, e.code),
                truncated=False, next_cursor=cursor, resumable=cursor is not None,
                cursor_expires_at=expires if cursor else None,
                warnings=(Notice(code=e.code, message="search job failed; resume from next_cursor if given"),))


def _expired(request: SourceRequest) -> Page:
    return Page(events=(), counts=PageCounts(returned=0), truncated=True, resumable=False,
                coverage=coverage(request, CoverageState.truncated, "cursor_expired: remaining records not retrieved"),
                warnings=(Notice(code="cursor_expired", message="search job expired before the stream finished; "
                                                                 "remaining records were not retrieved and the "
                                                                 "search was not rerun"),))
