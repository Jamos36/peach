"""15A manual alerts: author and reason kept, test-mode local drafts with no publisher call, the production gate in
API and service, grouped queue expanding to evidence, assignees, review transitions, notes, bulk actions with
partial failures, case scope and the discovery boundary. Structural fixtures only (opaque tokens, inline rows)."""

import ast
from pathlib import Path

import pytest
from test_discovery_api import ANALYTICS, API, DAY, TOKEN, at, dev, make_env

import argus
from argus import alerts
from argus.alerts.publish import PublicationRefused
from argus.analytics.store import store
from argus.auth import create_session, create_user
from argus.cases import add_member
from argus.contracts import EventRef, Interval, RunPlan
from argus.settings import Settings

MODULES = frozenset({"file_export", "analytics", "discovery", "inference", "alerts"})
REF2 = {"source_id": "src-1", "raw_locator": "row:2"}
REF3 = {"source_id": "src-1", "raw_locator": "row:3"}


class Spy:
    def __init__(self):
        self.calls = []

    def publish(self, alert):
        self.calls.append(alert)


@pytest.fixture
def env(tmp_path):
    e = make_env(tmp_path, MODULES)
    e.spy = Spy()
    e.app.state.alert_publisher = e.spy
    with e.db.transaction() as conn:
        for name, roles, member in (("rev-1", {"alert_reviewer"}, True), ("rev-2", {"alert_reviewer"}, False),
                                    ("ana-rev", {"analyst", "alert_reviewer"}, True)):
            uid = create_user(conn, name, "testpass0001", roles)
            e.h[name] = {"Authorization": f"Bearer {create_session(conn, uid, DAY)}"}
            setattr(e, name.replace("-", "_"), uid)
            if member:
                add_member(conn, e.case, uid)
    return e


def raise_alert(e, user="user-a", **kw):
    body = {"job_id": e.job, "evidence": [REF2], "reason": "reason-1",
            "period": {"start": at(3).isoformat(), "end": at(4).isoformat()}, **kw}
    return e.c.post(f"{API}/alerts", json=body, headers=e.h[user])


def make_production_ready(e):
    """Owner-authorized deployment and a non-test run."""
    e.app.state.settings = e.app.state.settings.model_copy(update={"alerts_production_enabled": True})
    with e.db.transaction() as conn:
        plan = RunPlan.model_validate_json(conn.execute("SELECT plan_json FROM jobs WHERE id = ?",
                                                        (e.job,)).fetchone()[0])
        live = RunPlan.model_validate({**plan.model_dump(exclude={"config_hash"}), "test": False})
        conn.execute("UPDATE jobs SET plan_json = ? WHERE id = ?", (live.model_dump_json(), e.job))


def counts(e) -> dict[str, int]:
    with e.db.transaction() as conn:
        return {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("alerts", "cases")}


# Creation ----------------------------------------------------------------------------------------------------

def test_manual_alert_preserves_author_and_reason_as_a_local_test_draft(env):
    before = counts(env)
    r = raise_alert(env)
    assert r.status_code == 201, r.json()
    a = r.json()
    assert a["author_name"] == "user-a" and a["reason"] == "reason-1" and a["origin"] == "manual"
    assert a["rule_ref"] is None and a["mode"] == "test" and a["status"] == "draft"
    assert a["case_id"] == env.case and a["subject_ref"] == "subj-a" and a["day"] == "2026-01-04"
    assert a["evidence"] == [{**REF2, "source_event_id": None}]
    assert env.spy.calls == []  # no external effect
    after = counts(env)
    assert after == {"alerts": before["alerts"] + 1, "cases": before["cases"]}  # no case created
    with env.db.transaction() as conn:
        assert conn.execute("SELECT outcome FROM audit WHERE action = 'alert.create'").fetchone()[0] == "test_draft"
    assert env.c.get(f"{API}/alerts/{a['alert_id']}", headers=env.h["user-a"]).json() == a


def test_reason_is_required(env):
    for reason in ("", "   "):
        r = raise_alert(env, reason=reason)
        assert r.status_code == 422
    r = env.c.post(f"{API}/alerts", json={"job_id": env.job, "evidence": [REF2]}, headers=env.h["user-a"])
    assert r.status_code == 422 and counts(env)["alerts"] == 0


