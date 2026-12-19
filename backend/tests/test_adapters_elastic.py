"""03B Elasticsearch/OpenSearch adapter against an in-memory fake replaying the documented REST shapes
(GET /, _pit / _search/point_in_time, _search with search_after and composite aggs, _count).
Structural fixtures only; no real cluster. Site validation against native totals is in docs/sources/elastic.md."""

import asyncio
import base64
import json
import logging
from collections import Counter
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from argus.adapters.common import FieldMapping, MappingNotApproved, decode_cursor, encode_cursor, flatten
from argus.adapters.elastic import ElasticAdapter
from argus.contracts import (
    AggregateRequest,
    Budgets,
    CoverageState,
    EventRef,
    EvidenceStatus,
    HealthStatus,
    Interval,
    SourceAdapter,
    SourceRequest,
)
from argus.db import SourceConfig
from argus.settings import Settings

T0 = datetime(2026, 1, 1, tzinfo=UTC)
IV = Interval(start=T0, end=T0 + timedelta(days=2))
HOST = "es.internal"
MAPPING = FieldMapping(id="map-es", version="1", approved=True, approved_by="reviewer-1", timestamp_field="ts",
                       subject_field="subj", fields={"resource": "res", "action": "act"},
                       timestamp_formats=("iso8601", "epoch_millis"), timestamps_carry_offset=True,
                       precision="millisecond")
OPTS = {"url": f"https://{HOST}:9200", "flavor": "elasticsearch", "index": "uam-1,uam-2", "scheme": "apikey",
        "page_size": 2, "pit_keep_alive_seconds": 60, "timeout_seconds": 5, "max_buckets": 2,
        "max_bucket_pages": 50}


def _iso(i):
    return (T0 + timedelta(minutes=i)).isoformat().replace("+00:00", "Z")


def _doc(n, subj="subj-a", minute=0, **extra):
    return {"_index": "uam-1", "_id": f"id-{n}", "_source": {"ts": _iso(minute), "subj": subj, "res": f"res-{n}",
                                                            "act": "act-1", "uid": f"u-{n:03d}", **extra}}


def _ms(value):
    return int(datetime.fromisoformat(value).timestamp() * 1000)


