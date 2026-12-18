"""19A recorder: percentile computation on small known samples, bounded reservoir labeling, peaks, the no-op
outside a measured job and measurement never changing a job's outcome. Structural fixtures only (opaque tokens);
the durations below are inputs to the computation, not a workload."""

import json

import pytest
from _worker_support import Clock, job, make_db, queued_job, settings

from argus import perf
from argus.perf.recorder import PROCESS_MAXRSS, RSS_BASELINE, RSS_SAMPLED, Recorder, measured_job
from argus.worker import Outcome, Runner, Worker


def _rec(**kw) -> Recorder:
    return Recorder("job-1", 1, now=Clock(), rss=lambda: None, maxrss=lambda: None, **kw)


@pytest.mark.parametrize(("values", "p50", "p95"), [
    ([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 5, 10),
    ([4, 1, 3, 2], 2, 4),
    ([7], 7, 7),
    (list(range(1, 21)), 10, 19),  # nearest rank: ceil(0.95 * 20) = 19, exactly (no float rounding up)
    (list(range(1, 101)), 50, 95),
])
def test_percentile_is_nearest_rank_over_stored_values(values, p50, p95):
    assert (perf.percentile(values, 50), perf.percentile(values, 95)) == (p50, p95)


def test_percentile_of_nothing_is_unknown_and_p_is_bounded():
    assert perf.percentile([], 50) is None
    with pytest.raises(ValueError):
        perf.percentile([1], 0)


def test_stage_keeps_every_duration_up_to_the_reservoir_then_samples():
    r = _rec(reservoir=4)
    for ns in (10, 20, 30, 40):
        r.observe("retrieval.page", ns, "src-1", rows=2)
    s = r.stages[("retrieval.page", "src-1")]
    assert (s.count, s.samples, s.sampled, s.rows, s.total_ns, s.max_ns) == (4, [10, 20, 30, 40], False, 8, 100, 40)
    for ns in range(50, 1050, 10):
        r.observe("retrieval.page", ns, "src-1")
    assert s.count == 104 and len(s.samples) == 4 and s.sampled  # bounded, labeled sampled
    assert s.max_ns == 1040 and s.total_ns == sum(range(10, 1050, 10))  # count, total and max stay exact
    assert s.bytes is None  # never counted: unknown, not zero


def test_measure_records_errors_and_late_counts():
    r = _rec()
    with r.measure("spill") as m:
        m.bytes = 123
    with pytest.raises(KeyError), r.measure("spill"):
        raise KeyError("x")
    s = r.stages[("spill", "")]
    assert (s.count, s.errors, s.bytes) == (2, 1, 123)


def test_names_are_fixed_tokens():
    r = _rec()
    with pytest.raises(ValueError):
        r.observe("Not a stage", 1)
    r.observe("normalize", 1, "src 1 with spaces")
    assert ("normalize", "invalid") in r.stages  # an unexpected source value is never stored
    with pytest.raises(ValueError):
        r.peak("free_text", 1)


def test_peaks_keep_the_maximum_and_unknown_stays_absent():
    samples = iter([100, 300, 200, 150])
    r = Recorder("job-1", 1, now=Clock(), rss=lambda: next(samples), maxrss=lambda: None)
    r.sample_rss()
    r.sample_rss()
    r.peak(perf.SCRATCH_JOB, None)
    r.finish()
    assert r.peaks == {RSS_BASELINE: 100, RSS_SAMPLED: 300}  # maxrss unreadable: absent, never zero
    assert r.rss_samples == 4 and PROCESS_MAXRSS not in r.peaks


def test_module_functions_are_no_ops_outside_a_measured_job():
    assert perf.current() is None
    with perf.measure("analytics") as m:
        m.rows = 3
    perf.observe("normalize", 5)
    perf.peak(perf.SCRATCH_JOB, 10)  # nothing to record into, nothing raised


def _setup(tmp_path):
    s = settings(tmp_path)
    db = make_db(s)
    return s, db, queued_job(db)


def test_a_worker_attempt_is_measured_through_ctx_measure(tmp_path):
    s, db, job_id = _setup(tmp_path)

    def run(ctx):
        with ctx.measure("analytics"):
            pass
        (ctx.scratch_dir / "f.tmp").write_bytes(b"x" * 10)
        ctx.check_scratch()
        return Outcome.complete()

    w = Worker(s, db, runners={"test-windows": Runner(run=run)}, clock=Clock())
    assert w.startup() and w.run_once() == job_id
    with db.transaction() as conn:
        attempt = conn.execute("SELECT * FROM job_perf_attempts WHERE job_id = ?", (job_id,)).fetchone()
        stage = conn.execute("SELECT * FROM job_perf_stages WHERE job_id = ?", (job_id,)).fetchone()
        peaks = dict(conn.execute("SELECT name, value FROM job_perf_peaks WHERE job_id = ?", (job_id,)).fetchall())
    assert attempt["attempt"] == 1 and attempt["ended_at"] is not None and attempt["elapsed_seconds"] >= 0
    assert (stage["stage"], stage["source_id"], stage["count"], len(json.loads(stage["samples_json"]))) == (
        "analytics", "", 1, 1)
    assert peaks[perf.SCRATCH_JOB] == 10 and peaks[perf.SCRATCH_TOTAL] == 10


def test_measurement_failure_never_changes_the_outcome(tmp_path, monkeypatch):
    s, db, job_id = _setup(tmp_path)

    def broken(self, db):
        raise OSError("disk")

    monkeypatch.setattr(Recorder, "flush", broken)
    w = Worker(s, db, runners={"test-windows": Runner(run=lambda ctx: Outcome.complete())}, clock=Clock())
    assert w.startup() and w.run_once() == job_id
    assert job(db, job_id)["state"] == "complete"


def test_runner_exceptions_pass_through_measurement_unchanged(tmp_path):
    _s, db, _ = _setup(tmp_path)
    with pytest.raises(LookupError), measured_job(db, "missing-job", 1, Clock()):
        raise LookupError  # the block's own error propagates; the failed flush (no such job) is only logged


def test_periodic_flush_leaves_the_running_attempt_measured(tmp_path):
    import time

    _s, db, job_id = _setup(tmp_path)

    def stored():
        with db.transaction() as conn:
            return conn.execute("SELECT ended_at FROM job_perf_attempts WHERE job_id = ?", (job_id,)).fetchone()

    with measured_job(db, job_id, 1, Clock(), sample_seconds=0.01, flush_seconds=0.0) as rec:
        perf.observe("normalize", 5, rows=1)
        deadline = time.monotonic() + 10
        while stored() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        row = stored()
        assert row is not None and row["ended_at"] is None  # a process dying now leaves this measurement
    assert rec.ended_at is not None and stored()["ended_at"] is not None
