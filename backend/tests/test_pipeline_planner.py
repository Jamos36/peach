"""04B planned runner: aggregate-first planning, dense-day splits, detailed fallback, per-source budgets, throttle,
interrupted-window replay and source snapshot labeling. Structural fixtures only (opaque tokens, inline rows)."""

import hashlib
import json
from datetime import UTC, datetime, timedelta

import polars as pl
import pytest
from _worker_support import T0, Clock, job, make_db, requeue, settings

from argus.auth import create_user
from argus.cases import create_case
from argus.contracts import (
    AggregateBucket,
    AggregateResult,
    CoverageRecord,
    CoverageState,
    Interval,
    JobState,
    NormalizedEvent,
    Page,
    PageCounts,
    RunPlan,
    SourceCapabilities,
)
from argus.jobs import create_job, set_state
from argus.pipeline import SourceBinding, Throttle, ThrottlePolicy, read_features
from argus.pipeline.planner import KIND, run, uncovered
from argus.worker import Outcome, Runner, Window, Worker

SUBJECTS = ("subj-a", "subj-b")
FIELDS = ("resource", "action")
PROV = {"adapter": "fake", "adapter_version": "0", "retrieved_at": T0.isoformat()}


def ev(day: int, hour: int = 10, subj: str = "subj-a", res: str = "res-1") -> NormalizedEvent:
    at = (T0 + timedelta(days=day, hours=hour)).isoformat()
    return NormalizedEvent.model_validate({
        "source_id": "src-1", "timestamp": at, "timestamp_precision": "microsecond", "subject_ref": subj,
        "resource": res, "action": "act-1", "mapping_version": "map-1:1", "provenance": PROV})


class HttpError(Exception):
    def __init__(self, status: int):
        super().__init__("http")
        self.status = status


class FakeSource:
    """In-scope rows per request; native-style aggregate and snapshot; cursor pages; scripted failures."""

    def __init__(self, events, *, aggregate="ok", page_size=2, clock=None):
        self.events, self.aggregate_mode, self.page_size, self.clock = list(events), aggregate, page_size, clock
        self.calls: list[tuple[str, datetime, datetime]] = []
        self.times: list[float] = []
        self.fail_after: dict[datetime, int] = {}  # window start -> raise after this many pages (once)
        self.throttle_signals = 0  # next aggregate calls answer HTTP 429

    def _log(self, kind, iv):
        self.calls.append((kind, iv.start, iv.end))
        if self.clock is not None:
            self.times.append(self.clock())

    def _rows(self, request):
        return [e for e in self.events if request.interval.contains(e.timestamp) and e.subject_ref in
                request.subject_refs]

    def capabilities(self):
        return SourceCapabilities(source_id="src-1", adapter="fake", contract_version=1,
                                  aggregate=self.aggregate_mode != "unsupported", stream=True,
                                  evidence_lookup=False, cancel=True)

    async def aggregate(self, request):
        self._log("aggregate", request.interval)
        if self.throttle_signals:
            self.throttle_signals -= 1
            raise HttpError(429)
        if self.aggregate_mode == "fail":
            raise ConnectionError("unreachable")
        rows = self._rows(request)
        unknown = self.aggregate_mode == "unknown"
        buckets = tuple(AggregateBucket(key=(("subject_ref", s),), interval=request.interval,
                                        count=None if unknown else sum(e.subject_ref == s for e in rows))
                        for s in request.subject_refs)
        state = CoverageState.truncated if unknown else CoverageState.examined
        return AggregateResult(buckets=buckets, truncated=False, coverage=tuple(
            CoverageRecord(source_id="src-1", subject_ref=s, interval=request.interval, stage="retrieval",
                           state=state) for s in request.subject_refs))

    async def snapshot(self, request):
        self._log("snapshot", request.interval)
        rows = sorted((e.timestamp.isoformat(), e.subject_ref, e.resource) for e in self._rows(request))
        return f"n{len(rows)}:" + hashlib.sha256(repr(rows).encode()).hexdigest()[:16]

    async def stream_pages(self, request):
        rows = self._rows(request)
        chunks = [rows[i:i + self.page_size] for i in range(0, len(rows), self.page_size)] or [[]]
        for n, chunk in enumerate(chunks):
            self._log("page", request.interval)
            fail = self.fail_after.get(request.interval.start)
            if fail is not None and n == fail:
                del self.fail_after[request.interval.start]
                raise ConnectionError("dropped")
            last = n == len(chunks) - 1
            yield Page(events=tuple(chunk), counts=PageCounts(returned=len(chunk), rejected=0),
                       coverage=tuple(CoverageRecord(source_id="src-1", subject_ref=s, interval=request.interval,
                                                     stage="retrieval", state=CoverageState.examined)
                                      for s in request.subject_refs) if last else (),
                       truncated=False, resumable=True, next_cursor=None if last else str(n + 1))

    async def cancel(self, run_id):
        pass

    def kinds(self, kind):
        return [(s.date().isoformat(), s.hour) for k, s, _ in self.calls if k == kind]


