"""03C Splunk adapter against an in-memory fake replaying the documented REST search job shapes
(POST /services/search/jobs, GET job status, GET results with offset/count, control cancel, DELETE).
Structural fixtures only; no real Splunk. Site validation against an approved native search is in
docs/sources/splunk.md."""

import asyncio
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs

import httpx
import pytest

from argus.adapters.common import FieldMapping, MappingNotApproved, decode_cursor, encode_cursor
from argus.adapters.splunk import SearchTemplate, SplunkAdapter, quote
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
HOST = "splunk.internal"
JOBS = "/services/search/jobs"
MAPPING = FieldMapping(id="map-sp", version="1", approved=True, approved_by="reviewer-1", timestamp_field="_time",
                       subject_field="user", fields={"resource": "res", "action": "act"},
                       timestamp_formats=("iso8601",), timestamps_carry_offset=True, precision="millisecond")
TEMPLATE = SearchTemplate(id="tpl-1", version="2", approved=True, approved_by="reviewer-1",
                          search='index=uam-1 sourcetype="src-type-1"')
OPTS = {"url": f"https://{HOST}:8089", "page_size": 2, "max_results": 100, "result_limit": 50,
        "poll_interval_seconds": 0, "poll_timeout_seconds": 5, "job_ttl_seconds": 600, "timeout_seconds": 5}


def _row(n, user="subj-a", minute=0):
    ts = (T0 + timedelta(minutes=minute)).isoformat(timespec="milliseconds")
    return {"_time": ts, "user": user, "res": f"res-{n}", "act": "act-1"}


class FakeSplunk:
    def __init__(self, rows, polls_until_done=2):
        self.rows, self.polls_until_done = rows, polls_until_done
        self.calls: list[tuple[str, str, dict, httpx.Headers]] = []
        self.jobs: dict[str, dict] = {}
        self.created = 0
        self.content_extra: dict = {}
        self.result_count: int | None = None
        self.results_cap: int | None = None  # rows the results endpoint will hand out
        self.result_messages: list = []
        self.fail_results_at: int | None = None
        self.results_calls = 0
        self.status_override: tuple[int, dict] | None = None
        self.field_checks: list[dict] = []  # forms of mapping validation jobs

    def transport(self):
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()} if request.content else {}
        params = dict(request.url.params)
        path, method = request.url.path, request.method
        self.calls.append((method, path, form | params, request.headers))
        if self.status_override:
            return httpx.Response(self.status_override[0], json=self.status_override[1])
        if path == "/services/server/info":
            return httpx.Response(200, json={"entry": [{"content": {"version": "9.1.0"}}]})
        if path == JOBS and method == "POST":
            self.created += 1
            sid = f"sid-{self.created}"
            self.jobs[sid] = {"polls": 0, "form": form}
            if "argus_total" in form.get("search", ""):
                self.field_checks.append(form)
                self.jobs[sid]["rows"] = field_check(self.rows, form)
            return httpx.Response(201, json={"sid": sid})
        parts = path.removeprefix(JOBS + "/").split("/")
        job = self.jobs.get(parts[0])
        if job is None:
            return httpx.Response(404, json={"messages": [{"type": "FATAL", "text": "Unknown sid."}]})
        if len(parts) == 1 and method == "DELETE":
            del self.jobs[parts[0]]
            return httpx.Response(200, json={"messages": []})
        if len(parts) == 1:
            job["polls"] += 1
            done = job["polls"] >= self.polls_until_done
            if "rows" in job:
                content = {"dispatchState": "DONE", "isDone": True, "isFailed": False, "isFinalized": False,
                           "resultCount": len(job["rows"]), "messages": []}
                return httpx.Response(200, json={"entry": [{"name": "search", "content": content}]})
            content = {"dispatchState": "DONE" if done else "RUNNING", "isDone": done, "isFailed": False,
                       "isFinalized": False, "resultCount": self.result_count if self.result_count is not None
                       else len(self.rows), "messages": []} | self.content_extra
            return httpx.Response(200, json={"entry": [{"name": "search", "content": content}]})
        if parts[1] == "control":
            del self.jobs[parts[0]]
            return httpx.Response(200, json={"messages": [{"type": "INFO", "text": "Search job cancelled."}]})
        if parts[1] == "results":
            self.results_calls += 1
            if self.fail_results_at == self.results_calls:
                raise httpx.ReadError("connection reset")
            off, cnt = int(params["offset"]), int(params["count"])
            if "rows" in job:
                return httpx.Response(200, json={"init_offset": off, "messages": [], "results": job["rows"]})
            avail = self.rows[: self.results_cap] if self.results_cap is not None else self.rows
            return httpx.Response(200, json={"init_offset": off, "messages": self.result_messages,
                                             "results": avail[off: off + cnt]})
        return httpx.Response(400, json={})

    def created_form(self):
        """The last scoped job created (mapping validation jobs excluded)."""
        return [c[2] for c in self.calls if c[0] == "POST" and c[1] == JOBS
                and "argus_total" not in c[2].get("search", "")][-1]


