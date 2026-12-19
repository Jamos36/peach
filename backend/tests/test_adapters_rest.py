"""03E REST connector: config bounds, paging styles, repeated tokens, redirects, retries, rate limits, probes.
httpx.MockTransport only; structural fixtures only."""

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from pydantic import ValidationError

from argus.adapters.common import FieldMapping, MappingNotApproved
from argus.adapters.rest import RestAdapter, RestConnector, RetryPolicy, TokenBucket
from argus.contracts import AggregateRequest, Budgets, CoverageState, HealthStatus, Interval, SourceRequest
from argus.db import SourceConfig
from argus.net import EgressDenied
from argus.settings import Settings

BASE = "https://uam.corp.internal/api"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
IV = Interval(start=T0, end=T0 + timedelta(days=1))
SRC = SourceConfig(id="src-1", kind="rest", name="src-1", read_only=True, secret_ref="rest-src-1")
TOKEN = "tok-structural-value"  # test-only opaque token written to tmp secrets dir

MAPPING = FieldMapping(
    id="rest-map",
    version="1",
    approved=True,
    approved_by="reviewer-1",
    timestamp_field="ts",
    subject_field="subject.id",
    fields={"resource": "res", "source_event_id": "id"},
    timestamp_formats=("iso8601",),
    timestamps_carry_offset=True,
    precision="second",
)


def _connector(**kw):
    data = {
        "id": "uam-1",
        "version": "1",
        "approved": True,
        "approved_by": "reviewer-1",
        "base_url": BASE,
        "auth": {"kind": "bearer"},
        "health_path": "/health",
        "capabilities_path": "/capabilities",
        "capabilities_fields_path": "fields",
        "events_path": "/events",
        "params": {
            "subject_param": "subject",
            "subject_style": "repeat",
            "start_param": "from",
            "end_param": "to",
            "time_format": "iso8601",
        },
        "items_path": "data.items",
        "total_path": "data.total",
        "pagination": {
            "style": "token",
            "page_size_param": "limit",
            "token_param": "page_token",
            "next_token_path": "data.next",
        },
        "page_size": 2,
        "max_pages": 10,
        "mapping": MAPPING,
        "rate_limit": {"requests_per_second": 1000, "burst": 1000},
        "timeouts": {"connect_seconds": 5, "read_seconds": 10},
        "retry": {
            "max_attempts": 3,
            "backoff_initial_seconds": 0.5,
            "backoff_max_seconds": 4,
            "retry_after_cap_seconds": 5,
        },
    }
    return RestConnector.model_validate(data | kw)


def _settings(tmp_path, allow=("uam.corp.internal", "other.corp.internal")):
    secrets = tmp_path / "secrets"
    secrets.mkdir(exist_ok=True)
    (secrets / "rest-src-1").write_text(TOKEN, encoding="utf-8")
    return Settings(secrets_dir=secrets, state_dir=tmp_path / "state", egress_allowlist=frozenset(allow))


def _item(i, subj="subj-a", minutes=None):
    ts = T0 + timedelta(minutes=i if minutes is None else minutes)
    return {"id": f"ev-{i}", "ts": ts.isoformat(), "subject": {"id": subj}, "res": "res-1"}


class Server:
    """Records requests; `routes` maps path -> handler(request) -> Response."""

    def __init__(self, routes):
        self.routes, self.seen = routes, []

    def __call__(self, request):
        self.seen.append(request)
        handler = self.routes.get((request.url.host, request.url.path)) or self.routes.get(request.url.path)
        return handler(request) if handler else httpx.Response(404, json={})


def _adapter(tmp_path, routes, connector=None, sleeps=None, **kw):
    server = Server(routes)

    async def sleep(s):
        if sleeps is not None:
            sleeps.append(s)

    adapter = RestAdapter(
        SRC,
        connector or _connector(),
        _settings(tmp_path, **kw),
        transport=httpx.MockTransport(server),
        sleep=sleep,
    )
    return adapter, server


