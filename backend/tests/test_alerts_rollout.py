"""15C limited rollout: rollout approval on replay, forecast and shadow evidence (never by the author), activation,
per-rule and global ceilings, pause and resume, rollback, suppressed counts without a backlog and one operational
warning per pause. Production stays off by default: every test except the explicit test-only Settings path creates
zero alerts. Structural fixtures only (opaque tokens, inline deviations stored for a tmp job)."""

import sqlite3

import pytest
from test_discovery_api import ANALYTICS, API, DAY, dev, make_env
from test_rules_api import MODULES, Ctx, Spy, create, definition, edit, propose, race, shadow_ready

from argus.alerts.rollout import evaluate_job, with_rollout
from argus.analytics.store import store
from argus.auth import create_session, create_user
from argus.contracts import RunPlan
from argus.rules import rule_check
from argus.rules import shadow as shadow_eval
from argus.settings import Settings
from argus.worker import Outcome, Runner

OFF = Settings()  # the shipped default: production publication disabled, no global ceiling
ON = Settings(alerts_production_enabled=True, alerts_rule_daily_ceiling=10)  # test-only authorization


@pytest.fixture
def env(tmp_path):
    e = make_env(tmp_path, MODULES)
    e.spy = Spy()
    e.app.state.alert_publisher = e.spy
    with e.db.transaction() as conn:
        uid = create_user(conn, "approver-2", "testpass0001", {"approver"})
        e.h["approver-2"] = {"Authorization": f"Bearer {create_session(conn, uid, DAY)}"}
        uid = create_user(conn, "admin-2", "testpass0001", {"admin"})
        e.h["admin-2"] = {"Authorization": f"Bearer {create_session(conn, uid, DAY)}"}
    # with |z| >= 3 and a one-day cooldown: would-be alerts on days 3 and 8, day 4 cooled
    store(e.db, e.job, ANALYTICS, (dev(3, 4.0), dev(4, 3.5), dev(6, 1.0), dev(8, 9.0)))
    return e


def live_run(e):
    """A non-test run (the launched run is a test run)."""
    with e.db.transaction() as conn:
        plan = RunPlan.model_validate_json(conn.execute("SELECT plan_json FROM jobs WHERE id = ?",
                                                        (e.job,)).fetchone()[0])
        live = RunPlan.model_validate({**plan.model_dump(exclude={"config_hash"}), "test": False})
        conn.execute("UPDATE jobs SET plan_json = ? WHERE id = ?", (live.model_dump_json(), e.job))


def shadowed(e, rid=None, body=None):
    """A shadow-approved revision with one evaluated shadow run and a stored replay. Returns (rule_id, replay_id)."""
    rid = rid or shadow_ready(e, body)
    with e.db.transaction() as conn:
        shadow_eval.evaluate_job(conn, e.job, e.app.state.discovery_config)
    rev = max(r["revision"] for r in e.c.get(f"{API}/rules/{rid}", headers=e.h["user-a"]).json())
    r = e.c.post(f"{API}/rules/{rid}/revisions/{rev}/replay", json={"job_ids": [e.job], "min_forecast_days": 1},
                 headers=e.h["user-a"])
    assert r.status_code == 201, r.json()
    return rid, r.json()["replay_id"]


def rollout_approve(e, rid, rep, rev=1, user="approver-2", max_per_day=5, cases=None, **kw):
    h = e.c.get(f"{API}/rules/{rid}/revisions/{rev}", headers=e.h["user-a"]).json()["content_hash"]
    body = {"revision_hash": h, "replay_id": rep,
            "scope": {"case_ids": cases or [e.case], "max_alerts_per_day": max_per_day}, **kw}
    return e.c.post(f"{API}/rules/{rid}/revisions/{rev}/rollout-approval", json=body, headers=e.h[user])


def activate(e, rid, rev=1, user="approver-2", **kw):
    return e.c.post(f"{API}/rollout/rules/{rid}/activate", json={"revision": rev, **kw}, headers=e.h[user])


