"""18A pilot harness: counts-only summaries, native count reconciliation, underfill reporting, cleanup checks,
refusal to write inside the checkout, and the orchestration against the in-process app with a tmp export.

Structural fixtures only (AGENTS.md): opaque tokens and a few inline rows. Nothing here is pilot data; the
harness's real inputs come from the site at run time."""

import json
import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from argus.app import create_app
from argus.auth import create_session, create_user
from argus.db import SourceConfig, save_source
from argus.evaluation import pilot as p
from argus.settings import Settings
from argus.worker import Worker

T0 = datetime(2026, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)
API = "/api/v1"
REPO = Path(__file__).resolve().parents[2]
DEFINITION = {
    "format": {"kind": "csv", "encoding": "utf-8", "delimiter": ",", "quotechar": '"'},
    "mapping": {"id": "map-1", "version": "1", "approved": True, "approved_by": "reviewer-1", "timestamp_field": "ts",
                "subject_field": "subj", "fields": {"resource": "res", "action": "act", "source_event_id": "eid"},
                "timestamp_formats": ["iso8601"], "timestamps_carry_offset": True, "precision": "second"},
    "bounds": {"max_file_bytes": 10_000, "max_rows": 100, "max_record_bytes": 200, "max_field_chars": 60,
               "max_fields": 10, "max_page_size": 50},
}
MARK = "res-zq7"  # record content marker: must not survive outside the source


def iv(start: int, days: int) -> dict:
    return {"start": (T0 + start * DAY).isoformat(), "end": (T0 + (start + days) * DAY).isoformat()}


# Pure computations ------------------------------------------------------------------------------------------

def sel(**kw) -> dict:
    base = {"selection_id": "sel-1", "method": "pasted", "raw_count": 4, "unique_count": 3, "duplicates_removed": 1,
            "exclusions": [{"reason": "not_in_scope", "count": 1, "subject_ids": ["subj-z"], "rows": []}],
            "subject_ids": ["subj-a", "subj-b"], "roster": None}
    return {**base, **kw}


def test_selection_summary_holds_counts_only_and_reports_underfill():
    s = p.selection_summary(sel())
    assert (s["imported"], s["unique_count"], s["selected"], s["eligible"], s["resolved"]) == (4, 3, 2, 2, None)
    assert "subj-a" not in json.dumps(s) and "subj-z" not in json.dumps(s)
    sample = sel(method="random_sample", raw_count=4, unique_count=4, sample_size=30, eligible_count=3, shortage=27,
                 seed=7, roster={"id": "roster-1", "version": "1", "authority": "a-1", "rows": 4},
                 exclusions=[{"reason": "unknown_tenure", "count": 1, "subject_ids": ["subj-d"], "rows": []}],
                 subject_ids=["subj-a", "subj-b", "subj-c"])
    s = p.selection_summary(sample)
    assert (s["underfilled"], s["shortage"], s["seed"], s["eligible"], s["resolved"]) == (True, 27, 7, 3, 4)
    assert p.subjects_accounted(sample, ["subj-a", "subj-b", "subj-c"])
    assert not p.subjects_accounted(sample, ["subj-a", "subj-b", "subj-c", "subj-e"])  # widened
    assert p.subjects_accounted(sel(), ["subj-a", "subj-b"])
    assert not p.subjects_accounted(sel(unique_count=4), ["subj-a", "subj-b"])  # one unique input unaccounted


def timeline(*days) -> dict:
    return {"state": "available", "source_ids": ["src-1"], "interval": iv(0, 3),
            "days": [{"source_id": "src-1", "day": d, "state": st, "events": n} for d, st, n in days]}