class NoSnapshot(FakeSource):
    snapshot = None  # adapter without the optional method


def _plan(mode="deep", days=5, **budgets) -> RunPlan:
    return RunPlan.model_validate({
        "run_id": "run-1", "purpose": "purpose-a", "actor": "user-a", "scope_ref": "scope-1",
        "interval": {"start": T0.isoformat(), "end": (T0 + timedelta(days=days)).isoformat()},
        "source_ids": ["src-1"], "modules": ["core"], "analysis_mode": mode, "budgets": budgets, "test": True})


def _setup(tmp_path, plan: RunPlan):
    s = settings(tmp_path, scratch_quota_bytes=10_000_000, scratch_total_bytes=20_000_000,
                 pipeline_memory_bytes=50_000_000, pipeline_batch_rows=2)
    db = make_db(s)
    with db.transaction() as conn:
        user = create_user(conn, "user-a", "testpass0001", {"analyst"})
        case = create_case(conn, "case-1", owner_id=user)
        row, _ = create_job(conn, case, plan, user, "key-1", kind=KIND)
        for target in (JobState.estimated, JobState.queued):
            set_state(conn, row["id"], target)
    w = Worker(s, db, runners={}, clock=Clock())
    assert w.startup()
    return s, db, row["id"], w


def _go(s, db, w, adapter, out=None, **binding):
    def go(ctx):
        outcome = run(ctx, s, lambda c, src: SourceBinding(adapter, SUBJECTS, FIELDS, **binding),
                      clock=adapter.clock or (lambda: 0.0), sleep=lambda sec: None)
        if out is not None:
            out.append(read_features(ctx))
        return outcome

    w.runners = {KIND: Runner(run=go)}
    w.run_once()


def _checkpoints(db, job_id):
    with db.transaction() as conn:
        rows = conn.execute("SELECT window_start, window_end, cursor, meta_json FROM checkpoints WHERE job_id = ? "
                            "ORDER BY window_start", (job_id,)).fetchall()
    return {r[0][:13]: (r[1][:13], r[2], json.loads(r[3])) for r in rows}


def _events(db, job_id):
    return {k: m["events"] for k, (_, _, m) in _checkpoints(db, job_id).items()}


def _day(f, day: int, subj="subj-a"):
    return f.subject_days.filter((pl.col("window_start") == T0 + timedelta(days=day))
                                 & (pl.col("subject_ref") == subj)).to_dicts()[0]


def _usage(db, job_id):
    with db.transaction() as conn:
        return dict(conn.execute("SELECT name, amount FROM job_usage WHERE job_id = ?", (job_id,)).fetchall())


# --- aggregate-first planning --------------------------------------------------------------------------------