def active_rule(e, body=None, max_per_day=5, **kw):
    rid, rep = shadowed(e, body=body)
    assert rollout_approve(e, rid, rep, max_per_day=max_per_day).status_code == 201
    r = activate(e, rid, **kw)
    assert r.status_code == 201, r.json()
    return rid


def run(e, settings):
    with e.db.transaction() as conn:
        return evaluate_job(conn, settings, e.spy, e.job, e.app.state.discovery_config)


def outcomes(e, rid) -> dict[str, int]:
    with e.db.transaction() as conn:
        return {r["outcome"]: r["count"] for r in conn.execute(
            "SELECT outcome, sum(count) AS count FROM rule_rollout_days WHERE rule_id = ? GROUP BY outcome", (rid,))}


def n_rows(e, table: str) -> int:
    with e.db.transaction() as conn:
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def activation(e, rid):
    return next(r for r in e.c.get(f"{API}/rollout", headers=e.h["user-a"]).json()["rules"] if r["rule_id"] == rid)


# Rollout approval ------------------------------------------------------------------------------------------------

def test_rollout_approval_needs_evidence_scope_and_an_approver_who_is_not_the_author(env):
    rid = shadow_ready(env)
    h = env.c.get(f"{API}/rules/{rid}/revisions/1", headers=env.h["user-a"]).json()["content_hash"]
    rep = env.c.post(f"{API}/rules/{rid}/revisions/1/replay", json={"job_ids": [env.job], "min_forecast_days": 1},
                     headers=env.h["user-a"]).json()["replay_id"]
    assert rollout_approve(env, rid, rep).json()["code"] == "shadow_results_required"  # no evaluated shadow run yet
    _, rep = shadowed(env, rid)
    assert rollout_approve(env, rid, rep, user="user-a").status_code == 403  # analysts hold no rules.approve
    bad = env.c.post(f"{API}/rules/{rid}/revisions/1/rollout-approval", headers=env.h["approver-2"], json={
        "revision_hash": "sha256:other", "replay_id": rep, "scope": {"case_ids": [env.case], "max_alerts_per_day": 5}})
    assert bad.json()["code"] == "hash_mismatch"
    assert rollout_approve(env, rid, "rpl-none").json()["code"] == "replay_required"
    assert rollout_approve(env, rid, rep, max_per_day=0).status_code == 422  # explicit positive budget
    assert rollout_approve(env, rid, rep, cases=["case-none"]).json()["code"] == "unknown_case"
    assert env.c.post(f"{API}/rules/{rid}/revisions/1/rollout-approval", headers=env.h["approver-2"], json={
        "revision_hash": h, "replay_id": rep, "scope": {"case_ids": [], "max_alerts_per_day": 5}}).status_code == 422
    insufficient = env.c.post(f"{API}/rules/{rid}/revisions/1/replay", headers=env.h["user-a"],
                              json={"job_ids": [env.job], "min_forecast_days": 9}).json()["replay_id"]
    assert rollout_approve(env, rid, insufficient).json()["code"] == "forecast_unavailable"
    ok = rollout_approve(env, rid, rep, evaluation_ref="IVR-site-1")
    assert ok.status_code == 201, ok.json()
    body = ok.json()
    assert body["approval"]["level"] == "limited_rollout" and body["approval"]["revision_hash"] == h
    assert body["evidence"]["shadow_runs"] == 1 and body["evidence"]["forecast"]["max_per_day"] == 1
    assert body["evidence"]["evaluation_ref"] == "IVR-site-1" and body["scope"]["case_ids"] == [env.case]
    assert rollout_approve(env, rid, rep).json()["code"] == "already_approved"
    # the author cannot approve, even holding both roles (account created before D-013), nor in the database
    with env.db.transaction() as conn:
        uid = create_user(conn, "legacy-1", "testpass0001", {"analyst"})
        conn.execute("INSERT INTO user_roles (user_id, role) VALUES (?, 'approver')", (uid,))
        env.h["legacy-1"] = {"Authorization": f"Bearer {create_session(conn, uid, DAY)}"}
    own = create(env, user="legacy-1").json()["rule_id"]
    propose(env, own, 1, user="legacy-1")
    h2 = env.c.get(f"{API}/rules/{own}/revisions/1", headers=env.h["user-a"]).json()["content_hash"]
    assert env.c.post(f"{API}/rules/{own}/revisions/1/approve", headers=env.h["approver-1"],
                      json={"level": "shadow", "revision_hash": h2}).status_code == 200
    _, own_rep = shadowed(env, own)
    resp = rollout_approve(env, own, own_rep, user="legacy-1")
    assert resp.status_code == 403 and resp.json()["code"] == "self_approval"
    with env.db.transaction() as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO rule_approvals (rule_id, revision, revision_hash, level, approver, approved_at) "
                     "VALUES (?, 1, ?, 'limited_rollout', ?, 'now')", (own, h2, uid))