class FakeCluster:
    """Evaluates the filter/sort/search_after/composite subset the adapter emits."""

    def __init__(self, docs, flavor="elasticsearch", version="8.11.0"):
        self.docs, self.flavor, self.version = docs, flavor, version
        self.calls: list[tuple[str, str, dict | None, httpx.Headers]] = []
        self.pits: set[str] = set()
        self.opened = 0
        self.fail_search_at: int | None = None  # nth _search call raises a transport error
        self.searches = 0
        self.expire_pits = False
        self.rotate_pit = False
        self.ignore_query = False
        self.total_relation = "eq"
        self.shard_failures = 0
        self.status_override: tuple[int, dict] | None = None
        # index mappings (field names) besides fields seen in documents: an empty index is still mapped
        self.mappings: dict[str, set[str]] = {"uam-1": {"ts", "subj", "res", "act", "uid"}}

    def transport(self):
        return httpx.MockTransport(self.handle)

    def _match(self, query):
        if self.ignore_query:
            return list(enumerate(self.docs))
        out = []
        for pos, d in enumerate(self.docs):
            src, ok = d["_source"], True
            for f in query["bool"]["filter"]:
                kind, spec = next(iter(f.items()))
                if kind == "terms":
                    (field, vals), = spec.items()
                    ok &= src.get(field) in vals
                elif kind == "term":
                    (field, val), = spec.items()
                    ok &= (d["_index"] if field == "_index" else src.get(field)) == val
                elif kind == "range":
                    (field, r), = spec.items()
                    ok &= _ms(r["gte"]) <= _ms(src[field]) < _ms(r["lt"])
                elif kind == "ids":
                    ok &= d["_id"] in spec["values"]
            if ok:
                out.append((pos, d))
        return out

    def _sort_key(self, pos, d, sort):
        key = []
        for clause in sort:
            (field, _), = clause.items()
            key.append(pos if field == "_shard_doc" else _ms(d["_source"][field]) if field == "ts"
                       else d["_source"][field])
        return key

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        path, method = request.url.path, request.method
        self.calls.append((method, path, body, request.headers))
        if self.status_override:
            return httpx.Response(self.status_override[0], json=self.status_override[1])
        if path == "/":
            v = {"number": self.version} | ({"distribution": "opensearch"} if self.flavor == "opensearch" else {})
            return httpx.Response(200, json={"version": v})
        if method == "POST" and path.endswith(("/_pit", "/_search/point_in_time")):
            self.opened += 1
            pit = f"pit-{self.opened}"
            self.pits.add(pit)
            return httpx.Response(200, json={"id": pit} if path.endswith("_pit") else {"pit_id": pit})
        if method == "DELETE":
            pit = body["id"] if path == "/_pit" else body["pit_id"][0]
            if pit not in self.pits:
                return httpx.Response(404, json={"error": {"type": "resource_not_found_exception"}})
            self.pits.discard(pit)
            return httpx.Response(200, json={"succeeded": True, "num_freed": 1})
        if path.endswith("/_field_caps"):
            return httpx.Response(200, json=self._field_caps(request.url.params["fields"].split(","), body or {}))
        if path.endswith("/_count"):
            return httpx.Response(200, json={"count": len(self._match(body["query"])), "_shards": {"failed": self.shard_failures}})
        if path.endswith("/_search"):
            self.searches += 1
            if self.fail_search_at == self.searches:
                raise httpx.ConnectError("connection reset")
            resp = {"timed_out": False, "_shards": {"total": 1, "failed": self.shard_failures}}
            if "pit" in body:
                pit = body["pit"]["id"]
                if self.expire_pits or pit not in self.pits:
                    return httpx.Response(404, json={"error": {"type": "search_context_missing_exception",
                                                               "reason": "No search context found for id"}})
                if self.rotate_pit:
                    self.pits.discard(pit)
                    pit = pit + "r"
                    self.pits.add(pit)
                resp["pit_id"] = pit
            matched = self._match(body["query"])
            if "aggs" in body:
                return httpx.Response(200, json=resp | {"aggregations": {"scope": self._composite(
                    matched, body["aggs"]["scope"]["composite"])}})
            rows = sorted(((self._sort_key(p, d, body.get("sort", [])), d) for p, d in matched), key=lambda r: r[0])
            if "search_after" in body:
                rows = [r for r in rows if r[0] > body["search_after"]]
            hits = [{"_index": d["_index"], "_id": d["_id"], "_source": d["_source"], "sort": k}
                    for k, d in rows[: body["size"]]]
            resp["hits"] = {"hits": hits}
            if body.get("track_total_hits"):
                resp["hits"]["total"] = {"value": len(matched), "relation": self.total_relation}
            return httpx.Response(200, json=resp)
        return httpx.Response(400, json={"error": {"type": "unexpected_call"}})

    def _field_caps(self, wanted, body):
        """`_field_caps` with include_unmapped and an optional index_filter (range on one field)."""
        fields = {i: set(f) for i, f in self.mappings.items()}
        for d in self.docs:
            fields.setdefault(d["_index"], set()).update(flatten(d["_source"]))
        indices = sorted(fields)
        if "index_filter" in body:
            (f, r), = body["index_filter"]["range"].items()
            indices = sorted({d["_index"] for d in self.docs if f in d["_source"]
                              and _ms(r["gte"]) <= _ms(d["_source"][f]) < _ms(r["lt"])})
        caps = {}
        for name in wanted:
            have = [i for i in indices if name in fields[i]]
            lack = [i for i in indices if name not in fields[i]]
            entry = {"keyword": {"type": "keyword", "searchable": True, "aggregatable": True}} if have else {}
            if have and lack:
                entry["unmapped"] = {"type": "unmapped", "searchable": False, "aggregatable": False, "indices": lack}
            if entry:
                caps[name] = entry
        return {"indices": indices, "fields": caps}

    def _composite(self, matched, comp):
        step = 86_400_000 if comp["sources"][1]["bucket"]["date_histogram"]["calendar_interval"] == "1d" \
            else 3_600_000
        counts = Counter((d["_source"]["subj"], _ms(d["_source"]["ts"]) // step * step) for _, d in matched)
        keys = sorted(counts)
        if "after" in comp:
            keys = [k for k in keys if k > (comp["after"]["subject"], comp["after"]["bucket"])]
        page = keys[: comp["size"]]
        out = {"buckets": [{"key": {"subject": s, "bucket": b}, "doc_count": counts[(s, b)]} for s, b in page]}
        if page:
            out["after_key"] = {"subject": page[-1][0], "bucket": page[-1][1]}
        return out

    def searches_bodies(self):
        return [b for m, p, b, _ in self.calls if p.endswith("/_search")]


def _settings(tmp_path, allow=(HOST,)):
    secrets = tmp_path / "secrets"
    secrets.mkdir(exist_ok=True)
    (secrets / "es-key").write_text("a2V5LWlkOmtleQ==\n")
    (secrets / "es-basic").write_text("reader-1:pw-1\n")
    return Settings(secrets_dir=secrets, state_dir=tmp_path / "state", egress_allowlist=frozenset(allow))


def _adapter(tmp_path, fake, allow=(HOST,), secret_name="es-key", **opts):
    src = SourceConfig(id="src-1", kind="elastic", name="es-1", read_only=True, secret_ref=secret_name,
                       options=OPTS | opts)
    return ElasticAdapter(src, MAPPING, _settings(tmp_path, allow), transport=fake.transport())


def _req(**kw):
    return SourceRequest(**({"run_id": "run-1", "source_id": "src-1", "subject_refs": ("subj-a",),
                             "fields": ("resource",), "interval": IV} | kw))


def _pages(adapter, req, stop_after=None, between=None):
    async def go():
        out = []
        async for p in adapter.stream_pages(req):
            out.append(p)
            if between and len(out) == 1:
                await between()
            if stop_after and len(out) >= stop_after:
                break
        return out
    return asyncio.run(go())


def _ids(pages):
    return [e.raw_locator for p in pages for e in p.events]


def test_protocol_and_capabilities(tmp_path):
    a = _adapter(tmp_path, FakeCluster([]))
    assert isinstance(a, SourceAdapter)
    assert asyncio.run(a.health()).status is HealthStatus.ok
    caps = a.capabilities()
    assert caps.adapter == "elastic" and caps.snapshot_pagination and caps.max_page_size == 2


def test_unapproved_mapping_and_unbounded_index_refused(tmp_path):
    src = SourceConfig(id="src-1", kind="elastic", name="es-1", read_only=True, secret_ref="es-key", options=OPTS)
    with pytest.raises(MappingNotApproved):
        ElasticAdapter(src, MAPPING.model_copy(update={"approved": False}), _settings(tmp_path))
    with pytest.raises(ValueError):
        _adapter(tmp_path, FakeCluster([]), index="uam-1,*")


def test_repeated_timestamps_across_pages_no_dupes_or_gaps_and_totals_reconcile(tmp_path):
    docs = [_doc(n) for n in range(5)] + [_doc(9, subj="subj-b")]  # five identical timestamps
    fake = FakeCluster(docs)
    a = _adapter(tmp_path, fake)
    pages = _pages(a, _req())
    assert _ids(pages) == [f"uam-1/id-{n}" for n in range(5)]
    assert [p.counts.returned for p in pages] == [2, 2, 1]
    assert pages[0].counts.matched_total == 5 == asyncio.run(a.estimate(_req())).rows
    assert all(p.resumable for p in pages) and pages[-1].next_cursor is None
    assert pages[0].cursor_expires_at is not None
    cov = pages[-1].coverage
    assert [(c.state, c.processed_records) for c in cov] == [(CoverageState.examined, 5)]
    # snapshot: one PIT, _shard_doc tiebreak, deleted at the end
    assert fake.opened == 1 and fake.pits == set()
    assert all(b["sort"][1] == {"_shard_doc": "asc"} and b["pit"]["id"] for b in fake.searches_bodies())
    assert a._pits["run-1"] == set()


def test_rotated_pit_id_is_followed_and_the_latest_is_deleted(tmp_path):
    fake = FakeCluster([_doc(n) for n in range(3)])
    fake.rotate_pit = True
    pages = _pages(_adapter(tmp_path, fake), _req())
    assert len(_ids(pages)) == 3 and fake.pits == set()


def test_scope_is_never_widened_in_requests(tmp_path):
    fake = FakeCluster([_doc(0)])
    a = _adapter(tmp_path, fake)
    _pages(a, _req(subject_refs=("subj-a", "subj-c")))
    asyncio.run(a.estimate(_req(subject_refs=("subj-a", "subj-c"))))
    asyncio.run(a.aggregate(AggregateRequest(**_req(subject_refs=("subj-a", "subj-c")).model_dump())))
    bodies = [b for _, p, b, _ in fake.calls if p.endswith(("/_search", "/_count"))]
    assert len(bodies) >= 3
    for b in bodies:
        assert b["query"] == {"bool": {"filter": [
            {"terms": {"subj": ["subj-a", "subj-c"]}},
            {"range": {"ts": {"gte": "2026-01-01T00:00:00.000000Z", "lt": "2026-01-03T00:00:00.000000Z",
                              "format": "strict_date_optional_time"}}}]}}
    assert fake.searches_bodies()[0]["_source"] == ["res", "subj", "ts"]
    with pytest.raises(ValueError):
        _pages(a, _req(tenant="tenant-1"))  # tenant not mapped: cannot be scoped, so refused


def test_out_of_scope_hits_from_source_are_dropped_and_reported(tmp_path):
    fake = FakeCluster([_doc(0), _doc(1, subj="subj-b"), _doc(2, minute=60 * 24 * 5)])
    fake.ignore_query = True
    pages = _pages(_adapter(tmp_path, fake, page_size=10), _req())
    assert _ids(pages) == ["uam-1/id-0"]
    assert any(n.code == "out_of_scope_dropped" for n in pages[0].warnings)


def test_interrupted_page_resumes_from_cursor_with_same_remaining_events(tmp_path):
    docs = [_doc(n, minute=n // 2) for n in range(7)]
    expected = _ids(_pages(_adapter(tmp_path, FakeCluster(docs)), _req()))
    fake = FakeCluster(docs)
    fake.fail_search_at = 2
    a = _adapter(tmp_path, fake)
    first = _pages(a, _req())
    assert len(first) == 2 and first[1].events == () and first[1].resumable and first[1].next_cursor
    assert first[1].coverage[0].state is CoverageState.failed and first[1].coverage[0].reason == "transport_error"
    assert fake.pits  # snapshot kept for the resume
    rest = _pages(a, _req(cursor=first[1].next_cursor))
    assert _ids(first) + _ids(rest) == expected
    assert fake.opened == 1 and fake.pits == set()
    assert rest[-1].coverage[0].processed_records == 7  # counts carried by the cursor


def test_pit_expired_at_source_is_explicit_partial_not_a_restart(tmp_path):
    fake = FakeCluster([_doc(n) for n in range(5)])
    a = _adapter(tmp_path, fake)
    first = _pages(a, _req(), stop_after=1)
    fake.expire_pits = True
    rest = _pages(a, _req(cursor=first[0].next_cursor))
    assert len(rest) == 1 and rest[0].events == () and rest[0].truncated and not rest[0].resumable
    assert rest[0].next_cursor is None
    assert [n.code for n in rest[0].warnings] == ["cursor_expired"]
    assert rest[0].coverage[0].state is CoverageState.truncated and rest[0].coverage[0].processed_records is None
    assert fake.opened == 1  # no new snapshot opened


def test_cursor_past_keep_alive_is_expired_without_querying(tmp_path):
    fake = FakeCluster([_doc(n) for n in range(5)])
    a = _adapter(tmp_path, fake)
    first = _pages(a, _req(), stop_after=1)
    state = decode_cursor(a.settings, _req(), first[0].next_cursor) | {"exp": 0}
    before = fake.searches
    rest = _pages(a, _req(cursor=encode_cursor(a.settings, _req(), state)))
    assert rest[0].warnings[0].code == "cursor_expired" and fake.searches == before


def test_cursor_bound_to_scope(tmp_path):
    fake = FakeCluster([_doc(n) for n in range(5)])
    a = _adapter(tmp_path, fake)
    first = _pages(a, _req(), stop_after=1)
    with pytest.raises(ValueError):
        _pages(a, _req(subject_refs=("subj-a", "subj-b"), cursor=first[0].next_cursor))


def test_cancel_deletes_pit_and_stops(tmp_path):
    fake = FakeCluster([_doc(n) for n in range(5)])
    a = _adapter(tmp_path, fake)
    pages = _pages(a, _req(), between=lambda: a.cancel("run-1"))
    assert len(pages) == 1 and fake.opened == 1 and fake.pits == set()
    assert any(m == "DELETE" and p == "/_pit" for m, p, _, _ in fake.calls)


def test_opensearch_pit_with_configured_tiebreaker(tmp_path):
    docs = [_doc(n) for n in range(3)]
    fake = FakeCluster(docs, flavor="opensearch", version="2.11.0")
    a = _adapter(tmp_path, fake, flavor="opensearch", tiebreaker_field="uid")
    pages = _pages(a, _req())
    assert len(_ids(pages)) == 3 and fake.opened == 1 and fake.pits == set()
    assert all(b["sort"][1] == {"uid": "asc"} for b in fake.searches_bodies())
    assert ("DELETE", "/_search/point_in_time") in [(m, p) for m, p, _, _ in fake.calls]
    assert ("POST", "/uam-1,uam-2/_search/point_in_time") in [(m, p) for m, p, _, _ in fake.calls]


def test_opensearch_without_pit_uses_search_after_and_requires_tiebreaker(tmp_path):
    fake = FakeCluster([_doc(n) for n in range(3)], flavor="opensearch", version="2.3.0")
    a = _adapter(tmp_path, fake, flavor="opensearch", tiebreaker_field="uid")
    pages = _pages(a, _req())
    assert len(_ids(pages)) == 3 and fake.opened == 0
    assert not a.capabilities().snapshot_pagination
    assert all("pit" not in b for b in fake.searches_bodies())
    assert all(p.cursor_expires_at is None for p in pages)
    b = _adapter(tmp_path, FakeCluster([], flavor="opensearch", version="2.3.0"), flavor="opensearch")
    assert asyncio.run(b.health()).reason == "tiebreaker_field_required"


def test_flavor_mismatch_is_unavailable(tmp_path):
    a = _adapter(tmp_path, FakeCluster([], flavor="opensearch", version="2.11.0"))
    h = asyncio.run(a.health())
    assert h.status is HealthStatus.unavailable and h.reason == "flavor_mismatch"


def test_total_lower_bound_is_flagged_not_exact(tmp_path):
    fake = FakeCluster([_doc(n) for n in range(3)])
    fake.total_relation = "gte"
    pages = _pages(_adapter(tmp_path, fake), _req())
    assert pages[0].counts.matched_total is None
    assert any(n.code == "total_lower_bound" for n in pages[0].warnings)


def test_shard_failures_mark_coverage_truncated(tmp_path):
    fake = FakeCluster([_doc(n) for n in range(3)])
    fake.shard_failures = 1
    a = _adapter(tmp_path, fake)
    pages = _pages(a, _req())
    assert pages[-1].truncated and pages[-1].coverage[0].state is CoverageState.truncated
    assert asyncio.run(a.estimate(_req())).rows is None


def test_budget_max_rows_truncates_and_releases_pit(tmp_path):
    fake = FakeCluster([_doc(n) for n in range(5)])
    pages = _pages(_adapter(tmp_path, fake), _req(budget=Budgets(max_rows=3)))
    assert len(_ids(pages)) == 3 and pages[-1].truncated and pages[-1].next_cursor is None
    assert pages[-1].coverage[0].state is CoverageState.truncated and fake.pits == set()


def test_aggregate_composite_pages_with_explicit_zero_buckets(tmp_path):
    docs = [_doc(0), _doc(1, minute=5), _doc(2, minute=60 * 24), _doc(3, subj="subj-b"), _doc(4, subj="subj-c")]
    fake = FakeCluster(docs)
    a = _adapter(tmp_path, fake)
    req = AggregateRequest(**_req(subject_refs=("subj-a", "subj-b", "subj-d")).model_dump())
    res = asyncio.run(a.aggregate(req))
    got = {(dict(b.key)["subject_ref"], b.interval.start.day): b.count for b in res.buckets}
    assert got == {("subj-a", 1): 2, ("subj-a", 2): 1, ("subj-b", 1): 1, ("subj-b", 2): 0,
                   ("subj-d", 1): 0, ("subj-d", 2): 0}
    assert not res.truncated and sum(got.values()) == asyncio.run(a.estimate(req)).rows
    assert sum(1 for b in fake.searches_bodies() if "aggs" in b) == 3  # max_buckets=2: two pages, then empty
    assert {c.subject_ref: c.processed_records for c in res.coverage} == {"subj-a": 3, "subj-b": 1, "subj-d": 0}


def test_aggregate_bucket_page_limit_makes_counts_unknown(tmp_path):
    docs = [_doc(n, minute=60 * 24 * (n % 2), subj=f"subj-{n}") for n in range(6)]
    a = _adapter(tmp_path, FakeCluster(docs), max_bucket_pages=1)
    req = AggregateRequest(**_req(subject_refs=tuple(f"subj-{n}" for n in range(6))).model_dump())
    res = asyncio.run(a.aggregate(req))
    assert res.truncated and all(b.count is None for b in res.buckets)
    assert res.coverage[0].state is CoverageState.truncated


def test_evidence_lookup_is_scoped(tmp_path):
    fake = FakeCluster([_doc(0), _doc(1, subj="subj-b")])
    a = _adapter(tmp_path, fake)
    found = asyncio.run(a.evidence_lookup(EventRef(source_id="src-1", raw_locator="uam-1/id-0"), _req()))
    assert found.status is EvidenceStatus.found and found.event.resource == "res-0"
    other = asyncio.run(a.evidence_lookup(EventRef(source_id="src-1", raw_locator="uam-1/id-1"), _req()))
    assert other.status is EvidenceStatus.not_found and other.event is None


@pytest.mark.parametrize(("secret", "auth", "expected"), [
    ("es-key", "apikey", "ApiKey a2V5LWlkOmtleQ=="),
    ("es-basic", "basic", "Basic " + base64.b64encode(b"reader-1:pw-1").decode()),
])
def test_auth_header_from_secret_ref(tmp_path, secret, auth, expected):
    fake = FakeCluster([])
    asyncio.run(_adapter(tmp_path, fake, secret_name=secret, scheme=auth).health())
    assert fake.calls[0][3]["authorization"] == expected


def test_missing_secret_is_reported_without_request(tmp_path):
    fake = FakeCluster([])
    a = _adapter(tmp_path, fake, secret_name="absent-1")
    assert asyncio.run(a.health()).reason == "secret_unavailable"
    pages = _pages(a, _req())
    assert pages[0].coverage[0].reason == "secret_unavailable" and fake.calls == []


def test_egress_denied_for_off_allowlist_host(tmp_path):
    fake = FakeCluster([_doc(0)])
    a = _adapter(tmp_path, fake, allow=("other.internal",))
    h = asyncio.run(a.health())
    assert h.status is HealthStatus.unavailable and h.reason == "egress_denied"
    assert _pages(a, _req())[0].coverage[0].reason == "egress_denied"
    assert fake.calls == []


def test_errors_and_logs_carry_no_payload(tmp_path, caplog):
    fake = FakeCluster([_doc(0)])
    fake.status_override = (500, {"error": {"type": "x_exception", "reason": "PAYLOAD-subj-a-res-0"}})
    a = _adapter(tmp_path, fake)
    with caplog.at_level(logging.DEBUG):
        pages = _pages(a, _req())
        agg = asyncio.run(a.aggregate(AggregateRequest(**_req().model_dump())))
        est = asyncio.run(a.estimate(_req()))
    dumped = json.dumps([p.model_dump(mode="json") for p in pages] + [agg.model_dump(mode="json"),
                                                                       est.model_dump(mode="json")])
    assert "PAYLOAD" not in dumped and "PAYLOAD" not in caplog.text and HOST not in dumped
    assert pages[0].coverage[0].reason == "http_500"


# --- mapping validator: a renamed filter field never reads as zero (04D) ---------------------------------------


def _renamed(n, minute=0, index="uam-1"):
    d = _doc(n, minute=minute)
    d["_index"] = index
    d["_source"]["user_v2"] = d["_source"].pop("subj")
    return d


def test_renamed_subject_field_fails_stream_and_aggregate_not_zero(tmp_path):
    fake = FakeCluster([_renamed(1), _renamed(2, minute=5)])
    fake.mappings = {"uam-1": {"ts", "user_v2", "res", "act", "uid"}}
    adapter = _adapter(tmp_path, fake)
    pages = _pages(adapter, _req())
    assert [(c.state, c.reason) for c in pages[-1].coverage] == [(CoverageState.failed, "mapping_field_missing")]
    assert pages[-1].warnings[0].code == "mapping_field_missing" and "subj" in pages[-1].warnings[0].message
    assert not fake.pits  # the snapshot is released
    agg = asyncio.run(adapter.aggregate(AggregateRequest(**_req().model_dump())))
    assert [(c.state, c.reason) for c in agg.coverage] == [(CoverageState.failed, "mapping_field_missing")]
    assert agg.buckets == ()
    health = asyncio.run(adapter.health())
    assert health.status is HealthStatus.degraded and health.reason == "mapping_field_missing: subj"
    caps = [(p, b) for m, p, b, _ in fake.calls if p.endswith("/_field_caps")]
    assert caps and all(p == "/uam-1,uam-2/_field_caps" for p, _ in caps)


def test_field_renamed_in_a_newer_index_fails_only_windows_reading_it(tmp_path):
    fake = FakeCluster([_doc(1, subj="subj-b"), _renamed(2, minute=60 * 30, index="uam-2")])
    fake.mappings = {"uam-1": {"ts", "subj", "res", "act", "uid"}, "uam-2": {"ts", "user_v2", "res", "act", "uid"}}
    adapter = _adapter(tmp_path, fake)
    day1 = _pages(adapter, _req(interval=Interval(start=T0, end=T0 + timedelta(days=1))))
    assert day1[-1].coverage[0].state is CoverageState.examined  # uam-1 holds the field: a true zero for subj-a
    day2 = _pages(adapter, _req(interval=Interval(start=T0 + timedelta(days=1), end=T0 + timedelta(days=2))))
    assert [(c.state, c.reason) for c in day2[-1].coverage] == [(CoverageState.failed, "mapping_field_missing")]


def test_empty_interval_with_mapped_fields_is_an_examined_zero(tmp_path):
    fake = FakeCluster([_doc(1, subj="subj-b")])
    adapter = _adapter(tmp_path, fake)
    pages = _pages(adapter, _req())
    assert pages[-1].coverage[0].state is CoverageState.examined and pages[-1].coverage[0].processed_records == 0
    assert asyncio.run(adapter.health()).status is HealthStatus.ok


def test_field_caps_failure_is_failed_not_zero(tmp_path):
    fake = FakeCluster([])
    real = fake.handle

    def deny_caps(request):
        if request.url.path.endswith("/_field_caps"):
            return httpx.Response(403, json={})
        return real(request)

    fake.handle = deny_caps
    adapter = _adapter(tmp_path, fake)
    pages = _pages(adapter, _req())
    assert pages[-1].coverage[0].state is CoverageState.unauthorized