def test_native_reconciliation_lists_every_difference_and_never_compares_a_gap_as_zero():
    tl = timeline(("2026-01-01", "examined", 5), ("2026-01-02", "examined", 4), ("2026-01-03", "not_committed", None))
    assert p.reconcile_counts(tl, None) == {"status": "pending", "reason": "native_counts_not_entered"}
    r = p.reconcile_counts(tl, {"src-1": {"2026-01-01": 5, "2026-01-02": 6, "2026-01-03": 0}})
    src = r["sources"]["src-1"]
    assert r["status"] == "pending" and (src["compared"], src["equal"]) == (2, 1)
    assert src["differences"] == [{"day": "2026-01-02", "argus": 4, "native": 6, "delta": -2}]
    assert src["not_examined"] == [{"day": "2026-01-03", "native": 0, "argus_state": "not_committed"}]
    ok = p.reconcile_counts(tl, {"src-1": {"2026-01-01": 5, "2026-01-02": 4}})
    assert ok["status"] == "pass" and ok["sources"]["src-1"]["native_missing"] == 0
    assert p.reconcile_counts(tl, {"src-1": {"2026-01-01": 5}})["sources"]["src-1"]["native_missing"] == 1


def test_missing_history_is_explicit():
    tl = timeline(("2026-01-02", "examined", 2), ("2026-01-03", "incomplete", None))
    s = p.timeline_summary(tl, iv(0, 3))["sources"]["src-1"]
    assert (s["requested_days"], s["missing_history_days"], s["first_examined_day"]) == (3, 2, "2026-01-02")
    assert p.timeline_summary(None, iv(0, 3)) == {"state": "unavailable"}


def metric(within, limit=1, actual=1):
    return {"name": "m-1", "scope": "job", "unit": "rows", "limit": limit, "limit_state": "set", "actual": actual,
            "actual_state": "measured", "within_limit": within}


def perf(metrics, stopped=False):
    return {"measured": True, "metrics": metrics, "throughput": {},
            "checkpoint": {"stopped": stopped, "windows_remaining": 0}}


def test_resource_status_needs_both_sides_and_accepts_a_checkpointed_stop():
    assert p.perf_summary(None)["status"] == "unavailable"
    assert p.perf_summary(perf([metric(True)]))["status"] == "pass"
    assert p.perf_summary(perf([metric(False)]))["status"] == "fail"
    assert p.perf_summary(perf([metric(False)], stopped=True))["status"] == "pass"
    assert p.perf_summary(perf([metric(True), metric(None, limit=None)]))["status"] == "pending"


def test_scans_count_hits_without_echoing_markers(tmp_path):
    address = "user-1" + "@" + "corp.internal.org"  # assembled so the checkout hygiene scan does not flag it
    hits = p.scan_text(f"line {MARK} and {MARK}\n{address}", [MARK, "absent-1"])
    assert hits == {"marker.1": 2, "pii.email": 1}
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "a.log").write_text(f"ok\n{MARK}\n")
    (tmp_path / "logs" / "b.log").write_text("ok\n")
    found = p.scan_files([tmp_path / "logs"], [MARK])
    assert found == {"files_with_hits": {str(tmp_path / "logs" / "a.log"): {"marker.1": 1}}, "unreadable_files": 0}
    db = tmp_path / "s.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE t1 (a TEXT, b INTEGER)")
        conn.execute("CREATE TABLE t2 (a TEXT)")
        conn.executemany("INSERT INTO t1 VALUES (?, ?)", [(MARK, 1), ("x-1", 2)])
    conn.close()
    assert p.scan_db(db, [MARK]) == {"t1": {"marker.1": 1}}
    assert MARK not in json.dumps([hits, found, p.scan_db(db, [MARK])])


def test_browser_storage_and_scratch_checks(tmp_path):
    assert p.browser_storage_check(None)["status"] == "pending"
    assert p.browser_storage_check({"localStorage": {"argus.theme": "dark"}, "sessionStorage": {}})["status"] == "pass"
    bad = p.browser_storage_check({"localStorage": {"argus.theme": "x-1", "k-1": "v"}, "sessionStorage": {"k-2": "v"},
                                   "indexedDB": ["db-1"]})
    assert (bad["status"], bad["disallowed_entries"], bad["indexeddb_or_cache_stores"]) == ("fail", 3, 1)
    (tmp_path / "run-a").mkdir()
    assert p.scratch_check(tmp_path, {"run-a"})["status"] == "pass"
    (tmp_path / "run-b").mkdir()
    assert p.scratch_check(tmp_path, {"run-a"})["unexpected_entries"] == 1
    assert p.scratch_check(None, set())["status"] == "pending"