def test_forecast_over_the_requested_budget_is_refused(env):
    store(env.db, env.job, ANALYTICS, (dev(3, 4.0), dev(3, 4.0).model_copy(update={"subject_ref": "subj-b"})))
    rid, rep = shadowed(env)
    assert rollout_approve(env, rid, rep, max_per_day=1).json()["code"] == "forecast_over_budget"
    assert rollout_approve(env, rid, rep, max_per_day=2).status_code == 201


# Production off by default ----------------------------------------------------------------------------------------

def test_production_disabled_creates_zero_alerts_and_counts_suppressed_matches_without_a_backlog(env):
    rid = active_rule(env)
    live_run(env)
    assert run(env, OFF) == 1
    assert n_rows(env, "alerts") == 0 and env.spy.calls == []
    assert outcomes(env, rid) == {"production_disabled": 2, "cooled": 1}
    # suppressed matches are counters, never drafts: authorizing production later does not replay them
    assert run(env, ON) == 0 and n_rows(env, "alerts") == 0
    assert n_rows(env, "rule_rollout_days") == 2 and n_rows(env, "rule_rollout_jobs") == 1
    status = activation(env, rid)
    assert status["suppressed_today"] == {"production_disabled": 2, "cooled": 1} and status["created_today"] == 0
    assert status["suppressed_total"] == 3
    overview = env.c.get(f"{API}/rollout", headers=env.h["user-a"]).json()
    assert overview["production_enabled"] is False and overview["global_ceiling"] is None


def test_test_runs_never_create_alerts_even_when_production_is_authorized(env):
    rid = active_rule(env)  # the launched run is a test run
    assert run(env, ON) == 1
    assert n_rows(env, "alerts") == 0 and env.spy.calls == []
    assert outcomes(env, rid)["test_run"] == 2


def test_unset_global_ceiling_creates_nothing(env):
    rid = active_rule(env)
    live_run(env)
    run(env, ON.model_copy(update={"alerts_rule_daily_ceiling": None}))
    assert n_rows(env, "alerts") == 0 and outcomes(env, rid)["global_ceiling_unset"] == 2


def test_runner_wiring_creates_nothing_with_the_shipped_settings(env):
    rid = active_rule(env)
    live_run(env)
    from argus.pipeline import KIND as SINGLE

    # rules and alerts enabled: rollout is the outermost job layer (21B-M3: wired per registry)
    assert env.app.state.runners[SINGLE].run.__qualname__.startswith("with_rollout.")
    wrapped = with_rollout(Runner(run=lambda ctx: Outcome.complete()), env.db, settings=lambda: OFF,
                           publisher=lambda: env.spy, discovery_config=lambda: env.app.state.discovery_config)
    ctx = Ctx(env.job)
    assert wrapped.run(ctx).state.value == "complete" and ctx.logs == ["rules.rollout"]
    assert n_rows(env, "alerts") == 0 and outcomes(env, rid)["production_disabled"] == 2


# The full path (test-only authorization) ------------------------------------------------------------------------

