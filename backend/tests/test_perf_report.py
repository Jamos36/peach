"""19A run report: a real tiny run through the worker produces stage metrics; limits are labeled set or unset and
actuals measured or not; a stopped run reports its checkpoint and remaining scope; case scope applies; nothing
from records reaches the stored metrics. Structural fixtures only: the 05A file export environment and the 04B
planner fake source (opaque tokens, a few inline rows)."""

from datetime import timedelta

import test_pipeline_planner as planner
import test_runs_single_source as single
from _worker_support import T0, job
from test_runs_single_source import API, launch

from argus.perf.report import build_report, cgroup_memory_limit

env = single.env


def _perf(e, job_id, user="user-a"):
    return e.c.get(f"{API}/investigations/{job_id}/performance", headers=e.h[user])


def _metric(report, name, scope="job"):
    return next(m for m in report["metrics"] if m["name"] == name and m["scope"] == scope)


def _stage(report, stage):
    return next(s for s in report["stages"] if s["stage"] == stage)


def test_real_tiny_run_reports_stage_metrics_limits_and_peaks(env):
    e = env
    job_id = launch(e).json()["job_id"]
    before = _perf(e, job_id).json()
    assert before["measured"] is False and before["stages"] == [] and before["attempts"] == []
    assert _metric(before, "elapsed_seconds")["actual_state"] == "not_measured"

    assert single.worker(e).run_once() == job_id
    r = _perf(e, job_id).json()
    assert r["measured"] is True and r["kind"] == "investigation.single_source" and r["interval_days"] == 3
    assert [a["attempt"] for a in r["attempts"]] == [1] and r["attempts"][0]["ended_at"] is not None

    window = _stage(r, "window.detailed")
    assert (window["source_id"], window["count"], window["rows"], window["sampling"]) == ("src-1", 3, 4, "exact")
    assert window["p50_ms"] is not None and window["p95_ms"] >= window["p50_ms"] and window["per_hour"] > 0
    page = _stage(r, "retrieval.page")
    assert page["count"] >= 3 and page["rows"] is None  # pages are timed; rows are counted at normalize
    normalize = _stage(r, "normalize")
    assert normalize["rows"] == 4 and normalize["rows_per_second"] > 0
    assert r["throughput"]["windows_measured"] == 3 and r["throughput"]["rows_retrieved"] == 4

    rows = _metric(r, "rows")
    assert (rows["limit_state"], rows["limit"], rows["actual"], rows["actual_state"], rows["within_limit"]) == (
        "unset", None, 4, "measured", None)  # budgets {}: no implied limit
    scratch = _metric(r, "scratch_bytes")
    assert (scratch["limit"], scratch["limit_source"], scratch["actual_kind"]) == (1_000_000, "settings", "peak")
    assert scratch["actual"] > 0 and scratch["within_limit"] is True  # the staged export, measured at quota checks
    buf = _metric(r, "frame_buffer_bytes")
    assert buf["limit"] == 50_000_000 and buf["actual"] > 0 and buf["within_limit"] is True
    tokens = _metric(r, "tokens")
    assert (tokens["limit_state"], tokens["actual"], tokens["actual_state"]) == ("unset", 0, "measured")
    queries = _metric(r, "queries", "source:src-1")
    # one query per page fetch that contacts the source, as in planned runs (browser e2e finding)
    assert queries["actual_state"] == "measured" and queries["actual"] >= 3
    assert _metric(r, "spill_bytes")["actual"] == 0  # nothing spilled: measured zero
    rss = _metric(r, "rss_bytes", "process")
    assert rss["actual_kind"] == "peak" and "in-process" in rss["note"]
    if rss["actual"] is not None:  # /proc readable here
        assert rss["actual"] > 0
    assert _metric(r, "maxrss_bytes", "process")["note"].startswith("getrusage ru_maxrss: peak of the whole process")

    cp = r["checkpoint"]
    assert (cp["state"], cp["stopped"], cp["windows_committed"], cp["windows_total"], cp["windows_remaining"],
            cp["remaining"]) == ("complete", False, 3, 3, 0, [])


def test_report_and_comparison_are_case_scoped(env):
    e = env
    job_id = launch(e).json()["job_id"]
    assert _perf(e, job_id, "user-b").status_code == 404
    assert _perf(e, "job-missing").status_code == 404
    r = e.c.get(f"{API}/performance/compare", params={"a": job_id, "b": job_id}, headers=e.h["user-b"])
    assert r.status_code == 404