def test_basis_and_scope_checks(env):
    assert env.c.post(f"{API}/alerts", json={"reason": "r"}, headers=env.h["user-a"]).json()["code"] == \
        "evidence_basis_required"
    assert raise_alert(env, evidence=[]).json()["code"] == "evidence_required"
    assert raise_alert(env, evidence=[{"source_id": "src-9", "raw_locator": "row:2"}]).json()["code"] == \
        "evidence_out_of_scope"
    assert raise_alert(env, subject_ref="subj-b").json()["code"] == "subject_out_of_scope"
    assert raise_alert(env, period={"start": at(-3).isoformat(), "end": at(-1).isoformat()}).json()["code"] == \
        "period_out_of_scope"
    assert raise_alert(env, user="rev-1").status_code == 403  # alert reviewers do not raise alerts
    assert counts(env)["alerts"] == 0
    clipped = raise_alert(env, period={"start": at(-1).isoformat(), "end": at(1).isoformat()}).json()
    assert clipped["period"] == {"start": "2026-01-01T00:00:00Z", "end": "2026-01-02T00:00:00Z"}


def test_production_is_refused_by_default_even_when_requested(env):
    r = raise_alert(env, mode="production")
    assert r.status_code == 403 and r.json()["code"] == "production_publication_disabled"
    assert counts(env)["alerts"] == 0 and env.spy.calls == []
    with env.db.transaction() as conn:
        assert conn.execute("SELECT outcome FROM audit WHERE action = 'alert.create'").fetchone()[0] == \
            "production_publication_disabled"
    assert Settings().alerts_production_enabled is False
    assert env.c.get(f"{API}/alerts/publication", headers=env.h["user-a"]).json() == {"production_enabled": False}


def test_production_needs_setting_non_test_run_and_explicit_choice(env):
    env.app.state.settings = env.app.state.settings.model_copy(update={"alerts_production_enabled": True})
    r = raise_alert(env, mode="production")  # the launched run is a test run
    assert r.status_code == 403 and r.json()["code"] == "production_from_test_run" and env.spy.calls == []
    make_production_ready(env)
    implicit = raise_alert(env).json()  # no explicit choice: still a local draft
    assert implicit["mode"] == "test" and implicit["status"] == "draft" and env.spy.calls == []
    r = raise_alert(env, mode="production")
    assert r.status_code == 201, r.json()
    assert r.json()["mode"] == "production" and r.json()["status"] == "open"
    assert [c.alert_id for c in env.spy.calls] == [r.json()["alert_id"]]


def test_service_layer_gates_production_without_the_api(env):
    kw = {"actor": "user-x", "permissions": frozenset({"alerts.create"}), "case_id": env.case, "job_id": env.job,
          "evidence": (EventRef(**REF2),), "period": Interval(start=at(3), end=at(4)), "subject_ref": None,
          "reason": "reason-1", "mode": "production"}
    with env.db.transaction() as conn:
        with pytest.raises(alerts.AlertError) as off:
            alerts.create_manual(conn, Settings(), env.spy, run_is_test=False, **kw)
        on = Settings(alerts_production_enabled=True)
        with pytest.raises(alerts.AlertError) as test_run:
            alerts.create_manual(conn, on, env.spy, run_is_test=True, **kw)
        with pytest.raises(alerts.AlertError) as no_perm:
            alerts.create_manual(conn, on, env.spy, run_is_test=False, **{**kw, "permissions": frozenset()})
    assert (off.value.code, test_run.value.code, no_perm.value.code) == (
        "production_publication_disabled", "production_from_test_run", "forbidden")
    assert env.spy.calls == []
    # The publish boundary refuses test alerts and a disabled deployment on its own.
    draft = alerts.get(env.db._connect(), raise_alert(env).json()["alert_id"])
    for settings in (Settings(), Settings(alerts_production_enabled=True)):
        with pytest.raises(PublicationRefused):
            alerts.publish(settings, env.spy, draft)
    assert env.spy.calls == []