def test_deep_mode_skips_empty_days_as_examined_by_aggregate(tmp_path):
    s, db, job_id, w = _setup(tmp_path, _plan("deep"))
    src = FakeSource([ev(0), ev(0, subj="subj-b"), ev(2)])
    out = []
    _go(s, db, w, src, out)
    row = job(db, job_id)
    assert (row["state"], row["windows_committed"], row["windows_total"]) == ("complete", 5, 5)
    assert sorted({d for d, _ in src.kinds("page")}) == ["2026-01-01", "2026-01-03"]  # only nonzero days scanned
    # every source call is one query: 5 snapshots + 5 aggregates + one page per scanned day
    assert _usage(db, job_id)["source0_queries"] == len(src.calls) == 12
    cps = _checkpoints(db, job_id)
    assert {k[:10]: m["examined_by_aggregate"] for k, (_, _, m) in cps.items()} == {
        "2026-01-01": False, "2026-01-02": True, "2026-01-03": False, "2026-01-04": True, "2026-01-05": True}
    assert _events(db, job_id) == {"2026-01-01T00": 2, "2026-01-02T00": 0, "2026-01-03T00": 1,
                                   "2026-01-04T00": 0, "2026-01-05T00": 0}
    f = out[0]
    empty = _day(f, 1)
    assert (empty["coverage_state"], empty["examined_by"], empty["plan_reason"], empty["events"],
            empty["events_observed"]) == ("examined", "aggregate", "aggregate_zero", 0, None)
    assert (_day(f, 0)["examined_by"], _day(f, 0)["plan_reason"], _day(f, 0)["events"]) == (
        "detailed", "nonzero_count", 1)
    reasons = {(c.interval.start.day, c.subject_ref): c.reason for c in f.coverage()}
    assert reasons[(2, "subj-a")] == "examined_by_aggregate" and reasons[(1, "subj-a")] is None
    assert "3 windows examined by aggregate counts, 2 by detailed scan" in row["reason"]


def test_survey_mode_produces_day_counts_without_detailed_scans(tmp_path):
    s, db, job_id, w = _setup(tmp_path, _plan("survey"))
    src = FakeSource([ev(0), ev(0, 12), ev(3, subj="subj-b")])
    out = []
    _go(s, db, w, src, out)
    assert job(db, job_id)["state"] == "complete"
    assert src.kinds("page") == [] and len(src.kinds("aggregate")) == 5
    f = out[0]
    assert (_day(f, 0)["events"], _day(f, 3, "subj-b")["events"], _day(f, 3)["events"]) == (2, 1, 0)
    assert set(f.subject_days["examined_by"]) == {"aggregate"}
    assert f.subject_days["unique_resources"].null_count() == f.subject_days.height  # not measured by counts


def test_exhaustive_mode_scans_empty_days_too(tmp_path):
    s, db, job_id, w = _setup(tmp_path, _plan("exhaustive", days=3))
    src = FakeSource([ev(0)])
    _go(s, db, w, src)
    assert sorted({d for d, _ in src.kinds("page")}) == ["2026-01-01", "2026-01-02", "2026-01-03"]
    assert not any(m["examined_by_aggregate"] for _, _, m in _checkpoints(db, job_id).values())


def test_dense_day_is_split_into_equal_sub_windows(tmp_path):
    s, db, job_id, w = _setup(tmp_path, _plan("deep", days=2))
    src = FakeSource([ev(0, h) for h in (1, 5, 9, 13, 20)])
    out = []
    _go(s, db, w, src, out, max_window_rows=2)
    row = job(db, job_id)
    assert (row["state"], row["windows_committed"], row["windows_total"]) == ("complete", 4, 4)
    cps = _checkpoints(db, job_id)
    assert {k: v[0] for k, v in cps.items()} == {"2026-01-01T00": "2026-01-01T08", "2026-01-01T08": "2026-01-01T16",
                                                 "2026-01-01T16": "2026-01-02T00", "2026-01-02T00": "2026-01-03T00"}
    assert _events(db, job_id) == {"2026-01-01T00": 2, "2026-01-01T08": 2, "2026-01-01T16": 1, "2026-01-02T00": 0}
    assert {m["split_parts"] for k, (_, _, m) in cps.items() if k.startswith("2026-01-01")} == {3}
    assert set(out[0].subject_days.filter(pl.col("window_start") < T0 + timedelta(days=1))["plan_reason"]) == {
        "nonzero_count_split"}


@pytest.mark.parametrize(("mode", "reason"), [("unsupported", "aggregate_unsupported"),
                                               ("fail", "aggregate_failed"), ("unknown", "aggregate_incomplete")])