def test_authorized_active_revision_creates_production_alerts_through_the_gates(env):
    rid = active_rule(env)
    live_run(env)
    assert run(env, ON) == 1
    with env.db.transaction() as conn:
        rows = conn.execute("SELECT * FROM alerts ORDER BY period_start").fetchall()
    assert [(r["rule_ref"], r["mode"], r["status"], r["subject_ref"]) for r in rows] == [
        (f"{rid}@1", "production", "open", "subj-a")] * 2
    assert [r["period_start"][:10] for r in rows] == ["2026-01-04", "2026-01-09"]
    assert len(env.spy.calls) == 2 and env.spy.calls[0].origin == "rule" and env.spy.calls[0].output_refs
    assert outcomes(env, rid) == {"created": 2, "cooled": 1}
    assert run(env, ON) == 0 and n_rows(env, "alerts") == 2  # a resumed job is evaluated once
    view = env.c.get(f"{API}/alerts/{rows[0]['id']}", headers=env.h["user-a"]).json()
    assert view["origin"] == "rule" and view["rule_ref"] == f"{rid}@1" and view["evidence"] == []
    # the next job's matches on the same subject and days are duplicates of the existing alerts, not new alerts
    with env.db.transaction() as conn:
        conn.execute("DELETE FROM rule_rollout_jobs")
    run(env, ON)
    assert n_rows(env, "alerts") == 2 and outcomes(env, rid)["duplicate"] == 2


def test_out_of_scope_case_or_subject_is_suppressed(env):
    other = env.c.post(f"{API}/cases", json={"title": "case-2"}, headers=env.h["user-b"]).json()["case_id"]
    rid, rep = shadowed(env)
    assert rollout_approve(env, rid, rep, cases=[other]).status_code == 201
    activate(env, rid)
    live_run(env)
    run(env, ON)
    assert n_rows(env, "alerts") == 0 and outcomes(env, rid)["out_of_scope"] == 2


# Ceilings, pause and warnings ------------------------------------------------------------------------------------

def test_over_budget_pauses_only_the_affected_publisher_keeps_other_rules_and_jobs_and_warns_once(env):
    tight = active_rule(env, daily_ceiling=1)  # two would-be alerts today: over budget
    other = active_rule(env, definition(z=3.0, cooldown=2))
    live_run(env)
    wrapped = with_rollout(Runner(run=lambda ctx: Outcome.complete()), env.db, settings=lambda: ON,
                           publisher=lambda: env.spy, discovery_config=lambda: env.app.state.discovery_config)
    assert wrapped.run(Ctx(env.job)).state.value == "complete"  # the job outcome is untouched
    assert outcomes(env, tight) == {"created": 1, "rule_ceiling": 1, "cooled": 1}
    assert outcomes(env, other)["created"] == 2, outcomes(env, other)  # the other rule keeps publishing
    a, b = activation(env, tight)["activation"], activation(env, other)["activation"]
    assert (a["state"], a["pause_reason"], a["paused_by"]) == ("paused", "rule_ceiling_exceeded", None)
    assert b["state"] == "active"
    warnings = env.c.get(f"{API}/rollout", headers=env.h["user-a"]).json()["warnings"]
    assert [(w["code"], w["rule_id"]) for w in warnings] == [("rule_ceiling_exceeded", tight)]
    assert warnings[0]["detail"] == {"created": 1, "daily_ceiling": 1, "day": warnings[0]["detail"]["day"]}
    # while paused: further matches are counted, nothing is queued, no second warning for the same pause
    with env.db.transaction() as conn:
        conn.execute("DELETE FROM rule_rollout_jobs WHERE rule_id = ?", (tight,))
    run(env, ON)
    again = outcomes(env, tight)
    assert (again["paused"], again["duplicate"]) == (1, 1) and n_rows(env, "operational_warnings") == 1
    assert n_rows(env, "alerts") == 3
    # resuming needs an approver; analysts may pause but not resume
    assert env.c.post(f"{API}/rollout/rules/{tight}/resume", headers=env.h["user-a"]).status_code == 403
    r = env.c.post(f"{API}/rollout/rules/{tight}/resume", headers=env.h["approver-2"])
    assert r.status_code == 200 and r.json()["state"] == "active"
    assert n_rows(env, "alerts") == 3  # paused matches never catch up


