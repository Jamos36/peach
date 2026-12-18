"""09B API: daily and monthly summaries of a real two-subject run, live sessions, change-point drill with 09A
chains, comparisons limited to the run's subjects (API and scripted agent), expired or unavailable sources marked,
temporary storage that expires with the run unless retained, and the retained copy's integrity hash.
Structural fixtures only: opaque tokens, a handful of inline rows in a tmp export."""

import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic_ai.messages import ToolCallPart
from test_correlation_links import HASH, PATH, cfg
from test_discovery_api import Script, ScriptedInference

from argus.analytics import (
    AnalyticsConfig,
    ChangeConfig,
    ChangePoint,
    ChangeResult,
    Feature,
    Hint,
    WindowStats,
)
from argus.analytics.store import store
from argus.app import create_app
from argus.auth import create_session, create_user
from argus.contracts import Interval
from argus.correlation import summaries as sm
from argus.db import SourceConfig, now_utc, save_source
from argus.db.source_status import record_contact
from argus.inference.service import Limits
from argus.settings import Settings
from argus.worker import Worker

T0 = datetime(2026, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)
API = "/api/v1"
TOKEN = "res-zq"  # record content marker: never stored outside the source
DEFINITION = {
    "format": {"kind": "csv", "encoding": "utf-8", "delimiter": ",", "quotechar": '"'},
    "mapping": {"id": "map-1", "version": "1", "approved": True, "approved_by": "reviewer-1", "timestamp_field": "ts",
                "subject_field": "subj", "fields": {"resource": "res", "action": "act", "source_event_id": "eid"},
                "timestamp_formats": ["iso8601"], "timestamps_carry_offset": True, "precision": "second"},
    "bounds": {"max_file_bytes": 10_000, "max_rows": 100, "max_record_bytes": 200, "max_field_chars": 60,
               "max_fields": 10, "max_page_size": 50},
}
ROWS = [  # ts, subject, resource, action
    ("2026-01-01T09:00:00+00:00", "subj-x", f"{TOKEN}-0", "act-1"),  # not a subject of the run
    ("2026-01-01T10:00:00+00:00", "subj-a", "hash-0000abcd", "act-1"),
    ("2026-01-01T10:05:00+00:00", "subj-a", "hash-0000abcd", "act-2"),
    ("2026-01-01T11:00:00+00:00", "subj-b", f"{TOKEN}-1", "act-1"),
    ("2026-01-01T12:00:00+00:00", "subj-a", f"{TOKEN}-2", "act-1"),
    ("2026-01-02T08:00:00+00:00", "subj-a", f"{TOKEN}-3", "act-1"),
    ("2026-01-02T08:00:00+00:00", "subj-b", f"{TOKEN}-4", "act-1"),
    ("2026-01-02T09:00:00+00:00", "subj-b", f"{TOKEN}-5", "act-1"),
]
MODULES = frozenset({"file_export", "analytics", "discovery", "inference", "correlation"})
# Test values (P-007), not production policy.
NARRATIVE = sm.NarrativeLimits(model=Limits(requests=6, output_retries=1, tool_calls=6, total_tokens=None,
                                            timeout_seconds=5), scope_violations=1)
SUMMARY = sm.SummaryConfig(session_gap_seconds=600, max_span_seconds=2 * 86400, max_events=50,
                           source_timeout_seconds=5, narrative=NARRATIVE)


def iv(start_day: int, days: int) -> dict:
    return {"start": (T0 + start_day * DAY).isoformat(), "end": (T0 + (start_day + days) * DAY).isoformat()}


