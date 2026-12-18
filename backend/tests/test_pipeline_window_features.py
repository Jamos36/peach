"""21A-D1: per-window features are durable for the job (not the attempt), written atomically with the checkpoint,
categorical (D-019), never double counted on replay and deleted with the checkpoint. Structural fixtures only."""

from datetime import timedelta

import polars as pl
from _worker_support import T0, Clock, make_db, queued_job, requeue, settings
from test_pipeline_runner import PROV, FakeAdapter

from argus.contracts import CoverageState, NormalizedEvent
from argus.db import purge_expired
from argus.pipeline import KIND, SourceBinding, read_features, run
from argus.pipeline.features import ACTION_DAYS, PROCESS_DAYS, SUBJECT_DAYS, commit_window
from argus.worker import Outcome, Runner, Window, Worker

SUBJECTS = ("subj-a", "subj-b")
TABLES = ("window_subject_days", "window_action_days", "window_process_days")
OPAQUE = "tok-7f3a9c2e1b4d5f6a8e9c0b1d2f3a4b5c"


def ev(day: int, subj: str = "subj-a", action: str = "act-1", proc: str | None = None) -> NormalizedEvent:
    data = {"source_id": "src-1", "timestamp": (T0 + timedelta(days=day, hours=10)).isoformat(),
            "timestamp_precision": "microsecond", "subject_ref": subj, "resource": f"res-{OPAQUE}",
            "action": action, "mapping_version": "map-1:1", "provenance": PROV}
    if proc is not None:
        data["process"] = {"name": proc, "command_line": f"{proc} /c {OPAQUE}"}
    return NormalizedEvent.model_validate(data)


EVENTS = [ev(0, proc="C:\\Windows\\System32\\CMD.EXE"), ev(0, action=f"act {OPAQUE} password=x", proc=OPAQUE),
          ev(1), ev(2, "subj-b"), ev(3), ev(4)]


def _setup(tmp_path):
    s = settings(tmp_path, scratch_quota_bytes=10_000_000, scratch_total_bytes=20_000_000,
                 pipeline_memory_bytes=50_000_000, pipeline_batch_rows=2)
    db = make_db(s)
    return s, db, queued_job(db, kind=KIND)


def _go(s, db, adapter, out, w=None, extra=None):
    def go(ctx):
        outcome = run(ctx, s, lambda c, src: SourceBinding(adapter, SUBJECTS, ("resource", "action")))
        if extra:
            extra(ctx)
        out.append(read_features(ctx))
        return outcome

    if w is None:
        w = Worker(s, db, runners={}, clock=Clock())
        assert w.startup()
    w.runners = {KIND: Runner(run=go)}
    w.run_once()
    return w


def _rows(db, table, job_id):
    with db.transaction() as conn:
        return [tuple(r) for r in conn.execute(f"SELECT * FROM {table} WHERE job_id = ? ORDER BY 2, 3, 4, 5",
                                              (job_id,))]


def _drop_order(f):
    names = {f.application_key(n): n for n in ("cmd.exe", OPAQUE)}  # digests are per job: compare by name
    procs = f.process_days.with_columns(pl.col("process_name").replace_strict(names)).sort(pl.all())
    return f.subject_days.drop("mapping_versions").to_dicts(), f.action_days.to_dicts(), procs.to_dicts()


def test_resumed_job_reads_every_attempts_windows_like_an_uninterrupted_run(tmp_path):
    s, db, job_id = _setup(tmp_path)
    adapter, out = FakeAdapter(EVENTS, fail={(T0 + timedelta(days=2)).date()}), []
    w = _go(s, db, adapter, out)
    assert out[0].subject_days.filter(pl.col("coverage_state") == "failed").height == 2  # this attempt's gap
    adapter.fail.clear()
    requeue(db, job_id)
    _go(s, db, adapter, out, w)
    f = out[1]
    assert f.expired_windows == ()
    assert f.subject_days.height == 10 and set(f.subject_days["coverage_state"]) == {CoverageState.examined.value}
    day0 = f.subject_days.filter((pl.col("window_start") == T0) & (pl.col("subject_ref") == "subj-a")).to_dicts()[0]
    assert (day0["events"], day0["events_observed"], day0["unique_resources"], day0["mapping_versions"]) == (
        2, 2, 1, ["map-1:1"])

    s2, db2, _ = _setup(tmp_path / "clean")
    clean = []
    _go(s2, db2, FakeAdapter(EVENTS), clean)
    assert _drop_order(f) == _drop_order(clean[0])  # same union as an uninterrupted run, nothing double counted