def test_over_budget_replay_pauses_the_active_revision_once(env):
    store(env.db, env.job, ANALYTICS, (dev(3, 4.0), dev(3, 4.0).model_copy(update={"subject_ref": "subj-b"})))
    rid = active_rule(env, max_per_day=2, daily_ceiling=1)
    other = active_rule(env, definition(z=3.0, cooldown=2), max_per_day=2)
    for _ in range(2):  # replaying again does not warn again
        r = env.c.post(f"{API}/rules/{rid}/revisions/1/replay", json={"job_ids": [env.job], "min_forecast_days": 1},
                       headers=env.h["user-a"])
        assert r.status_code == 201 and r.json()["result"]["forecast"]["max_per_day"] == 2
    assert activation(env, rid)["activation"]["state"] == "paused"
    assert activation(env, rid)["activation"]["pause_reason"] == "forecast_over_budget"
    assert activation(env, other)["activation"]["state"] == "active"
    warnings = env.c.get(f"{API}/rollout", headers=env.h["user-a"]).json()["warnings"]
    assert [(w["code"], w["detail"]["max_per_day"], w["detail"]["daily_ceiling"]) for w in warnings] == [
        ("forecast_over_budget", 2, 1)]
    assert n_rows(env, "alerts") == 0


def test_global_ceiling_pauses_every_publisher_once(env):
    a = active_rule(env)
    b = active_rule(env, definition(z=3.0, cooldown=2))
    live_run(env)
    run(env, ON.model_copy(update={"alerts_rule_daily_ceiling": 1}))
    assert n_rows(env, "alerts") == 1
    first, second = sorted((outcomes(env, a), outcomes(env, b)), key=lambda o: "created" not in o)
    assert first == {"created": 1, "global_ceiling": 1, "cooled": 1}  # whichever rule was evaluated first
    assert second == {"global_paused": 2, "cooled": 1}
    overview = env.c.get(f"{API}/rollout", headers=env.h["user-a"]).json()
    assert overview["global_control"]["paused"] is True and overview["global_control"]["changed_by"] is None
    assert [w["code"] for w in overview["warnings"]] == ["global_ceiling_exceeded"]


def test_global_pause_stops_all_rules_and_only_an_approver_resumes(env):
    rid = active_rule(env)
    live_run(env)
    assert env.c.post(f"{API}/rollout/pause", json={"reason": "reason-1"},
                      headers=env.h["admin-2"]).json()["paused"] is True  # admins may stop publication
    run(env, ON)
    assert n_rows(env, "alerts") == 0 and outcomes(env, rid)["global_paused"] == 2
    with env.db.transaction() as conn:
        assert rule_check(conn, ON)(f"{rid}@1", "production") is False
    assert env.c.post(f"{API}/rollout/resume", headers=env.h["user-a"]).status_code == 403
    assert env.c.post(f"{API}/rollout/resume", headers=env.h["approver-2"]).json()["paused"] is False
    with env.db.transaction() as conn:
        assert rule_check(conn, ON)(f"{rid}@1", "production") is True
    assert n_rows(env, "operational_warnings") == 0  # a person's pause is not an operational warning