def _req(**kw):
    data = {
        "run_id": "run-1",
        "source_id": "src-1",
        "subject_refs": ("subj-a",),
        "fields": ("resource", "source_event_id"),
        "interval": IV,
    }
    return SourceRequest(**(data | kw))


def _pages(adapter, req):
    async def go():
        return [p async for p in adapter.stream_pages(req)]

    return asyncio.run(go())


def _token_pages(pages):
    """pages: list of (items, next_token). Serves by page_token param."""

    def handler(request):
        idx = int(request.url.params.get("page_token", "p0")[1:])
        items, nxt = pages[idx]
        return httpx.Response(200, json={"data": {"items": items, "next": nxt, "total": 5}})

    return handler


# --- configuration bounds ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "retry",
    [
        {"max_attempts": 0},
        {"max_attempts": -1},
        {"max_attempts": 11},
        {"max_attempts": None},
        {"max_attempts": float("inf")},
        {"backoff_max_seconds": float("inf")},
        {"backoff_initial_seconds": 0},
        {"retry_after_cap_seconds": float("inf")},
        {"retry_statuses": (400,)},
        {"retry_statuses": (404,)},
    ],
)
def test_unbounded_or_unsafe_retry_policies_are_rejected(retry):
    base = {
        "max_attempts": 3,
        "backoff_initial_seconds": 0.5,
        "backoff_max_seconds": 4,
        "retry_after_cap_seconds": 5,
    }
    with pytest.raises(ValidationError):
        RetryPolicy.model_validate(base | retry)


@pytest.mark.parametrize(
    "field, value",
    [
        ("events_path", "/../admin"),
        ("events_path", "https://elsewhere.internal/x"),
        ("events_path", "/x?a=1"),
        ("events_path", "//elsewhere.internal/x"),
        ("health_path", "relative"),
        ("base_url", "https://u:p" + "@uam.corp.internal"),
        ("base_url", "https://uam.corp.internal/?q=1"),
        ("base_url", "ftp://uam.corp.internal"),
        ("items_path", "data[0]"),
        ("pagination", {"style": "token", "page_size_param": "limit"}),
        ("pagination", {"style": "offset", "page_size_param": "limit"}),
    ],
)
def test_connector_definition_is_validated(field, value):
    with pytest.raises(ValidationError):
        _connector(**{field: value})


def test_unapproved_or_off_allowlist_connector_is_refused(tmp_path):
    with pytest.raises(MappingNotApproved):
        RestAdapter(SRC, _connector(approved=False, approved_by=None), _settings(tmp_path))
    with pytest.raises(EgressDenied):
        RestAdapter(SRC, _connector(), _settings(tmp_path, allow=("other.corp.internal",)))


# --- paging -----------------------------------------------------------------------------------------------


def test_token_paging_sends_scoped_params_and_auth(tmp_path):
    pages = [([_item(1), _item(2)], "p1"), ([_item(3), _item(4)], "p2"), ([_item(5)], None)]
    adapter, server = _adapter(tmp_path, {"/api/events": _token_pages(pages)})
    out = _pages(adapter, _req(subject_refs=("subj-a", "subj-b")))
    assert [e.source_event_id for p in out for e in p.events] == ["ev-1", "ev-2", "ev-3", "ev-4", "ev-5"]
    first = server.seen[0]
    assert first.url.params.get_list("subject") == ["subj-a", "subj-b"]
    assert (
        first.url.params["from"] == "2026-01-01T00:00:00Z"
        and first.url.params["to"] == "2026-01-02T00:00:00Z"
    )
    assert first.url.params["limit"] == "2" and "page_token" not in first.url.params
    assert server.seen[2].url.params["page_token"] == "p2"
    assert first.headers["Authorization"] == f"Bearer {TOKEN}"
    assert out[0].counts.matched_total == 5
    last = out[-1]
    assert last.next_cursor is None and last.coverage[0].state is CoverageState.examined
    assert last.coverage[0].processed_records == 5
    assert all(TOKEN not in str(p.model_dump()) for p in out)