@pytest.fixture
def env(tmp_path):
    imp = tmp_path / "imports"
    imp.mkdir()
    (imp / "export.csv").write_text("ts,subj,res,act,eid\n" + "".join(
        f"{t},{s},{r},{a},eid-{i}\n" for i, (t, s, r, a) in enumerate(ROWS)))
    (tmp_path / "config" / "sources").mkdir(parents=True)
    (tmp_path / "config" / "sources" / "def-1.json").write_text(json.dumps(DEFINITION))
    s = Settings(state_dir=tmp_path / "state", scratch_dir=tmp_path / "scratch", config_dir=tmp_path / "config",
                 import_dir=imp, worker_in_process=False, enabled_modules=MODULES, scratch_quota_bytes=1_000_000,
                 scratch_total_bytes=10_000_000, pipeline_memory_bytes=50_000_000, pipeline_batch_rows=50)
    app = create_app(s)
    assert app.state.summary_config is None  # no site file: sessions and narrative report config_unset
    app.state.summary_config = SUMMARY
    app.state.correlation_config = cfg(keys=(HASH, PATH), clock_skew_seconds={"src-1": 0})
    e = type("Env", (), {})()
    e.script = Script([ToolCallPart(tool_name="final_result", args={"text": "text-1", "cited": []})])
    app.state.inference_factory = lambda conn, settings: ScriptedInference(e.script)
    h = {}
    with app.state.db.transaction() as conn:
        create_user(conn, "admin-1", "testpass0001", {"admin"})
        for name, roles in (("user-a", {"analyst"}), ("user-b", {"analyst"}), ("approver-1", {"approver"})):
            uid = create_user(conn, name, "testpass0001", roles)
            h[name] = {"Authorization": f"Bearer {create_session(conn, uid, timedelta(hours=1))}"}
        save_source(conn, SourceConfig(id="src-1", kind="file_export", name="source-1", read_only=True, options={
            "path": str(imp / "export.csv"), "definition": "def-1", "subject_identity": "direct"}))
    c = TestClient(app)
    e.c, e.app, e.db, e.h, e.s, e.export = c, app, app.state.db, h, s, imp / "export.csv"
    e.case = c.post(f"{API}/cases", json={"title": "case-1"}, headers=h["user-a"]).json()["case_id"]
    body = {"subject_ids": ["subj-a", "subj-b", "subj-x"], "source_ids": ["src-1"], "interval": iv(0, 2),
            "purpose": "purpose-a", "valid_until": (datetime.now(UTC) + DAY).isoformat()}
    scope = c.post(f"{API}/cases/{e.case}/scopes", json=body, headers=h["user-a"]).json()["scope_id"]
    assert c.post(f"{API}/cases/{e.case}/scopes/{scope}/approve", headers=h["approver-1"]).status_code == 200
    sel = c.post(f"{API}/cases/{e.case}/selections", json={"method": "pasted", "text": "subj-a subj-b"},
                 headers=h["user-a"]).json()
    r = c.post(f"{API}/selections/{sel['selection_id']}/launch", headers={**h["user-a"], "Idempotency-Key": "k-1"},
               json={"scope_id": scope, "source_ids": ["src-1"], "interval": iv(0, 2), "reason": "reason-a"})
    assert r.status_code == 201, r.json()
    e.job = r.json()["job_id"]
    w = Worker(s, app.state.db, app.state.runners)
    assert w.startup() and w.run_once() == e.job
    return e


def get(e, what="summaries", user="user-a", **params):
    return e.c.get(f"{API}/investigations/{e.job}/{what}", params=params, headers=e.h[user])


def post(e, what, body, user="user-a"):
    return e.c.post(f"{API}/investigations/{e.job}/{what}", json=body, headers=e.h[user])


def audit_outcomes(e, action) -> list[str]:
    with e.db.transaction() as conn:
        return [r[0] for r in conn.execute("SELECT outcome FROM audit WHERE action = ? ORDER BY id", (action,))]


def count(e, table="summaries") -> int:
    with e.db.transaction() as conn:
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def db_text(e) -> str:
    with e.db.transaction() as conn:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        return "\n".join(str(tuple(row)) for t in tables for row in conn.execute(f"SELECT * FROM {t}"))


# Daily and monthly -----------------------------------------------------------------------------------------