def test_comparison_needs_measured_runs_and_reports_deltas(env):
    e = env
    short = launch(e, key="key-short", interval=single.iv(0, 1)).json()["job_id"]
    long = launch(e, key="key-long").json()["job_id"]
    r = e.c.get(f"{API}/performance/compare", params={"a": short, "b": long}, headers=e.h["user-a"])
    assert r.status_code == 409 and r.json()["code"] == "not_measured"
    w = single.worker(e)
    assert {w.run_once(), w.run_once()} == {short, long}
    c = e.c.get(f"{API}/performance/compare", params={"a": short, "b": long}, headers=e.h["user-a"]).json()
    assert c["comparability"] == {"same_budgets": True, "same_sources": True, "same_analysis_mode": True,
                                  "interval_days_a": 1, "interval_days_b": 3}
    rows = next(m for m in c["metrics"] if m["name"] == "rows")
    assert (rows["a"], rows["b"], rows["delta"]) == (1, 4, 3)
    tokens = next(m for m in c["metrics"] if m["name"] == "tokens")
    assert (tokens["delta"], tokens["ratio"]) == (0, None)  # ratio undefined when a is zero
    window = next(s for s in c["stages"] if s["stage"] == "window.detailed")
    assert (window["a_count"], window["b_count"]) == (1, 3)


def test_stopped_run_reports_checkpoint_and_remaining_scope(tmp_path):
    # 04B budget exhaustion: 5 x (snapshot + aggregate) spend 10 queries; day 1 and day 4 cannot be scanned
    s, db, job_id, w = planner._setup(tmp_path, planner._plan("deep", max_queries_per_source=10))
    planner._go(s, db, w, planner.FakeSource([planner.ev(0), planner.ev(3)]))
    with db.transaction() as conn:
        r = build_report(conn, job(db, job_id), s)
    cp = r.checkpoint
    assert (cp.state, cp.stopped, cp.windows_committed, cp.windows_total, cp.windows_remaining) == (
        "partial", True, 3, 5, 2)
    assert [(x.source_id, x.start, x.end) for x in cp.remaining] == [
        ("src-1", T0, T0 + timedelta(days=1)), ("src-1", T0 + timedelta(days=3), T0 + timedelta(days=4))]
    assert cp.remaining_ranges_total == 2 and "budget exhausted for src-1 (queries)" in cp.reason
    queries = next(m for m in r.metrics if m.name == "queries" and m.scope == "source:src-1")
    assert (queries.limit, queries.actual, queries.within_limit) == (10, 10, True)  # stopped at the limit
    stages = {x.stage: x for x in r.stages}
    assert stages["retrieval.snapshot"].count == 5 and stages["retrieval.aggregate"].count == 5
    assert stages["window.aggregate"].count == 3
    refused = stages["window.detailed"]  # the day-1 window was refused by the budget check: an error, not a window
    assert (refused.count, refused.errors) == (1, 1) and r.throughput.windows_measured == 3


def test_no_record_content_in_stored_metrics(env):
    e = env
    job_id = launch(e).json()["job_id"]
    single.worker(e).run_once()
    with e.app.state.db.transaction() as conn:
        cells = [str(v) for t in ("job_perf_attempts", "job_perf_peaks", "job_perf_stages")
                 for row in conn.execute(f"SELECT * FROM {t} WHERE job_id = ?", (job_id,)) for v in tuple(row)]
    assert cells
    for needle in ("subj-", "res-", "act-", "ev-", "row:", "viewer.internal", "export.csv"):
        assert not any(needle in c for c in cells), needle


def test_cgroup_limit_reads_v2_and_v1_and_treats_no_limit_as_unset(tmp_path):
    v2, v1 = tmp_path / "memory.max", tmp_path / "limit_in_bytes"
    assert cgroup_memory_limit((v2, v1)) is None  # unreadable: unset
    v2.write_text("max\n")
    assert cgroup_memory_limit((v2, v1)) is None
    v2.write_text("1073741824\n")
    assert cgroup_memory_limit((v2, v1)) == 1073741824
    v1.write_text(str(9223372036854771712))
    assert cgroup_memory_limit((v1,)) is None