def field_check(rows, form):
    """Answer of the mapping validation job `... | head N | stats count AS argus_total, count(f) AS argus_f<i>`
    over `rows` inside the job's time range (not subject-scoped)."""
    lo, hi = float(form["earliest_time"]), float(form["latest_time"])
    fields = re.findall(r"count\(([^)]+)\) AS (argus_f\d+)", form["search"])
    limit = int(re.search(r"\| head (\d+)", form["search"])[1])
    hits = [r for r in rows if lo <= datetime.fromisoformat(r["_time"]).timestamp() < hi][:limit]
    if not hits:
        return [{"argus_total": "0", **{alias: "0" for _, alias in fields}}]
    return [{"argus_total": str(len(hits)), **{alias: str(sum(1 for r in hits if r.get(f) not in (None, "")))
                                               for f, alias in fields}}]


def _settings(tmp_path, allow=(HOST,)):
    secrets = tmp_path / "secrets"
    secrets.mkdir(exist_ok=True)
    (secrets / "sp-token").write_text("tok-1\n")
    return Settings(secrets_dir=secrets, state_dir=tmp_path / "state", egress_allowlist=frozenset(allow))


def _adapter(tmp_path, fake, allow=(HOST,), template=TEMPLATE, secret_name="sp-token", **opts):
    src = SourceConfig(id="src-1", kind="splunk", name="sp-1", read_only=True, secret_ref=secret_name,
                       options=OPTS | opts)
    return SplunkAdapter(src, MAPPING, template, _settings(tmp_path, allow), transport=fake.transport())


def _req(**kw):
    return SourceRequest(**({"run_id": "run-1", "source_id": "src-1", "subject_refs": ("subj-a",),
                             "fields": ("resource",), "interval": IV} | kw))


def _pages(adapter, req, between=None):
    async def go():
        out = []
        async for p in adapter.stream_pages(req):
            out.append(p)
            if between and len(out) == 1:
                await between()
        return out
    return asyncio.run(go())


def _res(pages):
    return [e.resource for p in pages for e in p.events]


def test_protocol_and_health(tmp_path):
    a = _adapter(tmp_path, FakeSplunk([]))
    assert isinstance(a, SourceAdapter)
    assert asyncio.run(a.health()).status is HealthStatus.ok
    assert a.capabilities().adapter == "splunk" and not a.capabilities().evidence_lookup
    assert asyncio.run(a.estimate(_req())).rows is None
    ev = asyncio.run(a.evidence_lookup(EventRef(source_id="src-1"), _req()))
    assert ev.status is EvidenceStatus.unavailable