def test_alert_from_a_finding_takes_its_references_subject_and_period(env):
    store(env.db, env.job, ANALYTICS, (dev(3, 4.0), dev(4, 3.5)))
    cid = env.c.get(f"{API}/investigations/{env.job}/candidates", headers=env.h["user-a"]).json()[
        "candidates"][0]["candidate"]["candidate_id"]
    f = env.c.post(f"{API}/investigations/{env.job}/findings", json={
        "candidate_id": cid, "reason": "reason-f", "evidence": [REF2, REF3]},
        headers={**env.h["user-a"], "Idempotency-Key": "k-1"}).json()["finding"]
    r = env.c.post(f"{API}/alerts", json={"finding_id": f["finding_id"], "reason": "reason-a"},
                   headers=env.h["user-a"])
    assert r.status_code == 201, r.json()
    a = r.json()
    assert (a["finding_id"], a["finding_version"], a["job_id"]) == (f["finding_id"], 1, env.job)
    assert a["period"] == f["period"] and a["subject_ref"] == f["subject_ref"] and len(a["evidence"]) == 2
    assert a["status"] == "draft" and env.spy.calls == []
    subset = env.c.post(f"{API}/alerts", json={"finding_id": f["finding_id"], "reason": "r", "evidence": [REF3]},
                        headers=env.h["user-a"]).json()
    assert [e["raw_locator"] for e in subset["evidence"]] == ["row:3"]
    other = env.c.post(f"{API}/alerts", json={"finding_id": f["finding_id"], "reason": "r",
                                              "evidence": [{"source_id": "src-1", "raw_locator": "row:1"}]},
                       headers=env.h["user-a"])
    assert other.json()["code"] == "evidence_not_in_finding"
    conflict = env.c.post(f"{API}/alerts", json={"finding_id": f["finding_id"], "reason": "r",
                                                 "subject_ref": "subj-a"}, headers=env.h["user-a"])
    assert conflict.json()["code"] == "basis_conflict"


# Queue and evidence ------------------------------------------------------------------------------------------

def test_queue_groups_by_subject_day_and_rule_and_expands_to_evidence(env):
    a1 = raise_alert(env).json()
    a2 = raise_alert(env, evidence=[REF2, REF3], reason="reason-2").json()
    a3 = raise_alert(env, period={"start": at(5).isoformat(), "end": at(6).isoformat()}).json()
    q = env.c.get(f"{API}/alerts", headers=env.h["user-a"]).json()
    assert q["total"] == 3 and q["production_enabled"] is False
    assert [(g["subject_ref"], g["day"], g["rule"], g["count"]) for g in q["groups"]] == [
        ("subj-a", "2026-01-06", "manual", 1), ("subj-a", "2026-01-04", "manual", 2)]
    assert q["groups"][1]["by_status"] == {"draft": 2}
    assert [a["alert_id"] for a in q["groups"][1]["alerts"]] == [a1["alert_id"], a2["alert_id"]]
    assert q["groups"][0]["alerts"][0]["alert_id"] == a3["alert_id"]
    ev = env.c.get(f"{API}/alerts/{a2['alert_id']}/evidence", headers=env.h["rev-1"]).json()
    assert ev["total"] == 2 and {i["status"] for i in ev["items"]} == {"found"}
    assert {i["event"]["resource"] for i in ev["items"]} == {f"{TOKEN}-1", f"{TOKEN}-2"}
    with env.db.transaction() as conn:  # run data expires: the reference stays, the state is explicit
        conn.execute("DELETE FROM checkpoints WHERE job_id = ?", (env.job,))
        assert TOKEN not in str([tuple(r) for r in conn.execute("SELECT * FROM alerts")])
    ev = env.c.get(f"{API}/alerts/{a2['alert_id']}/evidence", headers=env.h["user-a"]).json()
    assert [(i["status"], i["reason"], i["event"]) for i in ev["items"]] == [("expired", "run_data_expired", None)] * 2
    assert [i["ref"]["raw_locator"] for i in ev["items"]] == ["row:2", "row:3"]


def test_queue_filters(env):
    a1 = raise_alert(env).json()
    raise_alert(env)
    env.c.post(f"{API}/alerts/{a1['alert_id']}/assign", json={"assignee": env.rev_1}, headers=env.h["rev-1"])
    env.c.post(f"{API}/alerts/{a1['alert_id']}/status", json={"status": "in_review"}, headers=env.h["rev-1"])
    get = lambda **p: env.c.get(f"{API}/alerts", params=p, headers=env.h["rev-1"]).json()["total"]
    assert get() == 2 and get(status="in_review") == 1 and get(status=["draft", "in_review"]) == 2
    assert get(assignee="me") == 1 and get(assignee="unassigned") == 1 and get(mode="production") == 0
    assert get(subject_ref="subj-b") == 0 and get(case_id=env.case) == 2


# Review ------------------------------------------------------------------------------------------------------