def test_unusable_aggregate_falls_back_to_detailed_scan_with_reason(tmp_path, mode, reason):
    s, db, job_id, w = _setup(tmp_path, _plan("survey", days=3))
    src = FakeSource([ev(0), ev(2)], aggregate=mode)
    out = []
    _go(s, db, w, src, out)
    row = job(db, job_id)
    assert row["state"] == "complete" and "3 by detailed scan (3 without usable aggregate counts" in row["reason"]
    assert sorted({d for d, _ in src.kinds("page")}) == ["2026-01-01", "2026-01-02", "2026-01-03"]
    assert all(m["detailed_fallback"] and m["aggregate_rows"] is None
               for _, _, m in _checkpoints(db, job_id).values())
    f = out[0]
    assert set(f.subject_days["plan_reason"]) == {reason}
    assert (_day(f, 1)["events"], _day(f, 1)["examined_by"]) == (0, "detailed")  # zero measured by a scan


# --- budgets -----------------------------------------------------------------------------------------------

def test_query_budget_exhaustion_is_partial_and_lists_remaining_windows(tmp_path):
    # plan: 5 x (snapshot + aggregate) = 10 queries; day 1 then needs 1 page; days 2-5 are aggregate zero
    s, db, job_id, w = _setup(tmp_path, _plan("deep", max_queries_per_source=10))
    src = FakeSource([ev(0), ev(3)])
    _go(s, db, w, src)
    row = job(db, job_id)
    assert row["state"] == "partial"
    assert _usage(db, job_id)["source0_queries"] == 10
    assert row["windows_committed"] == 3  # the aggregate-zero days need no further queries
    assert "budget exhausted for src-1 (queries); 2 windows or periods remain: " in row["reason"]
    assert "2026-01-01T00:00:00+00:00/2026-01-02T00:00:00+00:00" in row["reason"]
    assert "2026-01-04T00:00:00+00:00/2026-01-05T00:00:00+00:00" in row["reason"]
    assert src.kinds("page") == []  # a window the budget cannot finish is not started


def test_budget_exhausted_while_planning_lists_unplanned_periods(tmp_path):
    s, db, job_id, w = _setup(tmp_path, _plan("deep", max_queries_per_source=3))
    src = FakeSource([ev(0)])
    _go(s, db, w, src)
    row = job(db, job_id)
    assert (row["state"], row["windows_committed"], row["windows_total"]) == ("paused", 0, None)  # nothing kept
    assert "budget exhausted for src-1 (queries); 5 windows or periods remain" in row["reason"]
    assert len(src.calls) == 3


def test_query_budget_stops_a_window_of_unknown_size_mid_scan(tmp_path):
    s, db, job_id, w = _setup(tmp_path, _plan("deep", days=2, max_queries_per_source=3))
    src = FakeSource([ev(0, h) for h in range(1, 6)], aggregate="unsupported")  # 3 pages, size unknown
    _go(s, db, w, src)
    row = job(db, job_id)
    assert (row["state"], row["windows_committed"]) == ("paused", 0)  # nothing complete to keep
    assert "budget exhausted for src-1 (queries); 2 windows or periods remain: 2026-01-01T00" in row["reason"]
    assert [k for k, _, _ in src.calls] == ["snapshot", "page", "page"]  # third page refused; day 2 not started
    assert _usage(db, job_id)["source0_queries"] == 3


def test_transfer_byte_budget_refuses_further_calls(tmp_path):
    s, db, job_id, w = _setup(tmp_path, _plan("exhaustive", days=1, max_transfer_bytes_per_source=1))
    src = FakeSource([ev(0, h) for h in range(1, 6)])
    _go(s, db, w, src)
    row = job(db, job_id)
    # the snapshot result already spends the byte budget: the aggregate call is refused
    assert row["state"] == "paused" and "budget exhausted for src-1 (transfer_bytes)" in row["reason"]
    assert src.kinds("aggregate") == []


# --- throttle ----------------------------------------------------------------------------------------------