def test_manual_pause_and_the_database_guard(env):
    rid = active_rule(env)
    assert activate(env, rid).json()["code"] == "already_active"
    assert activate(env, rid, user="user-a").status_code == 403
    r = env.c.post(f"{API}/rollout/rules/{rid}/pause", json={"reason": "reason-1"}, headers=env.h["user-a"])
    assert r.status_code == 200 and r.json()["state"] == "paused" and r.json()["paused_by"]
    with env.db.transaction() as conn:
        assert rule_check(conn, ON)(f"{rid}@1", "production") is False
        uid = conn.execute("SELECT id FROM users WHERE username = 'approver-2'").fetchone()[0]

    def insert(mode):
        with env.db.transaction() as conn:
            conn.execute("INSERT INTO alerts (id, case_id, job_id, author, reason, period_start, period_end, "
                         "evidence_json, rule_ref, mode, status, created_at, updated_at) VALUES (?, ?, ?, ?, 'r', "
                         "'a', 'b', '[]', ?, ?, ?, '2026-01-01T00:00:00', 'a')",
                         (f"alr-{mode}", env.case, env.job, uid, f"{rid}@1", mode,
                          "open" if mode == "production" else "draft"))

    with pytest.raises(sqlite3.IntegrityError, match="rule_not_approved_for_rollout"):
        insert("production")  # paused
    env.c.post(f"{API}/rollout/rules/{rid}/resume", headers=env.h["approver-2"])
    with pytest.raises(sqlite3.IntegrityError, match="rule_not_approved_for_rollout"):
        insert("test")  # a rule alert is never a test-mode row
    insert("production")  # active, within the ceiling: the database accepts it
    assert activate(env, rid, daily_ceiling=9).json()["code"] == "already_active"


def test_activation_ceiling_cannot_exceed_the_approval(env):
    rid, rep = shadowed(env)
    assert activate(env, rid).json()["code"] == "not_approved_for_rollout"
    rollout_approve(env, rid, rep, max_per_day=3)
    assert activate(env, rid, daily_ceiling=4).json()["code"] == "ceiling_above_approval"
    assert activate(env, rid).json()["daily_ceiling"] == 3


# Edit and rollback ----------------------------------------------------------------------------------------------

def test_edit_revokes_rollout_and_ends_the_activation(env):
    rid = active_rule(env)
    edit(env, rid, definition(z=5.0))
    detail = env.c.get(f"{API}/rollout/rules/{rid}", headers=env.h["user-a"]).json()
    assert [(a["state"], a["end_reason"]) for a in detail["activations"]] == [("deactivated", "superseded")]
    rev1 = env.c.get(f"{API}/rules/{rid}/revisions/1", headers=env.h["user-a"]).json()
    assert {a["level"]: a["revoked_reason"] for a in rev1["approvals"]} == {"shadow": "superseded",
                                                                          "limited_rollout": "superseded"}
    live_run(env)
    assert run(env, ON) == 0 and n_rows(env, "alerts") == 0
    with env.db.transaction() as conn:
        assert rule_check(conn, ON)(f"{rid}@1", "production") is False
    assert activate(env, rid).json()["code"] == "not_approved_for_rollout"


def test_rollback_reactivates_the_previous_approved_revision(env):
    rid = active_rule(env)
    live_run(env)
    run(env, ON)
    assert n_rows(env, "alerts") == 2
    edit(env, rid, definition(z=5.0))
    propose(env, rid, 2)
    h2 = env.c.get(f"{API}/rules/{rid}/revisions/2", headers=env.h["user-a"]).json()["content_hash"]
    env.c.post(f"{API}/rules/{rid}/revisions/2/approve", json={"level": "shadow", "revision_hash": h2},
               headers=env.h["approver-1"])
    _, rep = shadowed(env, rid)
    assert rollout_approve(env, rid, rep, rev=2).status_code == 201
    second = activate(env, rid, rev=2).json()
    assert env.c.post(f"{API}/rollout/rules/{rid}/rollback", json={"revision": 3},
                      headers=env.h["approver-2"]).status_code == 404
    r = env.c.post(f"{API}/rollout/rules/{rid}/rollback", json={"revision": 1}, headers=env.h["user-a"])
    assert r.status_code == 403
    r = env.c.post(f"{API}/rollout/rules/{rid}/rollback", json={"revision": 1}, headers=env.h["approver-2"])
    assert r.status_code == 201, r.json()
    act = r.json()
    assert (act["revision"], act["state"], act["rolled_back_from"]) == (1, "active", second["activation_id"])
    revs = {r["revision"]: r for r in env.c.get(f"{API}/rules/{rid}", headers=env.h["user-a"]).json()}
    assert revs[1]["state"] == "approved_for_shadow" and revs[2]["state"] == "superseded"
    assert {a["revoked_reason"] for a in revs[2]["approvals"]} == {"rolled_back"}
    assert n_rows(env, "alerts") == 2  # alerts created earlier stay
    with env.db.transaction() as conn:
        assert rule_check(conn, ON)(f"{rid}@1", "production") is True
        assert rule_check(conn, ON)(f"{rid}@2", "production") is False
    history = env.c.get(f"{API}/rollout/rules/{rid}", headers=env.h["user-a"]).json()["activations"]
    assert [(a["revision"], a["state"], a["end_reason"]) for a in history] == [
        (1, "deactivated", "superseded"), (2, "deactivated", "rolled_back"), (1, "active", None)]
    assert env.c.post(f"{API}/rollout/rules/{rid}/rollback", json={"revision": 1},
                      headers=env.h["approver-2"]).json()["code"] == "already_active"