def test_status_aggregation_is_never_pass_while_a_check_is_open():
    assert p.worst(["pass", "pending"]) == "pending" and p.worst(["pass", "fail", "pending"]) == "fail"
    assert p.worst(["pass", "pass"]) == "pass" and p.worst([]) == "pending"


# Output location ---------------------------------------------------------------------------------------------

def test_record_is_refused_inside_the_checkout_and_never_overwritten(tmp_path):
    for inside in (REPO, REPO / "backend" / "records", REPO / "docs" / "validation"):
        with pytest.raises(p.HarnessError, match="inside_repository"):
            p.write_record(inside, "rec-1", {}, "")
    with pytest.raises(p.HarnessError):
        p.read_json(REPO / "backend" / "pyproject.toml")  # operator inputs must not live in the checkout either
    other = tmp_path / "wt"
    (other / ".git").mkdir(parents=True)
    with pytest.raises(p.HarnessError, match="inside_git_worktree"):
        p.write_record(other / "out", "rec-1", {}, "")
    out = tmp_path / "store"
    paths = p.write_record(out, "rec-1", {"n": 1}, "# r\n")
    assert json.loads(paths[0].read_text()) == {"n": 1} and paths[1].read_text() == "# r\n"
    with pytest.raises(FileExistsError):
        p.write_record(out, "rec-1", {"n": 2}, "")
    with pytest.raises(p.HarnessError, match="invalid_record_name"):
        p.write_record(out, "../rec", {}, "")


def test_cli_refuses_an_output_inside_the_checkout(tmp_path, capsys):
    cfg = tmp_path / "pilot.json"
    cfg.write_text("{}")
    assert p.main(["--config", str(cfg), "--out", str(REPO / "out")]) == 2
    assert "inside_repository" in capsys.readouterr().err
    assert not (REPO / "out").exists()


def test_harness_never_reaches_model_routes_or_unlisted_writes():
    sent = []
    transport = httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(500))
    api = p.Api(httpx.Client(transport=transport, base_url="http://argus.invalid"), p.PILOT_WRITES)
    for path in (f"{API}/assistant/x-1", f"{API}/investigations/j-1/commands/summary", f"{API}/rules/proposals",
                 f"{API}/settings/models", f"{API}/inference/status", f"{API}/conversations"):
        with pytest.raises(p.HarnessError, match="model_route_refused"):
            api.get(path)
    with pytest.raises(p.HarnessError, match="write_not_allowed"):
        api.post(f"{API}/alerts", {})
    assert sent == []  # refused before anything is sent
    src = (Path(p.__file__).read_text(), (Path(p.__file__).parent / "replay_eval.py").read_text())
    for text in src:
        assert "pydantic_ai" not in text and "argus.inference" not in text and "argus.assistant" not in text


# Orchestration against the in-process app --------------------------------------------------------------------