def test_assignee_must_be_a_case_member_with_the_alert_reviewer_role(env):
    aid = raise_alert(env).json()["alert_id"]
    url = f"{API}/alerts/{aid}/assign"
    assert env.c.post(url, json={"assignee": env.rev_1}, headers=env.h["user-a"]).status_code == 403  # analyst
    for who in (env.rev_2, "user-none"):
        r = env.c.post(url, json={"assignee": who}, headers=env.h["rev-1"])
        assert r.status_code == 422 and r.json()["code"] == "assignee_not_reviewer"
    with env.db.transaction() as conn:
        analyst = conn.execute("SELECT id FROM users WHERE username = 'user-a'").fetchone()[0]
    assert env.c.post(url, json={"assignee": analyst}, headers=env.h["rev-1"]).json()["code"] == \
        "assignee_not_reviewer"
    r = env.c.post(url, json={"assignee": env.ana_rev}, headers=env.h["rev-1"])
    assert r.status_code == 200 and r.json()["assignee_name"] == "ana-rev"
    assert env.c.post(url, json={"assignee": None}, headers=env.h["rev-1"]).json()["assignee"] is None
    names = [u["username"] for u in env.c.get(f"{API}/cases/{env.case}/alert-reviewers",
                                              headers=env.h["user-a"]).json()]
    assert names == ["ana-rev", "rev-1"]


def test_status_transitions_and_notes(env):
    aid = raise_alert(env).json()["alert_id"]
    url = f"{API}/alerts/{aid}/status"
    step = lambda s, who="rev-1": env.c.post(url, json={"status": s}, headers=env.h[who])
    assert step("in_review", "user-a").status_code == 403
    assert step("open").json()["code"] == "invalid_transition"  # a test alert never becomes a production alert
    assert step("draft").json()["code"] == "invalid_transition"
    assert step("in_review").json()["status"] == "in_review"
    assert step("in_review").json()["code"] == "invalid_transition"
    closed = step("closed_benign").json()
    assert closed["status"] == "closed_benign" and closed["mode"] == "test"
    assert step("closed_valid").json()["code"] == "invalid_transition"
    assert step("in_review").json()["status"] == "in_review"  # reopened
    assert step("closed_insufficient_evidence").status_code == 200
    n1 = env.c.post(f"{API}/alerts/{aid}/notes", json={"text": "note-1"}, headers=env.h["rev-1"])
    n2 = env.c.post(f"{API}/alerts/{aid}/notes", json={"text": "note-2"}, headers=env.h["user-a"])
    assert n1.status_code == n2.status_code == 201
    notes = n2.json()["notes"]
    assert [(n["author_name"], n["text"]) for n in notes] == [("rev-1", "note-1"), ("user-a", "note-2")]
    assert all(n["created_at"] for n in notes)
    assert env.c.post(f"{API}/alerts/{aid}/notes", json={"text": " "}, headers=env.h["rev-1"]).json()["code"] == \
        "note_required"
    assert env.spy.calls == []
    with env.db.transaction() as conn:
        audited = [tuple(r) for r in conn.execute(
            "SELECT action, outcome FROM audit WHERE object_id = ? ORDER BY id", (aid,))]
    assert audited == [("alert.create", "test_draft"), ("alert.status", "in_review"), ("alert.status", "closed_benign"),
                       ("alert.status", "in_review"), ("alert.status", "closed_insufficient_evidence"),
                       ("alert.note", "added"), ("alert.note", "added")]


def test_bulk_actions_report_partial_failures(env):
    a1, a2 = (raise_alert(env).json()["alert_id"] for _ in range(2))
    env.c.post(f"{API}/alerts/{a2}/status", json={"status": "closed_valid"}, headers=env.h["rev-1"])
    with env.db.transaction() as conn:  # an alert in a case the reviewer is not a member of
        other = conn.execute("SELECT id FROM users WHERE username = 'user-b'").fetchone()[0]
    case_b = env.c.post(f"{API}/cases", json={"title": "case-2"}, headers=env.h["user-b"]).json()["case_id"]
    with env.db.transaction() as conn:
        conn.execute("INSERT INTO alerts (id, case_id, job_id, author, reason, period_start, period_end, "
                     "evidence_json, mode, status, created_at, updated_at) SELECT 'alr-x', ?, job_id, ?, reason, "
                     "period_start, period_end, evidence_json, mode, status, created_at, updated_at FROM alerts "
                     "WHERE id = ?", (case_b, other, a1))
    ids = [a1, a2, "alr-x", "alr-missing"]
    r = env.c.post(f"{API}/alerts/bulk", json={"alert_ids": ids, "action": "status", "status": "in_review"},
                   headers=env.h["rev-1"]).json()
    assert (r["succeeded"], r["failed"]) == (2, 2)
    assert [(i["alert_id"], i["ok"], i["code"]) for i in r["results"]] == [
        (a1, True, None), (a2, True, None), ("alr-x", False, "not_found"), ("alr-missing", False, "not_found")]
    r = env.c.post(f"{API}/alerts/bulk", json={"alert_ids": [a1, a2], "action": "status", "status": "closed_valid"},
                   headers=env.h["rev-1"]).json()
    assert r["succeeded"] == 2
    r = env.c.post(f"{API}/alerts/bulk", json={"alert_ids": [a1, a2], "action": "status", "status": "closed_benign"},
                   headers=env.h["rev-1"]).json()
    assert [i["code"] for i in r["results"]] == ["invalid_transition"] * 2
    r = env.c.post(f"{API}/alerts/bulk", json={"alert_ids": [a1, "alr-x"], "action": "assign",
                                               "assignee": env.rev_1}, headers=env.h["rev-1"]).json()
    assert [(i["ok"], i["code"]) for i in r["results"]] == [(True, None), (False, "not_found")]
    r = env.c.post(f"{API}/alerts/bulk", json={"alert_ids": [a1, a2], "action": "note", "text": "note-b"},
                   headers=env.h["user-a"]).json()
    assert r["succeeded"] == 2
    assert env.c.post(f"{API}/alerts/bulk", json={"alert_ids": [a1], "action": "assign", "assignee": None},
                      headers=env.h["user-a"]).status_code == 403
    assert env.c.post(f"{API}/alerts/bulk", json={"alert_ids": [a1], "action": "note"},
                      headers=env.h["user-a"]).status_code == 422
    with env.db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM audit WHERE object_id = 'alr-x' AND outcome = 'denied'"
                            ).fetchone()[0] == 2