def test_throttle_spaces_calls_by_min_interval_on_a_fake_clock():
    clock = Clock()
    now = lambda: (clock.at - T0).total_seconds()
    t = Throttle(ThrottlePolicy(min_interval_seconds=2.0, backoff_initial_seconds=5.0, backoff_max_seconds=8.0,
                                max_retries=1), now, clock.advance)
    stamps = []
    for _ in range(3):
        t.wait()
        stamps.append(now())
    assert stamps == [0.0, 2.0, 4.0]
    clock.advance(10)
    t.wait()
    assert now() == 14.0  # idle time counts toward the interval
    assert t.signal()  # next call waits the initial backoff after the signal
    t.wait()
    assert now() == 19.0
    t.signal(), t.signal()  # 10, then 20 capped to 8
    assert t._backoff == 8.0
    t.succeeded()
    assert t._backoff == 0.0
    assert Throttle(None).signal() is False


def test_runner_throttles_source_calls_and_retries_after_backoff_signal(tmp_path):
    s, db, job_id, w = _setup(tmp_path, _plan("deep", days=2))
    clock = Clock()
    now = lambda: (clock.at - T0).total_seconds()
    src = FakeSource([ev(0), ev(0, 11), ev(0, 12)], clock=now)
    src.throttle_signals = 1
    policy = ThrottlePolicy(min_interval_seconds=3.0, backoff_initial_seconds=10.0, backoff_max_seconds=60.0,
                            max_retries=1)

    def go(ctx):
        return run(ctx, s, lambda c, x: SourceBinding(src, SUBJECTS, FIELDS, throttle=policy), clock=now,
                   sleep=clock.advance)

    w.runners = {KIND: Runner(run=go)}
    w.run_once()
    assert job(db, job_id)["state"] == "complete"
    gaps = [b - a for a, b in zip(src.times, src.times[1:], strict=False)]
    assert min(gaps) >= 3.0
    assert gaps[1] >= 10.0  # snapshot, aggregate (429), retried aggregate after backoff
    assert [k for k, _, _ in src.calls][:3] == ["snapshot", "aggregate", "aggregate"]


# --- resume, replay and snapshots ---------------------------------------------------------------------------

DENSE = [ev(0, 3), ev(0, 9, "subj-b"), ev(1, 1), ev(1, 2), ev(1, 3, "subj-b"), ev(1, 4), ev(1, 5, "subj-b"),
         ev(3, 23)]


def test_replaying_an_interrupted_window_yields_equivalent_counts(tmp_path):
    s, db, ref_id, w = _setup(tmp_path / "ref", _plan("deep"))
    _go(s, db, w, FakeSource(DENSE))
    assert job(db, ref_id)["state"] == "complete"
    reference = _events(db, ref_id)

    s, db, job_id, w = _setup(tmp_path / "cut", _plan("deep"))
    src = FakeSource(DENSE)
    src.fail_after[T0 + timedelta(days=1)] = 2  # day 2 drops after two of its three pages
    _go(s, db, w, src)
    row = job(db, job_id)
    assert row["state"] == "partial" and row["reason"].startswith("1 windows failed and not committed")
    assert "2026-01-02T00" not in _events(db, job_id)

    src.calls.clear()
    requeue(db, job_id)
    out = []
    _go(s, db, w, src, out)
    assert job(db, job_id)["state"] == "complete"
    assert _events(db, job_id) == reference
    assert {d for d, _ in src.kinds("page")} == {"2026-01-02"}  # only the interrupted window is replayed
    assert len(src.kinds("snapshot")) == 4 + 1  # committed windows verified, the replayed one recorded
    assert (_day(out[0], 1)["events"], _day(out[0], 1, "subj-b")["events"]) == (3, 2)


def _interrupted(tmp_path, adapter_cls=FakeSource):
    s, db, job_id, w = _setup(tmp_path, _plan("deep"))
    src = adapter_cls(DENSE)
    src.fail_after[T0 + timedelta(days=3)] = 0
    _go(s, db, w, src)
    assert job(db, job_id)["state"] == "partial"
    src.calls.clear()
    requeue(db, job_id)
    return s, db, job_id, w, src