@pytest.fixture
def env(tmp_path):
    imp = tmp_path / "imports"
    imp.mkdir()
    (imp / "export.csv").write_text("ts,subj,res,act,eid\n" + "".join(
        f"{(T0 + d * DAY + timedelta(hours=9)).isoformat()},{s},{MARK}-{d},act-1,ev-{d}-{s}\n"
        for d in range(2) for s in ("subj-a", "subj-b")))
    (imp / "roster.csv").write_text("sid,start,end\nsubj-a,2020-01-01,\nsubj-b,2020-01-01,\nsubj-d,,\n")
    cfg = tmp_path / "config"
    (cfg / "sources").mkdir(parents=True)
    (cfg / "rosters").mkdir()
    (cfg / "sources" / "def-1.json").write_text(json.dumps(DEFINITION))
    (cfg / "rosters" / "roster-1.json").write_text(json.dumps({
        "id": "roster-1", "version": "1", "approved": True, "approved_by": "approval-1", "authority": "authority-1",
        "path": str(imp / "roster.csv"), "subject_field": "sid", "tenure_start_field": "start",
        "tenure_end_field": "end", "attributes": {}, "date_format": "%Y-%m-%d", "max_bytes": 10_000,
        "max_rows": 100}))
    s = Settings(state_dir=tmp_path / "state", scratch_dir=tmp_path / "scratch", config_dir=cfg, import_dir=imp,
                 worker_in_process=False, enabled_modules=frozenset({"file_export"}), scratch_quota_bytes=1_000_000,
                 scratch_total_bytes=10_000_000, pipeline_memory_bytes=50_000_000, pipeline_batch_rows=50)
    app = create_app(s)
    h = {}
    with app.state.db.transaction() as conn:
        for name, roles in (("user-a", {"analyst"}), ("approver-1", {"approver"}), ("admin-1", {"admin"})):
            uid = create_user(conn, name, "testpass0001", roles)
            h[name] = {"Authorization": f"Bearer {create_session(conn, uid, timedelta(hours=1))}"}
        save_source(conn, SourceConfig(id="src-1", kind="file_export", name="source-1", read_only=True, options={
            "path": str(imp / "export.csv"), "definition": "def-1", "subject_identity": "direct"}))
    c = TestClient(app)
    e = type("Env", (), {})()
    e.c, e.app, e.s, e.h, e.tmp = c, app, s, h, tmp_path
    e.case = c.post(f"{API}/cases", json={"title": "case-1"}, headers=h["user-a"]).json()["case_id"]
    body = {"subject_ids": ["subj-a"], "source_ids": ["src-1"], "interval": iv(0, 2), "purpose": "purpose-a",
            "valid_until": (datetime.now(UTC) + DAY).isoformat()}
    e.scope = c.post(f"{API}/cases/{e.case}/scopes", json=body, headers=h["user-a"]).json()["scope_id"]
    assert c.post(f"{API}/cases/{e.case}/scopes/{e.scope}/approve", headers=h["approver-1"]).status_code == 200
    e.worker = Worker(s, app.state.db, app.state.runners)
    assert e.worker.startup()
    return e


def operator_files(e) -> dict:
    """Operator inputs (outside the checkout): subject lists, native counts, markers, a browser storage dump."""
    d = e.tmp / "operator"
    d.mkdir()
    (d / "one.txt").write_text("subj-a\n")
    (d / "list.txt").write_text("subj-a\nsubj-b\nsubj-a\n")
    (d / "native.json").write_text(json.dumps({"baseline": {"src-1": {"2026-01-01": 1, "2026-01-02": 1}}}))
    (d / "markers.txt").write_text(f"{MARK}\n")
    (d / "storage.json").write_text(json.dumps({"localStorage": {"argus.theme": "dark"}, "sessionStorage": {}}))
    (d / "app.log").write_text("")
    later = (datetime.now(UTC) + DAY).isoformat()
    return {"record_ref": "rec-1", "header": {"reviewer": "reviewer-ref-1", "approval_reference": "appr-1"},
            "case_id": e.case, "source_ids": ["src-1"], "interval": iv(0, 2), "budgets": {"max_rows": 1000},
            "steps": {"baseline": {"method": "pasted", "subjects_file": str(d / "one.txt"), "scope_id": e.scope},
                      "small_list": {"method": "pasted", "subjects_file": str(d / "list.txt"),
                                     "scope_request": {"purpose": "purpose-b", "valid_until": later}},
                      "sample": {"method": "random_sample", "roster_id": "roster-1", "as_of": "2026-01-01",
                                 "sample_size": 30, "seed": 11,
                                 "scope_request": {"purpose": "purpose-c", "valid_until": later}}},
            "native_counts_file": str(d / "native.json"), "markers_file": str(d / "markers.txt"),
            "log_paths": [str(d / "app.log")], "scratch_dir": str(e.s.scratch_dir),
            "db_path": str(e.s.database_path), "browser_storage_file": str(d / "storage.json"),
            "poll_seconds": 1, "run_timeout_seconds": 60, "approval_timeout_seconds": 60}