def test_daily_and_monthly_summaries_of_the_run_subjects(env):
    r = get(env, level="daily")
    assert r.status_code == 200, r.json()
    body = r.json()
    assert body["state"] == "available" and body["total"] == 4 and body["window_clipped"] is False
    got = {(s["subject_ref"], s["period"]["start"][:10]): s for s in body["summaries"]}
    assert {k: s["events"] for k, s in got.items()} == {
        ("subj-a", "2026-01-01"): 3, ("subj-a", "2026-01-02"): 1, ("subj-b", "2026-01-01"): 1,
        ("subj-b", "2026-01-02"): 2}  # subj-x rows are never counted
    day = got[("subj-a", "2026-01-01")]
    assert day["complete"] is True and day["unavailable"] == []
    assert [(w["source_id"], w["start"], w["end"], w["state"], w["events"], w["available"]) for w in day["windows"]] \
        == [("src-1", "2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z", "examined", 3, True)]
    months = get(env, level="monthly", subject="subj-b").json()["summaries"]
    assert [(m["events"], len(m["children"])) for m in months] == [(3, 2)]
    clipped = get(env, level="daily", subject="subj-a", **{"from": "2025-12-01T00:00:00+00:00",
                                                           "to": "2026-01-02T00:00:00+00:00"}).json()
    assert clipped["window_clipped"] is True and clipped["window"]["start"] == "2026-01-01T00:00:00Z"
    assert clipped["total"] == 1
    assert get(env, level="daily", user="user-b").status_code == 404  # not a case member


def test_subject_outside_the_run_is_refused_and_recorded(env):
    for r in (get(env, level="daily", subject="subj-x"),
              post(env, "compare-subjects", {"subjects": ["subj-a", "subj-x"]})):
        assert r.status_code == 403 and r.json()["code"] == "scope_expansion_refused"
        assert r.json()["detail"] == {"refused": 1}
    assert audit_outcomes(env, "summaries.read") == ["scope_expansion_refused"]
    assert audit_outcomes(env, "summaries.compare") == ["scope_expansion_refused"]
    assert count(env) == 0  # nothing was read or stored for the refused requests


def test_compare_subjects_of_the_same_run(env):
    r = post(env, "compare-subjects", {"subjects": ["subj-a", "subj-b"], "level": "monthly"})
    assert r.status_code == 200, r.json()
    body = r.json()
    assert [(s["subject_ref"], s["rollup"]["events"], s["rollup"]["level"]) for s in body["subjects"]] == [
        ("subj-a", 4, "window"), ("subj-b", 3, "window")]
    assert [p["events"] for p in body["subjects"][1]["periods"]] == [3] and body["narrative"] is None
    assert post(env, "compare-subjects", {"subjects": ["subj-a", "subj-a"]}).json()["code"] == "two_subjects_required"


# Availability ----------------------------------------------------------------------------------------------

def test_expired_and_disconnected_sources_are_marked_unavailable(env):
    with env.db.transaction() as conn:
        conn.execute("UPDATE checkpoints SET meta_json = json_set(meta_json, '$.before_retention', json('true')) "
                     "WHERE job_id = ? AND window_start LIKE '2026-01-01%'", (env.job,))
    days = get(env, level="daily", subject="subj-a").json()["summaries"]
    assert [(w["available"], w["unavailable_reason"]) for d in days for w in d["windows"]] == [
        (False, "source_expired"), (True, None)]
    assert days[0]["unavailable"] == [{"source_id": "src-1", "reason": "source_expired"}]
    with env.db.transaction() as conn:
        record_contact(conn, "src-1", "health_test", now_utc(), failure="connection_refused")
    days = get(env, level="daily", subject="subj-a").json()["summaries"]
    assert days[1]["windows"][0]["unavailable_reason"] == "source_disconnected"


# Sessions --------------------------------------------------------------------------------------------------