# Scope, cases and boundaries ---------------------------------------------------------------------------------

def test_outside_the_case_is_404_and_case_lists_its_alerts(env):
    aid = raise_alert(env).json()["alert_id"]
    b, rev2 = env.h["user-b"], env.h["rev-2"]
    for r in (env.c.get(f"{API}/alerts/{aid}", headers=b), env.c.get(f"{API}/alerts/{aid}/evidence", headers=b),
              env.c.post(f"{API}/alerts/{aid}/notes", json={"text": "t"}, headers=b),
              env.c.post(f"{API}/alerts/{aid}/status", json={"status": "in_review"}, headers=rev2),
              env.c.post(f"{API}/alerts/{aid}/assign", json={"assignee": None}, headers=rev2),
              env.c.get(f"{API}/cases/{env.case}/alerts", headers=b), raise_alert(env, user="user-b")):
        assert r.status_code == 404, r.request.url
    assert env.c.get(f"{API}/alerts", headers=b).json() == {"total": 0, "production_enabled": False, "groups": []}
    listed = env.c.get(f"{API}/cases/{env.case}/alerts", headers=env.h["rev-1"]).json()
    assert [a["alert_id"] for a in listed] == [aid]


def test_routes_need_the_alerts_module(tmp_path):
    e = make_env(tmp_path)  # alerts not enabled
    r = e.c.get(f"{API}/alerts", headers=e.h["user-a"])
    assert r.status_code == 424 and r.json()["code"] == "capability_unavailable"
    modules = {m["id"]: m for m in e.c.get(f"{API}/modules", headers=e.h["user-a"]).json()["modules"]}
    assert modules["alerts"]["status"] == "disabled"


def test_alerts_module_is_available_when_enabled(env):
    modules = {m["id"]: m for m in env.c.get(f"{API}/modules", headers=env.h["user-a"]).json()["modules"]}
    assert modules["alerts"]["status"] == "available" and modules["alerts"]["provides"] == ["alerts.manual"]


def test_only_the_analyst_route_writes_alerts():
    """Publication policy: no discovery, job or background-review path creates an alert or publishes. The only
    other creation path is the 15C rollout of an activated rule revision (argus.alerts.rollout), wired into the
    job runners after shadow evaluation."""
    src = Path(argus.__file__).parent
    writers, importers = [], []
    for p in src.rglob("*.py"):
        text = p.read_text()
        if "INSERT INTO alerts" in text:
            writers.append(p.relative_to(src).as_posix())
        tree = ast.parse(text)
        names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        names |= {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        if any(m == "argus.alerts" or m.startswith("argus.alerts.") for m in names) or (
                "from argus import alerts" in text):
            importers.append(p.relative_to(src).as_posix())
    assert writers == ["alerts/store.py"]
    assert sorted(importers) == ["api/alerts_routes.py", "app.py", "jobs/runners.py"]
    create_calls = [p.relative_to(src).as_posix() for p in src.rglob("*.py")
                    if "create_manual(" in p.read_text() and p.name != "store.py"]
    assert create_calls == ["api/alerts_routes.py"]
    rule_calls = [p.relative_to(src).as_posix() for p in src.rglob("*.py")
                  if "create_rule_alert(" in p.read_text() and p.name != "store.py"]
    assert rule_calls == ["alerts/rollout.py"]