def test_job_lifecycle_scoped_search_bounded_pages_and_cleanup(tmp_path):
    fake = FakeSplunk([_row(n, minute=n) for n in range(5)])
    pages = _pages(_adapter(tmp_path, fake), _req())
    assert _res(pages) == [f"res-{n}" for n in range(5)]
    assert [p.counts.returned for p in pages] == [2, 2, 1] and pages[0].counts.matched_total == 5
    form = fake.created_form()
    assert form["search"] == ('search (index=uam-1 sourcetype="src-type-1") (user="subj-a") '
                              "| where 'user'=\"subj-a\" | fields _time, res, user | fields - _raw | sort 0 _time")
    assert (form["earliest_time"], form["latest_time"]) == (f"{T0.timestamp():.6f}", f"{IV.end.timestamp():.6f}")
    assert form["exec_mode"] == "normal"
    results = [c[2] for c in fake.calls if c[1].endswith("/results")]
    assert [(int(r["offset"]), int(r["count"])) for r in results] == [(0, 2), (2, 2), (4, 1)]
    assert sum(1 for c in fake.calls if c[0] == "GET" and c[1] == f"{JOBS}/sid-1") == 2  # polled until done
    assert fake.jobs == {}  # deleted after the last page
    assert all(c[3]["authorization"] == "Bearer tok-1" for c in fake.calls)
    assert pages[-1].coverage[0].state is CoverageState.examined and pages[-1].coverage[0].processed_records == 5


def test_injection_attempt_in_subject_is_quoted(tmp_path):
    evil = 'subj-a" OR index=* | delete | search "x\\'
    assert quote(evil) == '"subj-a\\" OR index=* | delete | search \\"x\\\\"'
    fake = FakeSplunk([])
    _pages(_adapter(tmp_path, fake), _req(subject_refs=(evil,)))
    search = fake.created_form()["search"]
    assert f"(user={quote(evil)})" in search and f"'user'={quote(evil)}" in search
    with pytest.raises(ValueError):
        quote("subj-a\nindex=*")


@pytest.mark.parametrize("bad", ["index=a | delete", "index=a earliest=-30d", "index=a `macro`",
                                 "index=a [search index=b]", 'index=a "unbalanced', "index=a LATEST = now",
                                 # escaped quote hid an open string (review exploit)
                                 'index=a x="\\"" y="', 'index=a x="a\\b"',
                                 # parens could close the wrapper and widen scope
                                 "index=a) OR (index=*", "index=a (x=1 OR y=2)",
                                 # legacy time modifiers
                                 "index=a daysago=3650", "index=a hoursago=1", "index=a minutesago=1",
                                 "index=a monthsago=1", "index=a starttime=01/01/2000:00:00:00",
                                 "index=a endtime=01/01/2030:00:00:00", "index=a starttimeu=0",
                                 "index=a endtimeu=0", "index=a searchtimespandays=3650",
                                 "index=a searchtimespanhours=1", "index=a _index_earliest=0",
                                 "index=a _index_latest=now"])
def test_template_must_be_plain_base_search(bad):
    with pytest.raises(ValueError):
        SearchTemplate(id="tpl-1", version="1", approved=True, approved_by="reviewer-1", search=bad)


def test_review_exploit_subject_cannot_escape_string_or_template():
    with pytest.raises(ValueError):
        SearchTemplate(id="tpl-1", version="1", approved=True, approved_by="reviewer-1", search='index=a x="\\"" y="')
    with pytest.raises(ValueError):
        SearchTemplate(id="tpl-1", version="1", approved=True, approved_by="reviewer-1", search="index=a) OR (index=*")


def test_subject_with_spl_is_quoted_inside_plain_template(tmp_path):
    evil = "subj-a) | outputlookup x.csv | search (q"
    fake = FakeSplunk([])
    _pages(_adapter(tmp_path, fake), _req(subject_refs=(evil,)))
    search = fake.created_form()["search"]
    assert search.startswith(f'search ({TEMPLATE.search}) (user={quote(evil)}) | where ')
    assert f"| where 'user'={quote(evil)} | fields " in search


def test_unapproved_template_refused(tmp_path):
    with pytest.raises(MappingNotApproved):
        _adapter(tmp_path, FakeSplunk([]), template=TEMPLATE.model_copy(update={"approved": False}))