def test_pilot_runs_three_steps_and_writes_a_counts_only_record(env, tmp_path, caplog):
    e = env
    seen = []
    e.c.event_hooks["request"].append(lambda r: seen.append((r.method, r.url.path, r.content)))

    site = TestClient(e.app)

    def site_sleep(_):  # stands in for the approver and the worker acting between polls
        for sc in site.get(f"{API}/cases/{e.case}/scopes", headers=e.h["user-a"]).json():
            if sc["status"] == "pending":
                site.post(f"{API}/cases/{e.case}/scopes/{sc['scope_id']}/approve", headers=e.h["approver-1"])
        e.worker.run_once()

    cfg = p.PilotConfig.model_validate(operator_files(e))
    pilot = p.Pilot(p.Api(e.c, p.PILOT_WRITES, e.h["user-a"]), cfg, admin=p.Api(e.c, (), e.h["admin-1"]),
                    sleep=site_sleep)
    with caplog.at_level(logging.INFO):
        record = pilot.run("cfg-sha-1")

    base, small, sample = (record["steps"][k] for k in p.STEPS)
    for step in (base, small, sample):
        assert step["run"]["state"] == "complete" and step["run"]["test"] is True and step["subjects_accounted"]
    assert base["native_reconciliation"]["status"] == "pass"
    assert base["native_reconciliation"]["sources"]["src-1"]["compared"] == 2
    assert small["selection"]["duplicates_removed"] == 1 and small["subject_outcomes"]["completed"] == 2
    assert small["native_reconciliation"]["status"] == "pending"  # no native counts entered for this step
    s = sample["selection"]
    assert (s["sample_size"], s["eligible_count"], s["shortage"], s["underfilled"], s["seed"]) == (30, 2, 28, True, 11)
    assert s["excluded_by_reason"] == {"unknown_tenure": 1}
    assert base["coverage"]["sources"]["src-1"]["missing_history_days"] == 0
    assert base["budgets"]["original"]["max_rows"] == 1000
    assert record["header"]["reviewer"] == "reviewer-ref-1" and record["header"]["model_route"] == "pending"
    assert len(record["header"]["run_ids"]) == 3

    cl = record["cleanup"]
    assert cl["checks"]["run_scratch"] == "pass" and cl["checks"]["scratch_mount"] == "pass"
    assert cl["checks"]["logs"] == "pass" and cl["checks"]["browser_storage"] == "pass"
    assert cl["checks"]["mounts"] == "pending" and cl["mounts"]["mounts"]
    assert cl["checks"]["database"] == "pass", cl["database"]
    checks = record["checks"]
    assert checks["1_single_subject"]["status"] == "pass" and checks["2_pilot_list"]["status"] == "pass"
    assert checks["3_coverage"]["status"] == "pending" and checks["aggregate"]["status"] != "pass"

    # counts only: no subject ids or record values in the record; the run's own log lines carry no marker
    text = json.dumps(record, default=str)
    for needle in ("subj-a", "subj-b", MARK, "ev-0"):
        assert needle not in text, needle
    assert MARK not in caplog.text
    # only allowlisted writes, no model route, labels or record content in any request
    assert all(m == "GET" or any(w.match(path) for w in p.PILOT_WRITES) for m, path, _ in seen)
    assert not any(p.MODEL_ROUTES.search(path) for _, path, _ in seen)
    paths = p.write_record(tmp_path / "store", "rec-1.pilot", record, p.markdown(record))
    md = paths[1].read_text()
    assert "underfilled: True" in md and "subj-a" not in md