def test_changed_snapshot_is_labeled_and_affected_windows_recomputed(tmp_path):
    s, db, job_id, w, src = _interrupted(tmp_path)
    src.events.append(ev(0, 15))  # committed day 1 changes
    src.events.append(ev(2, 15))  # committed aggregate-zero day 3 gains a row
    out = []
    _go(s, db, w, src, out)
    row = job(db, job_id)
    assert (row["state"], row["windows_committed"]) == ("complete", 5)
    assert "source changed for src-1: 2 committed windows recomputed: 2026-01-01T00:00:00+00:00/" in row["reason"]
    assert {d for d, _ in src.kinds("page")} == {"2026-01-01", "2026-01-03", "2026-01-04"}
    ev_counts = _events(db, job_id)
    assert (ev_counts["2026-01-01T00"], ev_counts["2026-01-03T00"]) == (3, 1)
    cps = _checkpoints(db, job_id)
    assert [k[:10] for k, (_, _, m) in cps.items() if m["recomputed_after_change"]] == ["2026-01-01", "2026-01-03"]
    f = out[0]
    assert (_day(f, 0)["snapshot"], _day(f, 2)["snapshot"], _day(f, 3)["snapshot"]) == (
        "changed", "changed", "recorded")
    reasons = {c.interval.start.day: c.reason for c in f.coverage() if c.subject_ref == "subj-a"}
    assert reasons[1] == reasons[3] == "source_changed_recomputed" and reasons[4] is None


def test_unchanged_snapshot_is_not_recomputed(tmp_path):
    s, db, job_id, w, src = _interrupted(tmp_path)
    before = _checkpoints(db, job_id)
    out = []
    _go(s, db, w, src, out)
    row = job(db, job_id)
    assert row["state"] == "complete" and "source changed" not in (row["reason"] or "")
    assert {d for d, _ in src.kinds("page")} == {"2026-01-04"}
    after = _checkpoints(db, job_id)
    assert {k: before[k] for k in before} == {k: after[k] for k in before}  # untouched checkpoints
    assert all(v[1].startswith("snapshot:") for v in after.values())


def test_unknown_snapshot_is_labeled_unknown_and_kept(tmp_path):
    s, db, job_id, w, src = _interrupted(tmp_path, NoSnapshot)
    src.events.append(ev(0, 15))  # cannot be detected without a snapshot marker
    out = []
    _go(s, db, w, src, out)
    row = job(db, job_id)
    assert row["state"] == "complete"
    assert "src-1: snapshot unknown for 5 windows" in row["reason"]  # 4 kept + 1 recomputed now
    assert {d for d, _ in src.kinds("page")} == {"2026-01-04"}
    assert all(cursor is None and not m["snapshot_known"] for _, cursor, m in _checkpoints(db, job_id).values())
    f = out[0]
    assert _day(f, 3)["snapshot"] == "unknown"
    assert {c.reason for c in f.coverage() if c.interval.start.day == 4} == {"snapshot_unknown"}


def test_uncommit_window_is_fenced_and_reverses_progress(tmp_path):
    _s, db, job_id, w = _setup(tmp_path, _plan("deep", days=1))
    seen = {}

    def go(ctx):
        win = Window("src-1", T0, T0 + timedelta(days=1))
        ctx.commit_window(win, {"events": 1}, "snapshot:x")
        seen["cp"] = ctx.checkpoints("src-1")
        seen["undo"] = (ctx.uncommit_window(win), ctx.uncommit_window(win))
        return Outcome.complete()

    w.runners = {KIND: Runner(run=go)}
    w.run_once()
    cp = seen["cp"][0]
    assert (cp.window.start, cp.cursor, cp.meta) == (T0, "snapshot:x", {"events": 1})
    assert seen["undo"] == (True, False)
    assert job(db, job_id)["windows_committed"] == 0
    assert cp.window.start == datetime(2026, 1, 1, tzinfo=UTC)


def test_plan_interval_is_cut_at_day_boundaries_around_committed_windows():
    iv = Interval(start=T0 + timedelta(hours=12), end=T0 + timedelta(days=2))
    done = [Window("src-1", T0 + timedelta(hours=16), T0 + timedelta(hours=20))]
    assert [(g.start.hour, g.end - g.start) for g in uncovered(iv, done)] == [
        (12, timedelta(hours=4)), (20, timedelta(hours=4)), (0, timedelta(days=1))]