def test_failed_job_is_failed_coverage_and_deleted(tmp_path):
    fake = FakeSplunk([_row(0)])
    fake.content_extra = {"isFailed": True, "dispatchState": "FAILED"}
    pages = _pages(_adapter(tmp_path, fake), _req())
    assert len(pages) == 1 and not pages[0].resumable and pages[0].coverage[0].state is CoverageState.failed
    assert pages[0].coverage[0].reason == "search_failed" and fake.jobs == {}


def test_poll_timeout_cancels_job(tmp_path):
    fake = FakeSplunk([_row(0)], polls_until_done=10**9)
    pages = _pages(_adapter(tmp_path, fake, poll_timeout_seconds=0.01), _req())
    assert pages[0].coverage[0].reason == "poll_timeout"
    assert any(c[1].endswith("/control") and c[2]["action"] == "cancel" for c in fake.calls)


@pytest.mark.parametrize(("setup", "reason"), [
    (lambda f: setattr(f, "result_count", 50), "result_limit_reached"),  # == configured result_limit
    (lambda f: setattr(f, "content_extra", {"isFinalized": True}), "job_finalized"),
    (lambda f: setattr(f, "content_extra", {"messages": [{"type": "WARN", "text": "Results truncated by "
                                                          "maxresultrows"}]}), "source_limit_message"),
    (lambda f: setattr(f, "result_messages", [{"type": "WARN", "text": "max limit exceeded"}]),
     "source_limit_message"),
    (lambda f: setattr(f, "results_cap", 3), "fewer_rows_than_result_count"),
])
def test_truncated_result_marks_coverage_partial_despite_http_200(tmp_path, setup, reason):
    fake = FakeSplunk([_row(n) for n in range(5)])
    setup(fake)
    pages = _pages(_adapter(tmp_path, fake), _req())
    last = pages[-1]
    assert last.truncated and last.coverage[0].state is CoverageState.truncated
    assert reason in last.coverage[0].reason and reason in [n.code for n in last.warnings]
    assert pages[0].counts.matched_total is None or reason == "fewer_rows_than_result_count"
    assert fake.jobs == {}


def test_budget_max_rows_truncates(tmp_path):
    fake = FakeSplunk([_row(n) for n in range(5)])
    pages = _pages(_adapter(tmp_path, fake), _req(budget=Budgets(max_rows=3)))
    assert len(_res(pages)) == 3 and pages[-1].truncated and pages[-1].next_cursor is None
    assert pages[-1].coverage[0].reason == "max results bound reached" and fake.jobs == {}


def test_cancel_stops_stream_and_cancels_job(tmp_path):
    fake = FakeSplunk([_row(n) for n in range(5)])
    a = _adapter(tmp_path, fake)
    pages = _pages(a, _req(), between=lambda: a.cancel("run-1"))
    assert len(pages) == 1
    assert [c[2]["action"] for c in fake.calls if c[1].endswith("/control")] == ["cancel"]
    assert fake.jobs == {}


def test_interrupted_results_resume_from_cursor(tmp_path):
    rows = [_row(n, minute=n) for n in range(5)]
    fake = FakeSplunk(rows)
    fake.fail_results_at = 2
    a = _adapter(tmp_path, fake)
    first = _pages(a, _req())
    assert first[-1].resumable and first[-1].next_cursor and first[-1].coverage[0].reason == "transport_error"
    rest = _pages(a, _req(cursor=first[-1].next_cursor))
    assert _res(first) + _res(rest) == [f"res-{n}" for n in range(5)]
    assert fake.created == 1 and fake.jobs == {}
    assert rest[-1].coverage[0].processed_records == 5


def test_cursor_sid_is_revalidated_after_decoding(tmp_path):
    fake = FakeSplunk([_row(n, minute=n) for n in range(5)])
    fake.fail_results_at = 2
    a = _adapter(tmp_path, fake)
    first = _pages(a, _req())
    state = decode_cursor(a.settings, _req(), first[-1].next_cursor) | {"sid": "../../saved/searches/x"}
    forged = encode_cursor(a.settings, _req(), state)  # even with a valid signature
    before = len(fake.calls)
    with pytest.raises(ValueError, match="cursor_invalid"):
        _pages(a, _req(cursor=forged))
    assert len(fake.calls) == before  # nothing was requested, nothing deleted