def test_repeated_page_token_gives_partial_result_and_actionable_reason(tmp_path):
    pages = [([_item(1), _item(2)], "p1"), ([_item(3), _item(4)], "p1")]
    adapter, server = _adapter(tmp_path, {"/api/events": _token_pages(pages)})
    out = _pages(adapter, _req())
    assert len(server.seen) == 2 and len(out) == 2
    last = out[-1]
    assert [e.source_event_id for e in last.events] == ["ev-3", "ev-4"]  # page already received is kept
    assert last.truncated and not last.resumable and last.next_cursor is None
    assert (
        last.coverage[0].state is CoverageState.truncated and "repeated_page_token" in last.coverage[0].reason
    )
    [notice] = [w for w in last.warnings if w.code == "repeated_page_token"]
    assert "next-token path" in notice.message


def test_token_cycle_across_several_pages_is_detected(tmp_path):
    pages = [([_item(1)], "p1"), ([_item(2)], "p2"), ([_item(3)], "p1")]
    adapter, server = _adapter(tmp_path, {"/api/events": _token_pages(pages)})
    out = _pages(adapter, _req())
    assert len(server.seen) == 3 and out[-1].warnings[-1].code == "repeated_page_token"


def test_offset_paging(tmp_path):
    items = [_item(i) for i in range(1, 6)]

    def handler(request):
        off, n = int(request.url.params["offset"]), int(request.url.params["limit"])
        return httpx.Response(200, json={"data": {"items": items[off : off + n], "total": 5}})

    pagination = {"style": "offset", "page_size_param": "limit", "offset_param": "offset"}
    adapter, server = _adapter(tmp_path, {"/api/events": handler}, _connector(pagination=pagination))
    out = _pages(adapter, _req())
    assert sum(p.counts.returned for p in out) == 5 and len(server.seen) == 3


def test_link_header_paging_stays_on_origin(tmp_path):
    def handler(request):
        page = int(request.url.params.get("page", "0"))
        headers = {"Link": f'<{BASE}/events?page={page + 1}>; rel="next"'} if page < 2 else {}
        return httpx.Response(200, json={"data": {"items": [_item(page)]}}, headers=headers)

    adapter, _ = _adapter(
        tmp_path,
        {"/api/events": handler},
        _connector(pagination={"style": "link", "page_size_param": "limit"}),
    )
    out = _pages(adapter, _req())
    assert [e.source_event_id for p in out for e in p.events] == ["ev-0", "ev-1", "ev-2"]


def test_link_to_other_host_is_rejected(tmp_path):
    def handler(request):
        return httpx.Response(
            200,
            json={"data": {"items": [_item(1)]}},
            headers={"Link": '<https://other.corp.internal/api/events?page=1>; rel="next"'},
        )

    adapter, server = _adapter(
        tmp_path,
        {"/api/events": handler},
        _connector(pagination={"style": "link", "page_size_param": "limit"}),
    )
    out = _pages(adapter, _req())
    assert (
        out[-1].warnings[0].code == "off_domain_redirect"
        and out[-1].coverage[0].state is CoverageState.failed
    )
    assert {r.url.host for r in server.seen} == {"uam.corp.internal"}


def test_resume_from_cursor_and_max_pages(tmp_path):
    pages = [([_item(1)], "p1"), ([_item(2)], "p2"), ([_item(3)], None)]
    adapter, _ = _adapter(tmp_path, {"/api/events": _token_pages(pages)}, _connector(max_pages=1))
    first = _pages(adapter, _req())
    assert first[-1].truncated and first[-1].warnings[0].code == "max_pages" and first[-1].resumable
    rest = _pages(adapter, _req(cursor=first[0].next_cursor))
    assert [e.source_event_id for p in rest for e in p.events] == ["ev-2"]
    with pytest.raises(ValueError):
        _pages(adapter, _req(cursor=first[0].next_cursor, subject_refs=("subj-b",)))  # cursor bound to scope


