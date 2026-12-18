"""10A: timeline days (gap vs measured count vs aggregate-only) and measured cleanup state after a run ends.
Structural fixtures only: reuses the 05A and 08A environments (opaque tokens, inline rows in a tmp export)."""

import json
from datetime import UTC, datetime

import test_runs_single_source as single
from test_discovery_api import ANALYTICS, dev, make_env, save
from test_runs_single_source import API, launch, worker

from argus.analytics.store import store
from argus.db import ts

env = single.env  # the 05A fixture: approved scope, file export source, members


def _get(e, job, what, user="user-a"):
    return e.c.get(f"{API}/investigations/{job}/{what}", headers=e.h[user])


def test_timeline_days_after_a_real_run_and_cleanup_reports_scratch_gone(env):
    inv = launch(env).json()
    job = inv["job_id"]
    before = _get(env, job, "timeline").json()
    assert before["state"] == "available"
    assert [(d["day"], d["state"], d["events"]) for d in before["days"]] == [
        ("2026-01-01", "not_committed", None), ("2026-01-02", "not_committed", None),
        ("2026-01-03", "not_committed", None)]  # gaps, never zero
    assert _get(env, job, "cleanup").json()["ended"] is False

    assert worker(env).run_once() == job
    days = _get(env, job, "timeline").json()["days"]
    assert [(d["day"], d["state"], d["events"]) for d in days] == [
        ("2026-01-01", "examined", 1), ("2026-01-02", "examined", 2), ("2026-01-03", "examined", 1)]
    assert {d["examined_by"] for d in days} <= {"aggregate", "detailed", None}

    c = _get(env, job, "cleanup").json()
    assert (c["job_state"], c["ended"], c["findings"]) == ("complete", True, 0)
    assert c["scratch"] == {"state": "absent", "bytes": None}
    rows = {d["table"]: d for d in c["derived"]}
    assert rows["checkpoints"]["rows"] == 3 and rows["checkpoints"]["without_expiry"] == 3  # no retention set
    assert rows["analytics_deviations"]["rows"] == 0


def test_partial_days_aggregate_flags_and_multi_day_windows_are_not_invented(env):
    job = launch(env).json()["job_id"]
    with env.app.state.db.transaction() as conn:
        add = ("INSERT INTO checkpoints (job_id, source_id, window_start, window_end, committed_at, meta_json) "
               "VALUES (?, 'src-1', ?, ?, ?, ?)")
        conn.execute(add, (job, "2026-01-01T00:00:00.000000+00:00", "2026-01-01T12:00:00.000000+00:00",
                           "2026-01-01T00:00:00.000000+00:00", json.dumps({"events": 4})))
        conn.execute(add, (job, "2026-01-02T00:00:00.000000+00:00", "2026-01-03T00:00:00.000000+00:00",
                           "2026-01-02T00:00:00.000000+00:00",
                           json.dumps({"events": 0, "examined_by_aggregate": True, "subjects_incomplete": 0,
                                       "truncated": False})))
        conn.execute(add, (job, "2026-01-03T00:00:00.000000+00:00", "2026-01-05T00:00:00.000000+00:00",
                           "2026-01-02T00:00:00.000000+00:00", json.dumps({"events": 9, "truncated": True})))
    d1, d2, d3 = _get(env, job, "timeline").json()["days"]
    assert (d1["state"], d1["events"]) == ("partly_committed", None)
    assert (d2["state"], d2["events"], d2["examined_by"]) == ("examined", 0, "aggregate")  # measured zero
    assert (d3["state"], d3["events"], d3["count_note"]) == ("incomplete", None, "window_spans_days")


def test_timeline_and_cleanup_refuse_non_members_and_report_expiry(env):
    job = launch(env).json()["job_id"]
    assert _get(env, job, "timeline", "user-b").status_code == 404
    assert _get(env, job, "cleanup", "user-b").status_code == 404
    worker(env).run_once()
    with env.app.state.db.transaction() as conn:
        conn.execute("DELETE FROM checkpoints WHERE job_id = ?", (job,))
    assert _get(env, job, "timeline").json()["state"] == "expired"
    assert {d["table"]: d["rows"] for d in _get(env, job, "cleanup").json()["derived"]}["checkpoints"] == 0


def test_cleanup_counts_retained_findings_and_expiring_derived_rows(tmp_path):
    e = make_env(tmp_path)
    store(e.db, e.job, ANALYTICS, (dev(3, 4.0), dev(4, 3.5)))
    cid = e.c.get(f"{API}/investigations/{e.job}/candidates", headers=e.h["user-a"]).json()["candidates"][0][
        "candidate"]["candidate_id"]
    r = save(e, cid, evidence=[{"source_id": "src-1", "raw_locator": "row:2"}])
    assert r.status_code == 201, r.json()
    with e.db.transaction() as conn:
        conn.execute("UPDATE analytics_deviations SET expires_at = ? WHERE job_id = ?",
                     (ts(datetime(2030, 1, 1, tzinfo=UTC)), e.job))
    c = e.c.get(f"{API}/investigations/{e.job}/cleanup", headers=e.h["user-a"]).json()
    assert c["findings"] == 1
    devs = {d["table"]: d for d in c["derived"]}["analytics_deviations"]
    assert devs["rows"] == 2 and devs["without_expiry"] == 0 and devs["earliest_expiry"].startswith("2030-01-01")
