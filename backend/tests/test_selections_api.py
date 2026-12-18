"""05B API: selections per case, templates, existing-case reuse, scope request and one idempotent multi-subject
launch, and authenticated external alerts as draft selections. Structural fixtures only (opaque tokens, a few
inline rows)."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from argus.app import create_app
from argus.auth import create_session, create_user
from argus.db import SourceConfig, save_source
from argus.pipeline.planner import KIND as PLANNED
from argus.settings import Settings
from argus.worker import Worker

T0 = datetime(2026, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)
API = "/api/v1"
DEFINITION = {
    "format": {"kind": "csv", "encoding": "utf-8", "delimiter": ",", "quotechar": '"'},
    "mapping": {"id": "map-1", "version": "1", "approved": True, "approved_by": "reviewer-1", "timestamp_field": "ts",
                "subject_field": "subj", "fields": {"resource": "res", "action": "act", "source_event_id": "eid"},
                "timestamp_formats": ["iso8601"], "timestamps_carry_offset": True, "precision": "second"},
    "bounds": {"max_file_bytes": 10_000, "max_rows": 100, "max_record_bytes": 200, "max_field_chars": 60,
               "max_fields": 10, "max_page_size": 50},
}
ROSTER = [("subj-a", "2020-01-01", ""), ("subj-b", "2020-01-01", ""), ("subj-c", "2020-01-01", ""),
          ("subj-d", "", "")]
TOKEN = "token-value-0001"


def iv(start_day: int, days: int) -> dict:
    return {"start": (T0 + start_day * DAY).isoformat(), "end": (T0 + (start_day + days) * DAY).isoformat()}


@pytest.fixture
def env(tmp_path):
    imp = tmp_path / "imports"
    imp.mkdir()
    (imp / "export.csv").write_text("ts,subj,res,act,eid\n" + "".join(
        f"{(T0 + d * DAY).isoformat()},{s},res-1,act-1,ev-{d}-{s}\n" for d in range(2) for s in ("subj-a", "subj-b",
                                                                                                 "subj-x")))
    (imp / "roster.csv").write_text("sid,start,end\n" + "".join(f"{a},{b},{c}\n" for a, b, c in ROSTER))
    cfg = tmp_path / "config"
    (cfg / "sources").mkdir(parents=True)
    (cfg / "rosters").mkdir()
    (cfg / "sources" / "def-1.json").write_text(json.dumps(DEFINITION))
    (cfg / "rosters" / "roster-1.json").write_text(json.dumps({
        "id": "roster-1", "version": "1", "approved": True, "approved_by": "approval-1", "authority": "authority-1",
        "path": str(imp / "roster.csv"), "subject_field": "sid", "tenure_start_field": "start",
        "tenure_end_field": "end", "attributes": {}, "date_format": "%Y-%m-%d", "max_bytes": 10_000,
        "max_rows": 100}))
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    (secrets_dir / "ext-1-token").write_text(TOKEN + "\n")
    s = Settings(state_dir=tmp_path / "state", scratch_dir=tmp_path / "scratch", config_dir=cfg,
                 secrets_dir=secrets_dir, import_dir=imp, worker_in_process=False,
                 enabled_modules=frozenset({"file_export"}), scratch_quota_bytes=1_000_000,
                 scratch_total_bytes=10_000_000, pipeline_memory_bytes=50_000_000, pipeline_batch_rows=50)
    app = create_app(s)
    h = {}
    with app.state.db.transaction() as conn:
        create_user(conn, "admin-1", "testpass0001", {"admin"})
        for name, roles in (("user-a", {"analyst"}), ("user-b", {"analyst"}), ("approver-1", {"approver"})):
            uid = create_user(conn, name, "testpass0001", roles)
            h[name] = {"Authorization": f"Bearer {create_session(conn, uid, timedelta(hours=1))}"}
        save_source(conn, SourceConfig(id="src-1", kind="file_export", name="source-1", read_only=True, options={
            "path": str(imp / "export.csv"), "definition": "def-1", "subject_identity": "direct"}))
    c = TestClient(app)
    e = type("Env", (), {})()
    e.c, e.app, e.s, e.h = c, app, s, h
    e.case = c.post(f"{API}/cases", json={"title": "case-1"}, headers=h["user-a"]).json()["case_id"]
    return e


def select(e, case=None, user="user-a", **body):
    return e.c.post(f"{API}/cases/{case or e.case}/selections", json=body, headers=e.h[user])


def scope(e, subjects, case=None):
    body = {"subject_ids": subjects, "source_ids": ["src-1"], "interval": iv(0, 2), "purpose": "purpose-a",
            "valid_until": (datetime.now(UTC) + DAY).isoformat()}
    sid = e.c.post(f"{API}/cases/{case or e.case}/scopes", json=body, headers=e.h["user-a"]).json()["scope_id"]
    assert e.c.post(f"{API}/cases/{case or e.case}/scopes/{sid}/approve", headers=e.h["approver-1"]).status_code == 200
    return sid


def count(e, table) -> int:
    with e.app.state.db.transaction() as conn:
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


# --- selections ---------------------------------------------------------------------------------------------

def test_pasted_selection_records_counts_and_scope_exclusions(env):
    e = env
    sid = scope(e, ["subj-a", "subj-b"])
    r = select(e, method="pasted", text="subj-a, subj-b subj-a\nsubj-z", scope_id=sid)
    assert r.status_code == 201, r.json()
    sel = r.json()
    assert (sel["raw_count"], sel["unique_count"], sel["duplicates_removed"]) == (4, 3, 1)
    assert sel["subject_ids"] == ["subj-a", "subj-b"] and sel["status"] == "draft"
    assert sel["exclusions"] == [{"reason": "not_in_scope", "count": 1, "subject_ids": ["subj-z"], "rows": []}]
    assert e.c.get(f"{API}/selections/{sel['selection_id']}", headers=e.h["user-b"]).status_code == 404
    listed = e.c.get(f"{API}/cases/{e.case}/selections", headers=e.h["user-a"]).json()
    assert [s["selection_id"] for s in listed] == [sel["selection_id"]]
    assert count(e, "jobs") == 0  # a selection creates no work


def test_csv_selection_reports_malformed_rows_and_roster_tenure(env):
    r = select(env, method="csv", text="sid,x\nsubj-a,1\nsubj-d,2\nbroken\nsubj-q,3\n", csv_column="sid",
               roster_id="roster-1", as_of="2026-01-01")
    assert r.status_code == 201, r.json()
    sel = r.json()
    reasons = {x["reason"]: x for x in sel["exclusions"]}
    assert sel["subject_ids"] == ["subj-a"]
    assert reasons["malformed_row"]["rows"] == [4]
    assert reasons["unknown_tenure"]["subject_ids"] == ["subj-d"]
    assert reasons["unresolved_identity"]["subject_ids"] == ["subj-q"]
    assert sel["roster"]["id"] == "roster-1"


def test_random_sample_via_template_is_reproducible_with_the_seed(env):
    e = env
    t = e.c.post(f"{API}/selection-templates", json={"name": "tpl-1", "method": "random_sample",
                                                       "random": {"roster_id": "roster-1", "sample_size": 2}},
                 headers=e.h["user-a"])
    assert t.status_code == 201, t.json()
    tid = t.json()["template_id"]
    a = select(e, method="template", template_id=tid, as_of="2026-01-01", seed=11).json()
    b = select(e, method="template", template_id=tid, as_of="2026-01-01", seed=11).json()
    assert a["subject_ids"] == b["subject_ids"] and len(set(a["subject_ids"])) == 2
    assert (a["method"], a["template_id"], a["seed"], a["shortage"], a["eligible_count"]) == ("template", tid, 11, 0, 3)
    assert {x["reason"]: x["subject_ids"] for x in a["exclusions"]} == {"unknown_tenure": ["subj-d"]}
    assert select(e, method="template", template_id=tid, as_of="2026-01-01", sample_size=3).status_code == 422
    short = select(e, method="random_sample", roster_id="roster-1", as_of="2026-01-01", sample_size=5).json()
    assert short["shortage"] == 2 and len(short["subject_ids"]) == 3 and short["seed"] is not None


def test_list_templates_are_case_bound(env):
    e = env
    t = e.c.post(f"{API}/selection-templates", json={"name": "tpl-2", "method": "pasted", "case_id": e.case,
                                                       "subject_ids": ["subj-b", "subj-a", "subj-a"]},
                 headers=e.h["user-a"]).json()
    assert t["params"] == {"subject_ids": ["subj-a", "subj-b"]}
    assert select(e, method="template", template_id=t["template_id"]).json()["subject_ids"] == ["subj-a", "subj-b"]
    assert e.c.get(f"{API}/selection-templates", headers=e.h["user-b"]).json() == []
    other = e.c.post(f"{API}/cases", json={"title": "case-2"}, headers=e.h["user-b"]).json()["case_id"]
    r = select(e, case=other, user="user-b", method="template", template_id=t["template_id"])
    assert r.status_code == 404


def test_existing_case_reuse_requires_membership(env):
    e = env
    scope(e, ["subj-a", "subj-b"])
    scope(e, ["subj-b", "subj-c"])
    other = e.c.post(f"{API}/cases", json={"title": "case-2"}, headers=e.h["user-b"]).json()["case_id"]
    r = select(e, case=other, user="user-b", method="existing_case", source_case_id=e.case)
    assert r.status_code == 404  # not a member of the source case
    mine = e.c.post(f"{API}/cases", json={"title": "case-3"}, headers=e.h["user-a"]).json()["case_id"]
    sel = select(e, case=mine, method="existing_case", source_case_id=e.case).json()
    assert sel["subject_ids"] == ["subj-a", "subj-b", "subj-c"] and sel["duplicates_removed"] == 1
    assert len(sel["source_scope_ids"]) == 2


# --- scope and launch ---------------------------------------------------------------------------------------

def test_selection_scope_approval_and_idempotent_planned_launch(env):
    e = env
    sel = select(e, method="pasted", text="subj-a subj-b subj-a").json()
    r = e.c.post(f"{API}/selections/{sel['selection_id']}/scope",
                 json={"source_ids": ["src-1"], "interval": iv(0, 2), "purpose": "purpose-a",
                       "valid_until": (datetime.now(UTC) + DAY).isoformat()}, headers=e.h["user-a"])
    assert r.status_code == 201 and r.json()["subject_ids"] == ["subj-a", "subj-b"]
    scope_id = r.json()["scope_id"]
    body = {"source_ids": ["src-1"], "interval": iv(0, 2), "reason": "reason-a"}
    url = f"{API}/selections/{sel['selection_id']}/launch"
    pending = e.c.post(url, json=body, headers={**e.h["user-a"], "Idempotency-Key": "k-1"})
    assert (pending.status_code, pending.json()["code"]) == (403, "scope_not_approved")
    assert e.c.post(f"{API}/cases/{e.case}/scopes/{scope_id}/approve", headers=e.h["approver-1"]).status_code == 200
    first = e.c.post(url, json=body, headers={**e.h["user-a"], "Idempotency-Key": "k-1"})
    assert first.status_code == 201, first.json()
    inv = first.json()
    assert inv["kind"] == PLANNED and inv["plan"]["subject_ids"] == ["subj-a", "subj-b"]
    assert inv["state"] == "queued" and inv["plan"]["scope_ref"] == scope_id
    again = e.c.post(url, json=body, headers={**e.h["user-a"], "Idempotency-Key": "k-1"})
    assert again.status_code == 200 and again.json()["job_id"] == inv["job_id"]
    other = e.c.post(url, json=body, headers={**e.h["user-a"], "Idempotency-Key": "k-2"})
    assert (other.status_code, other.json()["code"]) == (409, "selection_launched")
    assert count(e, "jobs") == 1
    got = e.c.get(f"{API}/selections/{sel['selection_id']}", headers=e.h["user-a"]).json()
    assert got["status"] == "launched" and got["job_id"] == inv["job_id"]

    w = Worker(e.s, e.app.state.db, e.app.state.runners)
    assert w.startup() and w.run_once() == inv["job_id"]
    p = e.c.get(f"{API}/investigations/{inv['job_id']}/progress", headers=e.h["user-a"]).json()
    assert p["state"] == "complete", p


def test_launch_outside_the_scope_is_refused_before_any_job(env):
    e = env
    sid = scope(e, ["subj-a"])
    sel = select(e, method="pasted", text="subj-a subj-b").json()
    r = e.c.post(f"{API}/selections/{sel['selection_id']}/launch",
                 json={"scope_id": sid, "source_ids": ["src-1"], "interval": iv(0, 2), "reason": "reason-a"},
                 headers={**e.h["user-a"], "Idempotency-Key": "k-1"})
    assert (r.status_code, r.json()["code"]) == (403, "subject_out_of_scope") and count(e, "jobs") == 0


def test_selection_estimate_is_read_only_per_source_inside_the_scope(env):
    """21B: a multi-subject launch is estimated first, like a single-subject one. Read-only: no job is created."""
    e = env
    sid = scope(e, ["subj-a", "subj-b"])
    sel = select(e, method="pasted", text="subj-a subj-b", scope_id=sid).json()
    url = f"{API}/selections/{sel['selection_id']}/estimate"
    body = {"scope_id": sid, "source_ids": ["src-1"], "interval": iv(0, 2), "budgets": {"max_tokens": 10}}
    r = e.c.post(url, json=body, headers=e.h["user-a"])
    assert r.status_code == 200, r.json()
    (est,) = r.json()["sources"]
    assert est["source_id"] == "src-1" and est["windows"] == 2 and est["rows"] == 4
    assert r.json()["windows"] == 2 and count(e, "jobs") == 0
    wide = e.c.post(url, json={**body, "interval": iv(0, 5)}, headers=e.h["user-a"])
    assert wide.status_code == 403 and count(e, "jobs") == 0
    other = e.c.post(url, json=body, headers=e.h["user-b"])
    assert other.status_code == 404  # not a member of the case


# --- external alerts ----------------------------------------------------------------------------------------

def configure_external(e, case=None):
    (e.s.config_dir / "external_alerts.json").write_text(json.dumps({"integrations": {
        "ext-1": {"token_secret": "ext-1-token", "case_id": case or e.case, "max_subjects": 5}}}))


def trigger(e, body, token=TOKEN, integration="ext-1"):
    return e.c.post(f"{API}/selections/external", json=body,
                    headers={"X-Argus-Integration": integration, "X-Argus-Token": token})


ALERT = {"alert_id": "alert-1", "subject_ids": ["subj-a", "subj-a", "subj-b"]}


def test_external_trigger_requires_the_integration_token(env):
    e = env
    assert trigger(e, ALERT).status_code == 401  # no integration configured
    configure_external(e)
    for token, integration in (("wrong", "ext-1"), (TOKEN, "ext-2"), ("", "ext-1")):
        r = trigger(e, ALERT, token, integration)
        assert (r.status_code, r.json()["code"]) == (401, "external_auth_failed")
    r = e.c.post(f"{API}/selections/external", json=ALERT)
    assert r.status_code == 401 and count(e, "selections") == 0


def test_repeated_external_alert_creates_no_duplicate_work_and_never_launches(env):
    e = env
    configure_external(e)
    untrusted = {**ALERT, "case_id": "case-other", "launch": True, "scope_id": "scope-x", "method": "pasted",
                 "note": "free text", "time_hint": iv(0, 1)}
    r = trigger(e, untrusted)
    assert r.status_code == 201, r.json()
    receipt = r.json()
    assert receipt["status"] == "draft" and receipt["duplicate"] is False
    again = trigger(e, {**ALERT, "subject_ids": ["subj-c"]})
    assert again.status_code == 200 and again.json() == {**receipt, "duplicate": True}
    assert count(e, "selections") == 1 and count(e, "jobs") == 0 and count(e, "scopes") == 0
    sel = e.c.get(f"{API}/selections/{receipt['selection_id']}", headers=e.h["user-a"]).json()
    assert sel["case_id"] == e.case and sel["origin"] == "external" and sel["method"] == "external_alert"
    assert sel["subject_ids"] == ["subj-a", "subj-b"] and sel["duplicates_removed"] == 1
    assert sel["external"]["alert_id"] == "alert-1" and sel["external"]["time_hint"]["start"].startswith("2026-01-01")
    with e.app.state.db.transaction() as conn:
        stored = conn.execute("SELECT record_json FROM selections").fetchone()[0]
    assert "free text" not in stored and "case-other" not in stored and "scope-x" not in stored


def test_external_payload_bounds(env):
    e = env
    configure_external(e)
    too_many = {"alert_id": "alert-2", "subject_ids": [f"subj-{i}" for i in range(6)]}
    assert trigger(e, too_many).json()["code"] == "too_many_subjects"
    assert trigger(e, {"alert_id": "bad id", "subject_ids": ["subj-a"]}).status_code == 422
    big = {"alert_id": "alert-3", "subject_ids": ["subj-a"], "pad": "x" * 70_000}
    assert trigger(e, big).status_code == 413
    assert count(e, "selections") == 0