def test_row_budget_truncates(tmp_path):
    pages = [([_item(1), _item(2)], "p1"), ([_item(3), _item(4)], None)]
    adapter, _ = _adapter(tmp_path, {"/api/events": _token_pages(pages)})
    out = _pages(adapter, _req(budget=Budgets(max_rows=2)))
    assert out[-1].truncated and out[-1].coverage[0].state is CoverageState.truncated
    assert sum(p.counts.returned for p in out) == 2


def test_out_of_scope_and_malformed_items_are_dropped_and_counted(tmp_path):
    items = [_item(1), _item(2, subj="subj-z"), _item(3, minutes=60 * 30), {"id": "ev-4"}, "x"]
    adapter, _ = _adapter(tmp_path, {"/api/events": _token_pages([(items, None)])})
    [page] = _pages(adapter, _req())
    assert [e.source_event_id for e in page.events] == ["ev-1"] and page.counts.rejected == 2
    codes = {w.code: w.message for w in page.warnings}
    assert codes["outside_scope"].startswith("2 records") and "missing_required=1" in codes["rows_rejected"]


# --- redirects, retries, rate limits, timeouts ------------------------------------------------------------


def _redirect(to):
    return lambda request: httpx.Response(302, headers={"Location": to})


def _ok(request):
    return httpx.Response(200, json={"fields": ["ts", "subject.id", "res", "id"]})


def test_off_domain_redirect_is_rejected_before_request(tmp_path):
    routes = {"/api/health": _redirect("https://other.corp.internal/api/health"), "/api/capabilities": _ok}
    adapter, server = _adapter(tmp_path, routes)
    health = asyncio.run(adapter.health())
    assert health.status is HealthStatus.unavailable and health.reason == "off_domain_redirect"
    assert [r.url.host for r in server.seen] == ["uam.corp.internal"]


def test_redirect_off_allowlist_is_denied_by_egress(tmp_path):
    adapter, server = _adapter(tmp_path, {"/api/health": _redirect("https://elsewhere.internal/x")})
    assert asyncio.run(adapter.health()).reason in {"egress_denied", "off_domain_redirect"}
    assert [r.url.host for r in server.seen] == ["uam.corp.internal"]


def test_same_origin_redirect_is_followed(tmp_path):
    routes = {"/api/health": _redirect(f"{BASE}/health2"), "/api/health2": _ok, "/api/capabilities": _ok}
    adapter, _ = _adapter(tmp_path, routes)
    assert asyncio.run(adapter.health()).status is HealthStatus.ok


def test_redirect_loops_are_bounded(tmp_path):
    adapter, server = _adapter(tmp_path, {"/api/health": _redirect(f"{BASE}/health")})
    assert asyncio.run(adapter.health()).reason == "too_many_redirects"
    assert len(server.seen) == 4  # first request + MAX_REDIRECTS


def _flaky(failures, then=None):
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) <= len(failures):
            return failures[len(calls) - 1]
        return then or httpx.Response(200, json={"data": {"items": [_item(1)], "next": None}})

    return handler


def test_transient_failures_retry_with_capped_backoff(tmp_path):
    sleeps = []
    adapter, server = _adapter(
        tmp_path, {"/api/events": _flaky([httpx.Response(503), httpx.Response(502)])}, sleeps=sleeps
    )
    [page] = _pages(adapter, _req())
    assert page.counts.returned == 1 and len(server.seen) == 3 and sleeps == [0.5, 1.0]


def test_retry_after_is_honoured_up_to_cap(tmp_path):
    sleeps = []
    adapter, _ = _adapter(
        tmp_path, {"/api/events": _flaky([httpx.Response(429, headers={"Retry-After": "2"})])}, sleeps=sleeps
    )
    assert _pages(adapter, _req())[0].counts.returned == 1 and sleeps == [2.0]
    adapter, server = _adapter(
        tmp_path, {"/api/events": _flaky([httpx.Response(429, headers={"Retry-After": "60"})])}
    )
    [page] = _pages(adapter, _req())
    assert page.warnings[0].code == "retry_after_exceeds_cap" and len(server.seen) == 1
    assert page.coverage[0].state is CoverageState.failed and page.resumable


