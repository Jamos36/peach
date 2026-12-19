"""09C reconciliation: real small planned runs over tmp file exports through the worker, in survey (aggregate-first)
and exhaustive (detailed) modes over identical authorized windows. Equal counts where expected; differences
classified by budget, missing fields, source failure and attribution; omitted periods and unresolved identities
listed; mismatched scopes refused; the report shows the reconciliation and sign-off requires acknowledging it.
Structural fixtures only: opaque tokens and a handful of inline rows."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from argus.app import create_app
from argus.auth import create_session, create_user
from argus.db import SourceConfig, save_source
from argus.identity import AliasRecord, Directory
from argus.jobs.binding import default_factory
from argus.settings import Settings
from argus.worker import Worker

T0 = datetime(2026, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)
API = "/api/v1"
SUBJECTS = ["subj-a", "subj-b"]


def definition(required=()):
    return {
        "format": {"kind": "csv", "encoding": "utf-8", "delimiter": ",", "quotechar": '"'},
        "mapping": {"id": "map-1", "version": "1", "approved": True, "approved_by": "reviewer-1",
                    "timestamp_field": "ts", "subject_field": "subj", "required": list(required),
                    "fields": {"resource": "res", "action": "act", "source_event_id": "eid"},
                    "timestamp_formats": ["iso8601"], "timestamps_carry_offset": True, "precision": "second"},
        "bounds": {"max_file_bytes": 10_000, "max_rows": 100, "max_record_bytes": 200, "max_field_chars": 60,
                   "max_fields": 10, "max_page_size": 50},
    }


# (day, hour, subject, resource); an empty resource is a row missing a required mapped field (src-3 only)
EXPORTS = {
    "src-1": [(0, 1, "subj-a", "res-1"), (0, 2, "subj-a", "res-2"), (0, 3, "subj-b", "res-1"),
              (1, 1, "subj-a", "res-1"), (1, 2, "subj-b", "res-1"), (2, 1, "subj-a", "res-1")],
    "src-2": [(0, 4, "subj-a", "res-1"), (2, 5, "subj-b", "res-2")],
    "src-3": [(0, 1, "subj-a", "res-1"), (1, 1, "subj-b", "res-1"), (1, 2, "subj-a", "")],
    "src-d": [(0, 1, "alias-1", "res-1")],
}


def iv(start_day: int, days: int) -> dict:
    return {"start": (T0 + start_day * DAY).isoformat(), "end": (T0 + (start_day + days) * DAY).isoformat()}


class Spy:
    def __init__(self):
        self.wrap = None

    def __call__(self, cfg, settings, **kw):
        adapter = default_factory(cfg, settings, **kw)
        return self.wrap(cfg.id, adapter) if self.wrap else adapter


@pytest.fixture
def env(tmp_path):
    imp = tmp_path / "imports"
    imp.mkdir()
    cfg = tmp_path / "config"
    (cfg / "sources").mkdir(parents=True)
    (cfg / "sources" / "def-1.json").write_text(json.dumps(definition()))
    (cfg / "sources" / "def-2.json").write_text(json.dumps(definition(required=("res",))))
    s = Settings(state_dir=tmp_path / "state", scratch_dir=tmp_path / "scratch", config_dir=cfg, import_dir=imp,
                 worker_in_process=False, enabled_modules=frozenset({"file_export", "reports"}), scratch_quota_bytes=1_000_000,
                 scratch_total_bytes=10_000_000, pipeline_memory_bytes=50_000_000, pipeline_batch_rows=50)
    app = create_app(s)
    app.state.adapter_factory = spy = Spy()
    h = {}
    with app.state.db.transaction() as conn:
        create_user(conn, "admin-1", "testpass0001", {"admin"})
        for name, roles in (("user-a", {"analyst"}), ("user-b", {"analyst"}), ("approver-1", {"approver"})):
            uid = create_user(conn, name, "testpass0001", roles)
            h[name] = {"Authorization": f"Bearer {create_session(conn, uid, timedelta(hours=1))}"}
        for src, rows in EXPORTS.items():
            path = imp / f"{src}.csv"
            path.write_text("ts,subj,res,act,eid\n" + "".join(
                f"{(T0 + d * DAY + timedelta(hours=hr)).isoformat()},{u},{r},act-1,ev-{i}\n"
                for i, (d, hr, u, r) in enumerate(rows)))
            options = {"path": str(path), "definition": "def-2" if src == "src-3" else "def-1",
                       "subject_identity": "directory" if src == "src-d" else "direct"}
            if src == "src-d":
                options["identity_namespace"] = "ns-1"
            save_source(conn, SourceConfig(id=src, kind="file_export", name=f"source-{src}", read_only=True,
                                           options=options))
    e = type("Env", (), {})()
    e.c, e.app, e.s, e.h, e.spy = TestClient(app), app, s, h, spy
    e.case = e.c.post(f"{API}/cases", json={"title": "case-1"}, headers=h["user-a"]).json()["case_id"]
    e.scope = scope(e, list(EXPORTS))
    e.keys = 0
    return e


def scope(e, sources, interval=None, case=None):
    body = {"subject_ids": SUBJECTS, "source_ids": sources, "interval": interval or iv(0, 3),
            "purpose": "purpose-a", "valid_until": (datetime.now(UTC) + DAY).isoformat()}
    r = e.c.post(f"{API}/cases/{case or e.case}/scopes", json=body, headers=e.h["user-a"])
    sid = r.json()["scope_id"]
    assert e.c.post(f"{API}/cases/{case or e.case}/scopes/{sid}/approve", headers=e.h["approver-1"]).status_code == 200
    return sid


def run(e, mode, sources, budgets=None, interval=None, case=None, scope_id=None, subjects=SUBJECTS):
    """Launch one planned run through a selection and process it with a real worker."""
    e.keys += 1
    sel = e.c.post(f"{API}/cases/{case or e.case}/selections", json={"method": "pasted", "text": " ".join(subjects)},
                   headers=e.h["user-a"]).json()
    body = {"scope_id": scope_id or e.scope, "source_ids": sources, "interval": interval or iv(0, 3),
            "reason": "reason-a", "analysis_mode": mode, "budgets": budgets or {}}
    r = e.c.post(f"{API}/selections/{sel['selection_id']}/launch", json=body,
                 headers={**e.h["user-a"], "Idempotency-Key": f"k-{e.keys}"})
    assert r.status_code == 201, r.json()
    job = r.json()["job_id"]
    w = Worker(e.s, e.app.state.db, e.app.state.runners)
    assert w.startup() and w.run_once() == job
    w.release()
    return job


def recon(e, job, user="user-a"):
    r = e.c.get(f"{API}/investigations/{job}/reconciliation", headers=e.h[user])
    assert r.status_code == 200, r.json()
    return r.json()


def compare(e, a, b, user="user-a", **params):
    return e.c.get(f"{API}/reconciliation/compare", params={"a": a, "b": b, **params}, headers=e.h[user])


def days(p) -> tuple[str, str]:
    return p["start"][:10], p["end"][:10]


# Identical windows -------------------------------------------------------------------------------------------

def test_aggregate_first_and_detailed_runs_agree_on_identical_windows(env):
    e = env
    survey = run(e, "survey", ["src-1", "src-2"])
    detailed = run(e, "exhaustive", ["src-1", "src-2"])
    r = compare(e, survey, detailed)
    assert r.status_code == 200, r.json()
    c = r.json()
    assert (c["a"]["analysis_mode"], c["b"]["analysis_mode"]) == ("survey", "exhaustive")
    assert (c["compared"], c["matched"], c["differences_total"], c["by_cause"]) == (12, 12, 0, {})
    assert {s["source_id"]: (s["events_a"], s["events_b"]) for s in c["sources"]} == {"src-1": (6, 6), "src-2": (2, 2)}
    assert c["omitted_periods_a"] == c["omitted_periods_b"] == []

    a, b = recon(e, survey), recon(e, detailed)
    assert [(s["source_id"], s["examined"], s["examined_by_aggregate"], s["omitted"]) for s in a["sources"]] == [
        ("src-1", 6, 6, 0), ("src-2", 6, 6, 0)]
    assert [(s["examined"], s["examined_by_aggregate"]) for s in b["sources"]] == [(6, 0), (6, 0)]
    assert a["overlaps"] == {"subject_days_multi_source": 6, "by_sources": {"src-1+src-2": 6}}
    assert (a["omitted_subject_days"], a["complete_gap_subject_days"], a["needs_acknowledgement"]) == (0, 0, False)
    assert a["unresolved_identities"]["state"] == "not_applicable" and a["unresolved_identities"]["total"] == 0
    # inside the detailed run every window's aggregate count equals its detailed scan
    assert b["aggregate_vs_detailed_compared"] == 6 and b["aggregate_vs_detailed"] == []


# Budget ------------------------------------------------------------------------------------------------------

def test_budget_stopped_days_are_classified_budget_and_listed_as_omitted(env):
    e = env
    survey = run(e, "survey", ["src-1", "src-2"])
    # per source: snapshot + aggregate per day while planning (6), then one page per detailed day: 7 = one day
    stopped = run(e, "exhaustive", ["src-1", "src-2"], budgets={"max_queries_per_source": 7})
    c = compare(e, survey, stopped).json()
    assert c["b"]["state"] == "partial"
    assert c["by_cause"] == {"budget": 8} and c["by_kind"] == {"omitted_in_b": 8} and c["matched"] == 4
    assert {(d["source_id"], d["subject_ref"], d["start"][:10], d["b"]["code"]) for d in c["differences"]} == {
        (src, s, day, "queries") for src in ("src-1", "src-2") for s in SUBJECTS for day in ("2026-01-02", "2026-01-03")}

    r = recon(e, stopped)
    assert r["needs_acknowledgement"] is True and r["omitted_subject_days"] == 8
    assert r["complete_gap_subject_days"] == 4
    periods = [(p["source_id"], days(p), p["cause"], p["code"], p["subject_refs"]) for p in r["omitted_periods"]]
    assert periods == [
        ("src-1", ("2026-01-02", "2026-01-04"), "budget", "queries", SUBJECTS),
        ("src-2", ("2026-01-02", "2026-01-04"), "budget", "queries", SUBJECTS),
        (None, ("2026-01-02", "2026-01-04"), "budget", None, SUBJECTS)]
    assert r["omitted_periods"][2]["causes_by_source"] == {"src-1": "budget", "src-2": "budget"}
    src1 = r["sources"][0]
    assert (src1["queries_spent"], src1["queries_limit"], src1["omitted_by_cause"]) == (7, 7, {"budget": 4})

    # a revised budget and a resume close the gaps; the stale gap records are ignored once the days are committed
    r = e.c.patch(f"{API}/investigations/{stopped}/budgets", json={"budgets": {"max_queries_per_source": 100},
                                                                    "reason": "reason-b", "expected_revision": 0},
                  headers=e.h["user-a"])
    assert r.status_code == 200, r.json()
    assert e.c.post(f"{API}/investigations/{stopped}/resume", headers=e.h["user-a"]).status_code == 200
    w = Worker(e.s, e.app.state.db, e.app.state.runners)
    assert w.startup() and w.run_once() == stopped
    c = compare(e, survey, stopped).json()
    assert (c["b"]["state"], c["matched"], c["by_cause"]) == ("complete", 12, {})
    assert recon(e, stopped)["needs_acknowledgement"] is False


# Missing fields ----------------------------------------------------------------------------------------------

def test_rows_rejected_for_missing_fields_are_classified_missing_fields(env):
    """Rejections are attributed to their UTC day (the rejected row's timestamp parsed): only day 2 is affected."""
    e = env
    survey = run(e, "survey", ["src-3"])
    detailed = run(e, "exhaustive", ["src-3"])
    c = compare(e, survey, detailed).json()
    assert c["by_cause"] == {"missing_fields": 2} and c["matched"] == 4
    assert {d["b"]["code"] for d in c["differences"]} == {"source_rejected_rows"}
    assert {d["start"][:10] for d in c["differences"]} == {"2026-01-02"}
    r = recon(e, detailed)
    assert r["sources"][0]["rows_rejected"] == 1 and r["sources"][0]["omitted_by_cause"] == {"missing_fields": 2}
    # the same windows' aggregate counts against their detailed scans, inside the detailed run
    assert r["aggregate_vs_detailed_compared"] == 3
    assert sorted((d["cause"], d["detailed_complete"]) for d in r["aggregate_vs_detailed"]) == [
        ("missing_fields", False)]
    assert [(p["source_id"], days(p), p["cause"]) for p in r["omitted_periods"]] == [
        ("src-3", ("2026-01-02", "2026-01-03"), "missing_fields")]


# Source failure ----------------------------------------------------------------------------------------------

class FailOnDay:
    def __init__(self, adapter, day):
        self._a, self.day = adapter, day

    def __getattr__(self, name):
        return getattr(self._a, name)

    def stream_pages(self, request):
        if request.interval.start.date() == self.day:
            raise ConnectionError("down")
        return self._a.stream_pages(request)


def test_failed_windows_are_recorded_and_classified_source_failure(env):
    e = env
    survey = run(e, "survey", ["src-1"])
    e.spy.wrap = lambda src, a: FailOnDay(a, (T0 + DAY).date())
    failed = run(e, "exhaustive", ["src-1"])
    c = compare(e, survey, failed).json()
    assert c["by_cause"] == {"source_failure": 2}
    assert {(d["start"][:10], d["b"]["code"]) for d in c["differences"]} == {("2026-01-02", "ConnectionError")}


# Identities --------------------------------------------------------------------------------------------------

def _alias(subject, alias):
    return AliasRecord(subject_id=subject, alias=alias, namespace="ns-1", effective_from=T0 - 30 * DAY,
                       authority="auth-1")


def test_unresolved_identities_are_counted_by_reason(env):
    e = env
    # subj-a resolves; subj-b's only alias is also held by another subject: shared, never queried
    e.app.state.identity_directory = lambda: Directory([_alias("subj-a", "alias-1"), _alias("subj-b", "alias-2"),
                                                        _alias("subj-x", "alias-2")])
    job = run(e, "survey", ["src-d"])
    r = recon(e, job)
    u = r["unresolved_identities"]
    assert (u["state"], u["total"], u["subjects_affected"]) == ("available", 2, 1)
    assert u["by_reason"] == {"alias_unresolved": 1, "shared_account": 1}
    assert u["sources"][0]["resolution"] == "directory"
    # the run refused the partly resolved source before any query: every day omitted for attribution
    assert r["state"] == "failed" and r["needs_acknowledgement"] is True
    assert r["sources"][0]["omitted_by_cause"] == {"attribution": 6}

    e.app.state.identity_directory = None
    u = recon(e, job)["unresolved_identities"]
    assert (u["state"], u["total"], u["sources"][0]["reason"]) == ("unknown", None, "directory_unavailable")


# Refusals ----------------------------------------------------------------------------------------------------

def test_mismatched_scopes_and_other_cases_are_refused(env):
    e = env
    a = run(e, "survey", ["src-1"])
    b = run(e, "exhaustive", ["src-1", "src-2"])
    r = compare(e, a, b)
    assert (r.status_code, r.json()["code"]) == (409, "scope_mismatch")
    assert r.json()["detail"]["differences"] == [{"field": "source_ids", "a": ["src-1"], "b": ["src-1", "src-2"]}]
    shorter = run(e, "exhaustive", ["src-1"], interval=iv(0, 2))
    r = compare(e, a, shorter)
    assert r.json()["code"] == "scope_mismatch" and [d["field"] for d in r.json()["detail"]["differences"]] == [
        "interval"]
    one = run(e, "exhaustive", ["src-1"], subjects=["subj-a"])
    assert compare(e, a, one).json()["detail"]["differences"] == [{"field": "subject_ids", "only_in_a": 1,
                                                                   "only_in_b": 0}]
    assert compare(e, a, a).json()["code"] == "same_run"

    other = e.c.post(f"{API}/cases", json={"title": "case-2"}, headers=e.h["user-a"]).json()["case_id"]
    elsewhere = run(e, "exhaustive", ["src-1"], case=other, scope_id=scope(e, ["src-1"], case=other))
    assert compare(e, a, elsewhere).json()["code"] == "different_cases"
    # non-members see neither endpoint
    assert compare(e, a, b, user="user-b").status_code == 404
    assert e.c.get(f"{API}/investigations/{a}/reconciliation", headers=e.h["user-b"]).status_code == 404


def test_expired_run_data_is_reported_not_reconstructed(env):
    e = env
    a = run(e, "survey", ["src-1"])
    b = run(e, "exhaustive", ["src-1"])
    with e.app.state.db.transaction() as conn:
        conn.execute("DELETE FROM checkpoints WHERE job_id = ?", (b,))  # retention purge
    r = recon(e, b)
    assert (r["coverage_state"], r["omitted_subject_days"], r["needs_acknowledgement"]) == ("expired", None, True)
    assert compare(e, a, b).json()["code"] == "run_data_expired"


# Report sign-off ---------------------------------------------------------------------------------------------

def _sign(e, job, sha, **body):
    return e.c.post(f"{API}/cases/{e.case}/reports", json={"job_id": job, "statement": "statement-1",
                                                          "content_sha256": sha, **body}, headers=e.h["user-a"])


def test_report_shows_reconciliation_and_sign_off_requires_acknowledging_it(env):
    e = env
    stopped = run(e, "exhaustive", ["src-1", "src-2"], budgets={"max_queries_per_source": 7})
    d = e.c.get(f"{API}/cases/{e.case}/report", params={"job_id": stopped}, headers=e.h["user-a"]).json()
    rec = d["model"]["runs"][0]["reconciliation"]
    assert rec["state"] == "available" and rec["needs_acknowledgement"] is True
    assert (rec["omitted_subject_days"], rec["complete_gap_subject_days"]) == (8, 4)
    assert [(p["source_id"], p["cause"], p["subjects"]) for p in rec["omitted_periods"]] == [
        ("src-1", "budget", 2), ("src-2", "budget", 2), (None, "budget", 2)]
    assert rec["unresolved_state"] == "not_applicable" and rec["unresolved_identities"] == 0

    r = _sign(e, stopped, d["content_sha256"])
    assert (r.status_code, r.json()["code"], r.json()["detail"]["job_ids"]) == (
        409, "reconciliation_unacknowledged", [stopped])
    r = _sign(e, stopped, d["content_sha256"], reconciliation_acknowledged=True)
    assert r.status_code == 201, r.json()
    assert r.json()["model"]["sign_off"]["reconciliation_acknowledged"] is True

    clean = run(e, "survey", ["src-1", "src-2"])
    d = e.c.get(f"{API}/cases/{e.case}/report", params={"job_id": clean}, headers=e.h["user-a"]).json()
    assert d["model"]["runs"][0]["reconciliation"]["needs_acknowledgement"] is False
    r = _sign(e, clean, d["content_sha256"])
    assert r.status_code == 201 and r.json()["model"]["sign_off"]["reconciliation_acknowledged"] is False


def test_outside_export_period_is_classified_retention():
    from argus.evaluation.reconcile import cause_of

    assert cause_of("absent", "outside_export_period") == "retention"
    assert cause_of("absent", "before_retention") == "retention"