def test_sessions_read_live_with_references_and_no_content_stored(env):
    params = {"level": "session", "subject": "subj-a", "from": iv(0, 1)["start"], "to": iv(0, 1)["end"]}
    r = get(env, **params)
    assert r.status_code == 200, r.json()
    body = r.json()
    assert [(s["events"], s["complete"]) for s in body["summaries"]] == [(2, True), (1, True)]
    assert [ref["source_event_id"] for ref in body["summaries"][0]["event_refs"]] == ["eid-1", "eid-2"]
    assert body["reads"][0]["state"] == "complete"
    assert TOKEN not in db_text(env) and "hash-0000abcd" not in db_text(env)
    assert get(env, level="session", subject="subj-a").json()["code"] == "session_window_required"
    env.app.state.summary_config = None
    assert get(env, **params).json()["state"] == "config_unset"


# Drill into a change point ---------------------------------------------------------------------------------

def stats(start: int, days: int) -> WindowStats:
    return WindowStats(period=Interval(start=T0 + start * DAY, end=T0 + (start + days) * DAY), n=1, median=1.0,
                       mad=0.0, days=(), values=(), gaps=(), covered_share=1.0)


def test_drill_returns_both_windows_sessions_and_chains(env):
    p = ChangePoint(source_id="src-1", subject_ref="subj-a", feature=Feature.events, day=(T0 + DAY).date(),
                    method="m", before=stats(0, 1), after=stats(1, 1), abs_change=2.0, effect=None,
                    gap_days_between=0, support_labels=("flat_windows",), classification_hint=Hint.undetermined,
                    hint_reasons=())
    config = AnalyticsConfig(lookback_days=7, min_support=2, comparison="all_days", changes=ChangeConfig(
        min_segment_days=1, min_support=1, min_abs_change=1.0, min_effect=1.0, max_change_points=1,
        max_bridge_gap_days=0, context_days=0, min_peer_subjects=2, telemetry_share=0.5))
    store(env.db, env.job, config, (), ChangeResult(change_points=(p,), context=(), deviations=()))
    cid = sm.change_id("src-1", "subj-a", "events", None, p.day)
    days = get(env, level="daily", subject="subj-a").json()["summaries"]
    assert days[1]["flags"][0]["kind"] == "change_point" and days[1]["flags"][0]["ref"] == cid
    r = get(env, f"changes/{cid}/drill")
    assert r.status_code == 200, r.json()
    body = r.json()
    assert body["subject_ref"] == "subj-a" and body["live"] == "available"
    assert (body["before"]["rollup"]["events"], body["after"]["rollup"]["events"]) == (3, 1)
    assert [d["period"]["start"][:10] for d in body["before"]["days"]] == ["2026-01-01"]
    assert body["change_day"]["period"]["start"] == "2026-01-02T00:00:00Z"
    assert [s["events"] for s in body["sessions"]] == [1]
    corr = body["correlation"]
    assert corr["anchor"]["kind"] == "change_point" and corr["anchor"]["id"] == cid
    assert corr["window"] == {"start": "2026-01-02T00:00:00Z", "end": "2026-01-03T00:00:00Z"}
    assert get(env, "changes/chg-0000/drill").status_code == 404
    still = get(env, f"changes/{cid}/drill", live="false").json()
    assert still["live"] == "not_requested" and still["correlation"] is None


# Temporary storage and retention ---------------------------------------------------------------------------

def test_retained_copy_has_integrity_hash_and_outlives_expiry(env):
    days = get(env, level="daily", subject="subj-a").json()["summaries"]
    sid = days[0]["summary_id"]
    r = post(env, f"summaries/{sid}/retain", {"reason": "reason-1"})
    assert r.status_code == 201, r.json()
    kept = r.json()
    assert kept["created"] is True and kept["summary_id"] == sid and kept["reason"] == "reason-1"
    assert post(env, f"summaries/{sid}/retain", {"reason": "reason-1"}).status_code == 200  # same content: once
    with env.db.transaction() as conn:
        row = conn.execute("SELECT * FROM retained_evidence WHERE id = ?", (kept["evidence_id"],)).fetchone()
    assert row["sha256"] == kept["sha256"] == hashlib.sha256(row["ref_json"].encode()).hexdigest()
    assert row["case_id"] == env.case and row["reason"] == "reason-1"
    copy = json.loads(row["ref_json"])
    assert copy["kind"] == "summary/1" and copy["summary"]["events"] == 3
    assert TOKEN not in row["ref_json"] and "hash-0000abcd" not in row["ref_json"]
    with env.db.transaction() as conn:  # retention purge of the run's checkpoints
        conn.execute("DELETE FROM checkpoints WHERE job_id = ?", (env.job,))
    assert count(env) == 0 and count(env, "retained_evidence") == 1
    assert get(env, level="daily").json()["state"] == "expired"
    assert post(env, f"summaries/{sid}/retain", {"reason": "reason-1"}).status_code == 404