def test_retries_stop_at_max_attempts(tmp_path):
    adapter, server = _adapter(tmp_path, {"/api/events": lambda r: httpx.Response(503)})
    [page] = _pages(adapter, _req())
    assert len(server.seen) == 3 and page.warnings[0].code == "http_503_retries_exhausted"


def test_non_transient_errors_are_not_retried(tmp_path):
    adapter, server = _adapter(tmp_path, {"/api/events": lambda r: httpx.Response(400)})
    assert _pages(adapter, _req())[0].warnings[0].code == "http_400" and len(server.seen) == 1


def test_timeouts_are_retried_then_reported(tmp_path):
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    adapter, server = _adapter(tmp_path, {"/api/events": handler})
    [page] = _pages(adapter, _req())
    assert page.warnings[0].code == "timeout_retries_exhausted" and len(server.seen) == 3
    assert adapter._client().timeout.read == 10


def test_token_bucket_spaces_requests_beyond_burst():
    now, sleeps = [0.0], []

    async def sleep(s):
        sleeps.append(s)

    bucket = TokenBucket(rate=2, burst=2, clock=lambda: now[0])

    async def go():
        for _ in range(4):
            await bucket.acquire(sleep)

    asyncio.run(go())
    assert sleeps == [0.5, 1.0]


def test_rate_limit_is_shared_per_source(tmp_path):
    conn = _connector(rate_limit={"requests_per_second": 1, "burst": 1}, id="uam-shared")
    a, _ = _adapter(tmp_path, {}, conn)
    b, _ = _adapter(tmp_path, {}, conn)
    assert a._bucket is b._bucket


# --- probes, estimate, aggregate --------------------------------------------------------------------------


def test_capability_probe_checks_mapped_fields(tmp_path):
    ok = {"/api/health": _ok, "/api/capabilities": _ok}
    adapter, _ = _adapter(tmp_path, ok)
    assert asyncio.run(adapter.health()).status is HealthStatus.ok
    lacking = {
        "/api/health": _ok,
        "/api/capabilities": lambda r: httpx.Response(200, json={"fields": ["ts"]}),
    }
    adapter, _ = _adapter(tmp_path, lacking)
    health = asyncio.run(adapter.health())
    assert health.status is HealthStatus.degraded and "subject.id" in health.reason
    adapter, _ = _adapter(tmp_path, {"/api/health": lambda r: httpx.Response(401)})
    assert asyncio.run(adapter.health()).status is HealthStatus.unauthorized


def test_estimate_uses_source_total_and_aggregate_is_unknown(tmp_path):
    adapter, server = _adapter(tmp_path, {"/api/events": _token_pages([([_item(1)], None)])})
    est = asyncio.run(adapter.estimate(_req()))
    assert est.rows == 5 and server.seen[0].url.params["limit"] == "1"
    agg = asyncio.run(adapter.aggregate(AggregateRequest(**_req().model_dump())))
    assert all(b.count is None for b in agg.buckets) and agg.coverage[0].state is CoverageState.unknown
    assert not adapter.capabilities().aggregate


def test_declared_retention_sets_the_floor_and_undeclared_stays_unknown(tmp_path):
    from datetime import UTC, datetime, timedelta

    now = datetime(2026, 4, 1, tzinfo=UTC)
    a = RestAdapter(SRC, _connector(retention_days=30), _settings(tmp_path), now=lambda: now)
    assert a.capabilities().retention_start == now - timedelta(days=30)
    assert RestAdapter(SRC, _connector(), _settings(tmp_path)).capabilities().retention_start is None
    with pytest.raises(ValueError):
        _connector(retention_days=0)