def test_deactivate_keeps_alerts_and_status_needs_permission(env):
    rid = active_rule(env)
    live_run(env)
    run(env, ON)
    r = env.c.post(f"{API}/rollout/rules/{rid}/deactivate", json={}, headers=env.h["approver-2"])
    assert r.status_code == 200 and r.json()["state"] == "deactivated"
    assert n_rows(env, "alerts") == 2
    assert env.c.get(f"{API}/rollout", headers=env.h["user-a"]).json()["rules"] == []
    assert env.c.post(f"{API}/rollout/rules/{rid}/pause", json={"reason": "r"},
                      headers=env.h["user-a"]).status_code == 404
    with env.db.transaction() as conn:
        create_user(conn, "rev-9", "testpass0001", {"alert_reviewer"})
        uid = conn.execute("SELECT id FROM users WHERE username = 'rev-9'").fetchone()[0]
        token = create_session(conn, uid, DAY)
    assert env.c.get(f"{API}/rollout", headers={"Authorization": f"Bearer {token}"}).status_code == 403


def test_warnings_can_be_acknowledged(env):
    rid = active_rule(env, daily_ceiling=1)
    live_run(env)
    run(env, ON)
    wid = env.c.get(f"{API}/rollout", headers=env.h["user-a"]).json()["warnings"][0]["warning_id"]
    assert env.c.post(f"{API}/rollout/warnings/{wid}/acknowledge", headers=env.h["user-a"]).status_code == 204
    assert env.c.get(f"{API}/rollout", headers=env.h["user-a"]).json()["warnings"] == []
    detail = env.c.get(f"{API}/rollout/rules/{rid}", headers=env.h["user-a"]).json()
    assert detail["warnings"][0]["acknowledged_by"] is not None
    assert env.c.post(f"{API}/rollout/warnings/{wid}/acknowledge", headers=env.h["user-a"]).status_code == 404


def test_a_deactivation_racing_a_resume_is_not_undone(env, monkeypatch):
    """Sentinel M1: resume is a serialized conditional update; it never revives an ended activation."""
    from argus.rules import rollout
    rid = active_rule(env)
    assert env.c.post(f"{API}/rollout/rules/{rid}/pause", json={"reason": "r-1"},
                      headers=env.h["user-a"]).status_code == 200
    with env.db.transaction() as conn:
        approver = conn.execute("SELECT id FROM users WHERE username = 'approver-2'").fetchone()[0]

    def resume_a():
        with env.db.transaction() as conn:
            return rollout.resume(conn, approver, rid)

    def deactivate_b():
        with env.db.transaction() as conn:
            return rollout.deactivate(conn, approver, rid)

    a, b = race(monkeypatch, rollout, "_current_or_404", resume_a, deactivate_b)
    assert not isinstance(a, Exception), a  # serialized: the resume completes first, cleanly (was IntegrityError)
    assert a.state == "active" and b.state == "deactivated"
    with env.db.transaction() as conn:
        states = [r[0] for r in conn.execute("SELECT state FROM rule_activations WHERE rule_id = ?", (rid,))]
    assert states == ["deactivated"]