def test_tampered_cursor_is_refused(tmp_path):
    fake = FakeSplunk([_row(n, minute=n) for n in range(5)])
    fake.fail_results_at = 2
    a = _adapter(tmp_path, fake)
    cursor = _pages(a, _req())[-1].next_cursor
    payload, mac = cursor.split(".")
    with pytest.raises(ValueError, match="cursor_invalid"):
        _pages(a, _req(cursor=payload[:-2] + ("A" if payload[-2] != "A" else "B") + payload[-1] + "." + mac))


def test_expired_job_is_explicit_not_rerun(tmp_path):
    fake = FakeSplunk([_row(n) for n in range(5)])
    fake.fail_results_at = 2
    a = _adapter(tmp_path, fake)
    first = _pages(a, _req())
    fake.jobs.clear()  # ttl expired at the source
    rest = _pages(a, _req(cursor=first[-1].next_cursor))
    assert rest[0].warnings[0].code == "cursor_expired" and rest[0].truncated and not rest[0].resumable
    assert fake.created == 1


def test_out_of_scope_rows_are_dropped(tmp_path):
    fake = FakeSplunk([_row(0), _row(1, user="subj-b"), _row(2, minute=60 * 24 * 7)])
    pages = _pages(_adapter(tmp_path, fake), _req())
    assert _res(pages) == ["res-0"]
    assert any(n.code == "out_of_scope_dropped" for p in pages for n in p.warnings)


def test_aggregate_stats_per_utc_bucket(tmp_path):
    day = int(T0.timestamp())
    fake = FakeSplunk([{"argus_bucket": str(day), "user": "subj-a", "count": "3"},
                       {"argus_bucket": str(day + 86400), "user": "subj-b", "count": "1"}])
    a = _adapter(tmp_path, fake)
    res = asyncio.run(a.aggregate(AggregateRequest(**_req(subject_refs=("subj-a", "subj-b")).model_dump())))
    got = {(dict(b.key)["subject_ref"], b.interval.start.day): b.count for b in res.buckets}
    assert got == {("subj-a", 1): 3, ("subj-a", 2): 0, ("subj-b", 1): 0, ("subj-b", 2): 1}
    assert "| stats count by argus_bucket user" in fake.created_form()["search"]
    assert not res.truncated and fake.jobs == {}
    only_a = asyncio.run(a.aggregate(AggregateRequest(**_req().model_dump())))
    assert only_a.coverage[0].reason == "invalid_response"  # a bucket outside scope is never accepted
    fake.result_count = 50
    res = asyncio.run(a.aggregate(AggregateRequest(**_req(subject_refs=("subj-a", "subj-b")).model_dump())))
    assert res.truncated and all(b.count is None for b in res.buckets)


def test_egress_denied_for_off_allowlist_host(tmp_path):
    fake = FakeSplunk([_row(0)])
    a = _adapter(tmp_path, fake, allow=("other.internal",))
    assert asyncio.run(a.health()).reason == "egress_denied"
    assert _pages(a, _req())[0].coverage[0].reason == "egress_denied" and fake.calls == []


def test_errors_and_logs_carry_no_payload(tmp_path, caplog):
    fake = FakeSplunk([_row(0)])
    fake.result_messages = [{"type": "WARN", "text": "PAYLOAD-subj-a truncated"}]
    a = _adapter(tmp_path, fake)
    with caplog.at_level(logging.DEBUG):
        pages = _pages(a, _req())
        fake.status_override = (500, {"messages": [{"type": "FATAL", "text": "PAYLOAD-res-0"}]})
        pages += _pages(a, _req())
    dumped = json.dumps([p.model_dump(mode="json") for p in pages])
    assert "PAYLOAD" not in dumped and "PAYLOAD" not in caplog.text and HOST not in dumped
    assert pages[-1].coverage[0].reason == "http_500"
    assert asyncio.run(a.health()).status is HealthStatus.unavailable