def test_summaries_are_deleted_when_a_new_attempt_starts(env):
    get(env, level="monthly")
    assert count(env) == 1 * 2  # one month per subject (the page that was returned)
    with env.db.transaction() as conn:
        conn.execute("UPDATE jobs SET state = 'running' WHERE id = ?", (env.job,))
    assert count(env) == 0


# Narrative (scripted model) --------------------------------------------------------------------------------

def compare_with_narrative(e):
    return post(e, "compare-subjects", {"subjects": ["subj-a", "subj-b"], "narrative": True})


def test_narrative_is_a_hypothesis_citing_summaries(env):
    rollup = sm.summary_id(env.job, "window", "subj-a", Interval(**{k: datetime.fromisoformat(v) for k, v in
                                                                     iv(0, 2).items()}))
    env.script = Script([ToolCallPart(tool_name="get_summary", args={"subject": "subj-b", "level": "window",
                                                                     "start": "2026-01-01"})],
                        [ToolCallPart(tool_name="final_result", args={"text": "text-1", "cited": [rollup]})])
    body = compare_with_narrative(env).json()
    n = body["narrative"]
    assert n["state"] == "complete" and n["narrative"]["kind"] == "hypothesis"
    assert n["narrative"]["cited"] == [rollup] and n["scope_violations"] == []
    assert audit_outcomes(env, "summaries.narrative") == ["started", "complete"]


def test_agent_cannot_add_a_subject_beyond_the_run(env):
    ask = ToolCallPart(tool_name="get_summary", args={"subject": "subj-x", "level": "daily", "start": "2026-01-01"})
    wider = ToolCallPart(tool_name="compare_subjects", args={"subjects": ["subj-a", "subj-x"]})
    env.script = Script([ask], [wider], [ToolCallPart(tool_name="final_result", args={"text": "t", "cited": []})])
    n = compare_with_narrative(env).json()["narrative"]
    assert n["state"] == "refused" and n["reason"] == "scope_expansion_refused" and n["narrative"] is None
    assert [(v["tool"], v["code"]) for v in n["scope_violations"]] == [
        ("get_summary", "subject_out_of_scope"), ("compare_subjects", "subject_out_of_scope")]
    assert audit_outcomes(env, "summaries.narrative") == ["started", "scope_expansion_refused"]
    from argus.correlation.narrative import TOOLS
    assert sorted(TOOLS.tools) == ["compare_subjects", "get_summary"]  # no tool adds a subject


def test_one_refusal_within_the_limit_is_recorded(env):
    env.script = Script([ToolCallPart(tool_name="get_summary", args={"subject": "subj-x", "level": "daily",
                                                                     "start": "2026-01-01"})],
                        [ToolCallPart(tool_name="final_result", args={"text": "t", "cited": []})])
    n = compare_with_narrative(env).json()["narrative"]
    assert n["state"] == "complete" and len(n["scope_violations"]) == 1
    assert audit_outcomes(env, "summaries.narrative") == ["started", "refused:subject_out_of_scope", "complete"]


def test_narrative_unavailable_without_configuration(env):
    env.app.state.summary_config = SUMMARY.model_copy(update={"narrative": None})
    assert compare_with_narrative(env).json()["narrative"] == {"state": "unavailable", "reason": "narrative_unset",
                                                               "narrative": None, "scope_violations": []}