def test_stored_keys_are_categorical_and_hold_no_record_values(tmp_path):
    s, db, job_id = _setup(tmp_path)
    out = []
    _go(s, db, FakeAdapter(EVENTS), out)
    acts = out[0].action_days.filter(pl.col("window_start") == T0)
    assert sorted(zip(acts["action"], acts["events"], strict=True)) == [("act-1", 1), ("other", 1)]
    procs, key = out[0].process_days, out[0].application_key
    assert sorted(zip(procs["process_name"], procs["events"], strict=True)) == sorted([(key("cmd.exe"), 1),
                                                                                       (key(OPAQUE), 1)])
    assert key("C:\\x\\CMD.EXE") == key("cmd.exe") != key("bash")  # normalized base name, then keyed
    dump = repr([_rows(db, t, job_id) for t in TABLES])
    assert not [n for n in (OPAQUE, "password", "res-", "System32", "cmd", "CMD") if n in dump]


def test_replayed_commit_writes_nothing_and_uncommit_or_purge_deletes_the_features(tmp_path):
    s, db, job_id = _setup(tmp_path)
    w0 = Window("src-1", T0, T0 + timedelta(days=1))
    sd = pl.DataFrame([("src-1", T0, w0.end, "subj-a", 3, 3, 1, ["m:1"], "examined", None, "detailed", None, None)],
                      schema=SUBJECT_DAYS, orient="row")
    ad = pl.DataFrame([("src-1", T0, "subj-a", "act-1", 3)], schema=ACTION_DAYS, orient="row")
    pd = pl.DataFrame([("src-1", T0, "subj-a", "/usr/bin/Bash", 2)], schema=PROCESS_DAYS, orient="row")
    seen = []

    def body(ctx):
        assert commit_window(ctx, w0, {"events": 3}, sd, ad, pd)
        assert not commit_window(ctx, w0, {"events": 3}, sd, ad, pd)  # replay: nothing written twice
        seen.append({t: len(_rows(db, t, job_id)) for t in TABLES})
        ctx.uncommit_window(w0)
        seen.append({t: len(_rows(db, t, job_id)) for t in TABLES})
        assert commit_window(ctx, w0, {"events": 3}, sd, ad, pd)
        seen.append(read_features(ctx))

    with db.transaction() as conn:
        conn.execute("INSERT INTO retention_policies (object_type, days) VALUES ('checkpoints', 1)")
    def runner(ctx):
        body(ctx)
        return Outcome.complete()

    w = Worker(s, db, runners={KIND: Runner(run=runner, needs_scratch=False)}, clock=Clock())
    assert w.startup()
    w.run_once()
    assert seen[0] == dict.fromkeys(TABLES, 1) and seen[1] == dict.fromkeys(TABLES, 0)
    f = seen[2]
    assert f.process_days["process_name"].to_list() == [f.application_key("bash")] and f.expired_windows == ()
    (row,) = _rows(db, "window_subject_days", job_id)
    with db.transaction() as conn:
        (cp_expiry,) = conn.execute("SELECT expires_at FROM checkpoints WHERE job_id = ?", (job_id,)).fetchone()
    assert cp_expiry is not None and row[-1] == cp_expiry  # same expiry as the checkpoint (cleanup view)
    with db.transaction() as conn:
        purge_expired(conn, now=T0 + timedelta(days=3650))
    assert not any(_rows(db, t, job_id) for t in TABLES)