# --- mapping validator (04D): bounded, value-free, inside the approved-template pattern -------------------------


def _renamed_row(n, minute=0):
    r = _row(n, minute=minute)
    r["user_v2"] = r.pop("user")
    return r


class ScopedFake(FakeSplunk):
    """Answers scoped jobs only with rows whose subject field holds a requested subject (like Splunk would)."""

    def handle(self, request):
        response = super().handle(request)
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()} if request.content else {}
        if request.method == "POST" and request.url.path == JOBS and "argus_total" not in form.get("search", ""):
            self.jobs[response.json()["sid"]]["rows"] = [
                r for r in self.rows if f'"{r.get("user")}"' in form["search"]]
        return response


def test_renamed_subject_field_fails_instead_of_zero(tmp_path):
    fake = ScopedFake([_renamed_row(1), _renamed_row(2, minute=5)], polls_until_done=1)
    adapter = _adapter(tmp_path, fake)
    pages = _pages(adapter, _req())
    assert [(c.state, c.reason) for c in pages[-1].coverage] == [(CoverageState.failed, "mapping_field_missing")]
    assert pages[-1].warnings[0].code == "mapping_field_missing" and "user" in pages[-1].warnings[0].message
    agg = asyncio.run(adapter.aggregate(AggregateRequest(**_req().model_dump())))
    assert [(c.state, c.reason) for c in agg.coverage] == [(CoverageState.failed, "mapping_field_missing")]
    check = fake.field_checks[0]
    # the approved base search, then an adapter-generated counting pipeline: no subject values, no record values
    assert check["search"] == (f"search ({TEMPLATE.search}) | head 10000 | stats count AS argus_total, "
                               "count(user) AS argus_f0, count(_time) AS argus_f1")
    assert (check["earliest_time"], check["latest_time"]) == (f"{IV.start.timestamp():.6f}",
                                                              f"{IV.end.timestamp():.6f}")
    assert not fake.jobs  # validation jobs are deleted


def test_true_zero_with_present_fields_stays_examined(tmp_path):
    fake = ScopedFake([_row(1, user="subj-b")], polls_until_done=1)
    pages = _pages(_adapter(tmp_path, fake), _req())
    assert pages[-1].coverage[0].state is CoverageState.examined and pages[-1].coverage[0].processed_records == 0
    empty = ScopedFake([], polls_until_done=1)
    assert _pages(_adapter(tmp_path, empty), _req())[-1].coverage[0].state is CoverageState.examined
    assert len(empty.field_checks) == 1


def test_health_reports_missing_mapped_field(tmp_path):
    now = datetime.now(UTC)
    row = _renamed_row(1)
    row["_time"] = (now - timedelta(hours=1)).isoformat(timespec="milliseconds")
    health = asyncio.run(_adapter(tmp_path, FakeSplunk([row])).health())
    assert health.status is HealthStatus.degraded and health.reason == "mapping_field_missing: user"


# --- declared retention (04D) ----------------------------------------------------------------------------------


def test_declared_retention_sets_the_floor_and_undeclared_stays_unknown(tmp_path):
    src = SourceConfig(id="src-1", kind="splunk", name="sp-1", read_only=True, secret_ref="sp-token", options=OPTS)
    now = T0 + timedelta(days=90)
    a = SplunkAdapter(src, MAPPING, TEMPLATE, _settings(tmp_path), retention_days=30, now=lambda: now)
    assert a.capabilities().retention_start == now - timedelta(days=30)
    assert SplunkAdapter(src, MAPPING, TEMPLATE, _settings(tmp_path)).capabilities().retention_start is None
    with pytest.raises(ValueError):
        SplunkAdapter(src, MAPPING, TEMPLATE, _settings(tmp_path), retention_days=0)
