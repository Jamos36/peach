"""15B rules API: revisions and hash-bound approvals (author cannot approve, any edit revokes), model proposals that
stay inactive drafts, historical replay with forecast denominators, shadow evaluation that never creates alerts or
calls a publisher, and the publication guard on every alert path. Structural fixtures only (opaque tokens, inline
deviations stored for a tmp job)."""

import ast
import sqlite3
from pathlib import Path

import httpx
import pytest
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.models.function import FunctionModel
from test_discovery_api import ANALYTICS, API, DAY, Script, at, dev, make_env

import argus
from argus import alerts
from argus.alerts.publish import PublicationRefused
from argus.analytics.store import store
from argus.auth import create_session, create_user
from argus.contracts import EventRef, Interval
from argus.inference.config import ModelProvider
from argus.inference.service import Inference, Limits, RouteModel
from argus.rules import rule_check
from argus.rules.proposal import RulesConfig
from argus.rules.shadow import SAMPLES_PER_DAY, evaluate_job, with_shadow
from argus.settings import Settings
from argus.worker import Outcome, Runner

MODULES = frozenset({"file_export", "analytics", "discovery", "inference", "alerts", "rules", "commands"})
LIMITS = Limits(requests=3, output_retries=1, tool_calls=0, total_tokens=None, timeout_seconds=5)  # test values


def definition(z=3.0, cooldown=1, **kw):
    return {"name": "rule-1", "description": "desc-1", "dedup_by": ["subject", "day"], "cooldown_days": cooldown,
            "severity_hint": "medium",
            "condition": {"type": "fact", "kind": "deviation",
                          "where": [{"field": "robust_z", "op": "abs_gte", "value": z}]}, **kw}


class Spy:
    def __init__(self):
        self.calls = []

    def publish(self, alert):
        self.calls.append(alert)


class ScriptedInference(Inference):
    def __init__(self, script):
        provider = ModelProvider(id="prov-1", kind="openai_compatible", base_url="http://llm-a.internal",
                                 assignments={"rules.proposal": "m-1"}, allowed_data_classes=("rule_request",))
        super().__init__(Settings(), [provider])
        self.script = script

    def open_route(self, route, *, timeout):
        return RouteModel(route, FunctionModel(self.script, model_name="m-1"), httpx.AsyncClient())


@pytest.fixture
def env(tmp_path):
    e = make_env(tmp_path, MODULES)
    e.spy = Spy()
    e.app.state.alert_publisher = e.spy
    with e.db.transaction() as conn:
        uid = create_user(conn, "approver-2", "testpass0001", {"approver"})
        e.h["approver-2"] = {"Authorization": f"Bearer {create_session(conn, uid, DAY)}"}
    # days 3, 4 and 8 deviate (|z| >= 3), day 6 is examined without a match
    store(e.db, e.job, ANALYTICS, (dev(3, 4.0), dev(4, 3.5), dev(6, 1.0), dev(8, 9.0)))
    return e


def create(e, body=None, user="user-a"):
    return e.c.post(f"{API}/rules", json=body or definition(), headers=e.h[user])


def edit(e, rid, body, user="user-a"):
    return e.c.post(f"{API}/rules/{rid}/revisions", json=body, headers=e.h[user])


def propose(e, rid, rev, user="user-a"):
    return e.c.post(f"{API}/rules/{rid}/revisions/{rev}/propose", headers=e.h[user])


def approve(e, rid, rev, h, user="approver-1"):
    return e.c.post(f"{API}/rules/{rid}/revisions/{rev}/approve", json={"level": "shadow", "revision_hash": h},
                    headers=e.h[user])


def shadow_ready(e, body=None):
    r = create(e, body).json()
    propose(e, r["rule_id"], 1)
    assert approve(e, r["rule_id"], 1, r["content_hash"]).status_code == 200
    return r["rule_id"]


def counts(e) -> dict[str, int]:
    with e.db.transaction() as conn:
        return {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("alerts", "cases")}


def race(monkeypatch, module, name, a, b):
    """Forced interleaving (pattern of tests/test_db_idempotency.py): `a` stops right after its first call of
    module.name (its check) until `b` has started its conflicting write, then carries on. Returns (a, b) results."""
    import threading
    import time
    real, checked, go, out = getattr(module, name), threading.Event(), threading.Event(), {}

    def paused(*args, **kw):
        result = real(*args, **kw)
        if not checked.is_set():
            checked.set()
            assert go.wait(10)
            time.sleep(0.2)  # b is now waiting on the lock (or, unserialized, has committed)
        return result

    monkeypatch.setattr(module, name, paused)

    def run(key, fn, before=None, after=None):
        if before is not None:
            assert before.wait(10)
        if after is not None:
            after.set()
        try:
            out[key] = fn()
        except Exception as e:  # noqa: BLE001 - asserted by the caller
            out[key] = e

    threads = [threading.Thread(target=run, args=("a", a)), threading.Thread(target=run, args=("b", b, checked, go))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    return out["a"], out["b"]


# Revisions and approvals --------------------------------------------------------------------------------------
def test_an_edit_racing_a_shadow_approval_leaves_no_live_approval_on_a_superseded_revision(env, monkeypatch):
    """Sentinel M1: approve_shadow serializes and re-checks the revision is current inside the lock."""
    from argus.rules import store as rstore
    from argus.rules.model import RuleDefinition
    r = create(env).json()
    rid = r["rule_id"]
    assert propose(env, rid, 1).status_code == 200
    with env.db.transaction() as conn:
        author, approver = (conn.execute("SELECT id FROM users WHERE username = ?", (n,)).fetchone()[0]
                            for n in ("user-a", "approver-1"))

    def approve_a():
        with env.db.transaction() as conn:
            return rstore.approve_shadow(conn, approver, rid, 1, r["content_hash"])

    def edit_b():
        with env.db.transaction() as conn:
            return rstore.new_revision(conn, author, rid, RuleDefinition.model_validate(definition(z=4.0)))

    race(monkeypatch, rstore, "get_revision", approve_a, edit_b)
    with env.db.transaction() as conn:
        first = rstore.get_revision(conn, rid, 1)
    assert first.state == "superseded" and first.live_approval("shadow") is None



def test_revisions_are_hashed_and_approval_binds_to_the_reviewed_hash(env):
    r = create(env)
    assert r.status_code == 201, r.json()
    rev = r.json()
    assert rev["state"] == "draft" and rev["origin"] == "analyst" and rev["content_hash"].startswith("sha256:")
    rid = rev["rule_id"]
    assert approve(env, rid, 1, rev["content_hash"]).json()["code"] == "invalid_state"  # not proposed yet
    assert propose(env, rid, 1).json()["state"] == "proposed"
    assert approve(env, rid, 1, "sha256:other").json()["code"] == "hash_mismatch"
    a = approve(env, rid, 1, rev["content_hash"])
    assert a.status_code == 200 and a.json()["state"] == "approved_for_shadow"
    assert a.json()["approvals"][0]["revision_hash"] == rev["content_hash"]
    assert env.c.get(f"{API}/rules", headers=env.h["approver-1"]).json()[0]["state"] == "approved_for_shadow"


def test_author_cannot_approve_and_analysts_lack_the_approve_permission(env):
    rid = create(env).json()["rule_id"]
    propose(env, rid, 1)
    assert approve(env, rid, 1, "x", user="user-a").status_code == 403  # analysts have no rules.approve
    with env.db.transaction() as conn:  # an account created before D-013 holding both roles
        uid = create_user(conn, "legacy-1", "testpass0001", {"analyst"})
        conn.execute("INSERT INTO user_roles (user_id, role) VALUES (?, 'approver')", (uid,))
        env.h["legacy-1"] = {"Authorization": f"Bearer {create_session(conn, uid, DAY)}"}
    r = create(env, user="legacy-1").json()
    propose(env, r["rule_id"], 1, user="legacy-1")
    resp = approve(env, r["rule_id"], 1, r["content_hash"], user="legacy-1")
    assert resp.status_code == 403 and resp.json()["code"] == "self_approval"
    with env.db.transaction() as conn, pytest.raises(sqlite3.IntegrityError):  # and in the database
        conn.execute("INSERT INTO rule_approvals (rule_id, revision, revision_hash, level, approver, approved_at) "
                     "VALUES (?, 1, ?, 'shadow', ?, 'now')", (r["rule_id"], r["content_hash"], r["author"]))


@pytest.mark.parametrize("change", [
    {"condition": {"type": "fact", "kind": "deviation", "where": [{"field": "robust_z", "op": "abs_gte",
                                                                   "value": 3.5}]}},  # threshold
    {"judgment": {"task": "rules.judgment", "prompt_template": "tpl-1", "prompt_version": "2", "route": "prov-1"}},
    {"judgment": {"task": "rules.judgment", "prompt_template": "tpl-1", "prompt_version": "1", "route": "prov-2"}},
])
def test_any_edit_creates_a_new_revision_and_invalidates_the_approval(env, change):
    base = definition(judgment={"task": "rules.judgment", "prompt_template": "tpl-1", "prompt_version": "1",
                                "route": "prov-1"})
    rid = shadow_ready(env, base)
    r = edit(env, rid, {**base, **change})
    assert r.status_code == 201
    new = r.json()
    old = env.c.get(f"{API}/rules/{rid}/revisions/1", headers=env.h["user-a"]).json()
    assert new["revision"] == 2 and new["state"] == "draft" and new["content_hash"] != old["content_hash"]
    assert old["state"] == "superseded" and old["approvals"][0]["revoked_reason"] == "superseded"
    # the old approval does not carry over: the new hash needs its own review, and the old one is gone
    assert approve(env, rid, 2, old["content_hash"]).json()["code"] == "invalid_state"
    propose(env, rid, 2)
    assert approve(env, rid, 2, old["content_hash"]).json()["code"] == "hash_mismatch"
    with env.db.transaction() as conn:
        from argus.rules import shadow_revisions
        assert shadow_revisions(conn) == []
        with pytest.raises(sqlite3.IntegrityError):  # stored revisions are immutable
            conn.execute("UPDATE rule_revisions SET definition_json = '{}' WHERE rule_id = ?", (rid,))


def test_rules_need_the_module_and_permissions(env):
    assert create(env, user="approver-1").status_code == 403  # approvers do not author
    assert env.c.get(f"{API}/rules/rul-none", headers=env.h["user-a"]).status_code == 404
    env.app.state.registry = type(env.app.state.registry).resolve(
        settings=env.app.state.settings.model_copy(update={"enabled_modules": MODULES - {"rules"}}))
    assert create(env).status_code == 424


# Model proposals ---------------------------------------------------------------------------------------------

def final(args) -> list[ToolCallPart]:
    return [ToolCallPart(tool_name="final_result", args=args)]


def test_model_proposal_is_validated_stored_inactive_and_adopted_only_as_an_analyst_revision(env):
    env.app.state.rules_config = RulesConfig(proposal=LIMITS)
    script = Script(final(definition(z=4.0)))
    env.app.state.inference_factory = lambda conn, s: ScriptedInference(script)
    r = env.c.post(f"{API}/rules/proposals", json={"request": "request-1"}, headers=env.h["user-a"])
    body = r.json()
    assert r.status_code == 200 and body["state"] == "complete", body
    rev = body["revision"]
    assert rev["origin"] == "model_proposal" and rev["state"] == "draft"
    assert body["proposal"]["model_provenance"]["prompt_version"] == "rules.proposal/1"
    rid = rev["rule_id"]
    assert propose(env, rid, 1).json()["code"] == "model_proposal_needs_analyst_revision"
    with env.db.transaction() as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE rule_revisions SET state = 'approved_for_shadow' WHERE rule_id = ?", (rid,))
    # testable as a draft: replay works on it
    replay = env.c.post(f"{API}/rules/{rid}/revisions/1/replay", json={"job_ids": [env.job], "min_forecast_days": 1},
                        headers=env.h["user-a"])
    assert replay.status_code == 201 and replay.json()["result"]["would_alert"] == 2  # days 3 and 8 (z >= 4)
    adopted = edit(env, rid, rev["definition"]).json()
    assert adopted["origin"] == "analyst" and adopted["content_hash"] == rev["content_hash"]
    assert propose(env, rid, 2).json()["state"] == "proposed"


def test_invalid_model_output_stores_nothing(env):
    env.app.state.rules_config = RulesConfig(proposal=LIMITS)
    script = Script(final({**definition(), "on_match": "run-this"}))
    env.app.state.inference_factory = lambda conn, s: ScriptedInference(script)
    body = env.c.post(f"{API}/rules/proposals", json={"request": "request-1"}, headers=env.h["user-a"]).json()
    assert body["state"] == "failed" and body["revision"] is None
    assert env.c.get(f"{API}/rules", headers=env.h["user-a"]).json() == []
    env.app.state.rules_config = None
    assert env.c.post(f"{API}/rules/proposals", json={"request": "request-1"},
                      headers=env.h["user-a"]).json()["reason"] == "config_unset"


# Replay and forecast -----------------------------------------------------------------------------------------

def replay(e, rid, rev=1, user="user-a", **kw):
    body = {"job_ids": [e.job], "min_forecast_days": 4, **kw}
    return e.c.post(f"{API}/rules/{rid}/revisions/{rev}/replay", json=body, headers=e.h[user])


def test_replay_counts_dedup_cooldown_and_forecast_with_denominators(env):
    before = counts(env)
    rid = create(env).json()["rule_id"]
    r = replay(env, rid)
    assert r.status_code == 201, r.json()
    res = r.json()["result"]
    assert res["jobs"] == [{"job_id": env.job, "state": "evaluated", "reason": None, "missing_kinds": [],
                            "examined_days": 4, "matches": 3}]
    assert (res["matches"], res["would_alert"], res["cooled"], res["duplicates"]) == (3, 2, 1, 0)
    assert [(d["day"], d["would_alert"], d["cooled"]) for d in res["days"]] == [
        ("2026-01-04", 1, 0), ("2026-01-05", 0, 1), ("2026-01-07", 0, 0), ("2026-01-09", 1, 0)]
    assert res["forecast"] == {"state": "available", "examined_days": 4, "min_days": 4, "mean_per_day": 0.5,
                               "median_per_day": 0.5, "p95_per_day": 1.0, "max_per_day": 1}
    assert res["judgment"] == "none"
    rep = r.json()["replay_id"]
    got = env.c.get(f"{API}/rules/{rid}/revisions/1/replays/{rep}", headers=env.h["user-a"])
    assert got.json() == res
    assert env.c.get(f"{API}/rules/{rid}/revisions/1/replays/{rep}/forecast",
                     headers=env.h["user-a"]).json() == res["forecast"]
    # insufficient coverage: no forecast values are invented
    f = replay(env, rid, min_forecast_days=5).json()["result"]["forecast"]
    assert f["state"] == "insufficient_coverage" and f["mean_per_day"] is None and f["examined_days"] == 4
    assert counts(env) == before and env.spy.calls == []  # replay never creates or publishes an alert


def test_replay_reports_unavailable_inputs_and_respects_case_scope(env):
    body = definition(condition={"type": "all", "of": [
        {"type": "fact", "kind": "deviation", "where": []},
        {"type": "fact", "kind": "command", "where": [{"field": "flags", "op": "contains",
                                                       "value": "encoded_command"}]}]})
    rid = create(env, body).json()["rule_id"]
    res = replay(env, rid).json()["result"]
    assert res["jobs"][0]["state"] == "inputs_unavailable" and res["jobs"][0]["missing_kinds"] == ["command"]
    assert res["days"] == [] and res["forecast"]["state"] == "insufficient_coverage"
    assert replay(env, rid, user="user-b").status_code == 404  # not a member of the job's case
    rep = replay(env, rid).json()["replay_id"]
    assert env.c.get(f"{API}/rules/{rid}/revisions/1/replays/{rep}", headers=env.h["user-b"]).status_code == 404


def test_replays_of_a_revision_are_listed_as_counts_for_approvers_and_case_members(env):
    """Browser e2e finding: the limited-rollout form needed a replay id the approver could not see. The list gives
    each replay's forecast and evidence counts (no job ids or case content) to rules.approve holders; analysts see
    the replays over runs of their own cases."""
    rid = create(env).json()["rule_id"]
    first = replay(env, rid).json()["replay_id"]
    second = replay(env, rid, min_forecast_days=5).json()["replay_id"]
    r = env.c.get(f"{API}/rules/{rid}/revisions/1/replays", headers=env.h["approver-1"])
    assert r.status_code == 200, r.json()
    got = r.json()
    assert [x["replay_id"] for x in got] == [second, first]  # newest first
    x = got[1]
    assert x["requested_by"] == "user-a" and x["runs"] == 1 and x["examined_days"] == 4
    assert (x["matches"], x["would_alert"]) == (3, 2) and x["forecast"]["max_per_day"] == 1
    assert x["current"] is True and x["created_at"]
    assert got[0]["forecast"]["state"] == "insufficient_coverage"
    assert env.job not in r.text  # counts only for approvers: no run ids
    mine = env.c.get(f"{API}/rules/{rid}/revisions/1/replays", headers=env.h["user-a"])
    assert [x["replay_id"] for x in mine.json()] == [second, first]
    assert env.c.get(f"{API}/rules/{rid}/revisions/1/replays", headers=env.h["user-b"]).json() == []
    assert env.c.get(f"{API}/rules/{rid}/revisions/9/replays", headers=env.h["approver-1"]).status_code == 404


# Shadow ------------------------------------------------------------------------------------------------------

class Ctx:
    def __init__(self, job_id):
        self.job_id, self.logs = job_id, []

    def log(self, name, **fields):
        self.logs.append(name)


def test_shadow_records_counts_and_bounded_samples_without_alerts_or_publisher(env):
    before = counts(env)
    draft = create(env).json()["rule_id"]  # drafts and proposals are never shadow-evaluated
    rid = shadow_ready(env)
    ran = []
    runner = with_shadow(Runner(run=lambda ctx: ran.append(1) or Outcome.complete()), env.db,
                         discovery_config=lambda: env.app.state.discovery_config)
    ctx = Ctx(env.job)
    assert runner.run(ctx).state.value == "complete" and ran == [1] and ctx.logs == ["rules.shadow"]
    runner.run(Ctx(env.job))  # a resumed job is not counted twice
    res = env.c.get(f"{API}/rules/{rid}/revisions/1/shadow", headers=env.h["user-a"]).json()
    assert [(r["state"], r["matches"], r["would_alert"], r["cooled"]) for r in res["runs"]] == [("evaluated", 3, 2, 1)]
    assert [(d["day"], d["would_alert"], d["cooled"]) for d in res["days"]] == [
        ("2026-01-04", 1, 0), ("2026-01-05", 0, 1), ("2026-01-09", 1, 0)]
    assert [(s["day"], s["subject_ref"]) for s in res["samples"]] == [("2026-01-04", "subj-a"),
                                                                      ("2026-01-09", "subj-a")]
    assert env.c.get(f"{API}/rules/{draft}/revisions/1/shadow", headers=env.h["user-a"]).json()["runs"] == []
    other = env.c.get(f"{API}/rules/{rid}/revisions/1/shadow", headers=env.h["user-b"]).json()
    assert other["runs"] == [] and other["samples"] == [] and len(other["days"]) == 3  # counts only
    assert counts(env) == before and env.spy.calls == []
    with env.db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM rule_shadow_cooldowns").fetchone()[0] == 1


def test_shadow_samples_are_bounded_per_day(env):
    rid = shadow_ready(env, definition(dedup_by=["subject", "day"], cooldown=0))
    subjects = [f"subj-{i}" for i in range(SAMPLES_PER_DAY + 5)]
    store(env.db, env.job, ANALYTICS, tuple(dev(3, 4.0).model_copy(update={"subject_ref": s}) for s in subjects))
    with env.db.transaction() as conn:
        evaluate_job(conn, env.job)
        day = conn.execute("SELECT would_alert FROM rule_shadow_days WHERE rule_id = ?", (rid,)).fetchone()[0]
        kept = conn.execute("SELECT count(*) FROM rule_shadow_samples WHERE rule_id = ?", (rid,)).fetchone()[0]
    assert day == len(subjects) and kept == SAMPLES_PER_DAY


def test_shadow_failure_leaves_the_job_outcome(env, monkeypatch):
    shadow_ready(env)
    from argus.rules import shadow

    def boom(*a, **kw):
        raise RuntimeError("x")

    monkeypatch.setattr(shadow, "job_facts", boom)
    ctx = Ctx(env.job)
    runner = with_shadow(Runner(run=lambda c: Outcome.partial("note-1")), env.db)
    assert runner.run(ctx).state.value == "partial" and ctx.logs == ["rules.shadow_failed"]


def test_shadow_is_wired_into_both_pipeline_runners(env):
    from argus.pipeline import KIND as SINGLE
    from argus.pipeline.planner import KIND as PLANNED

    # rules and alerts enabled (MODULES): shadow, then rollout, wrap both pipeline kinds (21B-M3: per registry)
    for kind in (SINGLE, PLANNED):
        assert env.app.state.runners[kind].run.__qualname__.startswith("with_rollout.")


# Publication guard on every alert path ------------------------------------------------------------------------

def test_no_route_or_publisher_accepts_a_rule_alert_for_unapproved_or_edited_revisions(env):
    rid = shadow_ready(env)
    edit(env, rid, definition(z=5.0))
    settings = Settings(alerts_production_enabled=True)
    with env.db.transaction() as conn:
        for rev in (1, 2):  # superseded shadow revision, fresh draft
            assert rule_check(conn, settings)(f"{rid}@{rev}", "production") is False
            with pytest.raises(sqlite3.IntegrityError, match="rule_not_approved_for_rollout"):
                conn.execute(
                    "INSERT INTO alerts (id, case_id, job_id, author, reason, period_start, period_end, "
                    "evidence_json, rule_ref, mode, status, created_at, updated_at) VALUES ('alr-x', ?, ?, ?, "
                    "'r', 'a', 'b', '[]', ?, 'test', 'draft', 'a', 'a')",
                    (env.case, env.job, conn.execute("SELECT id FROM users LIMIT 1").fetchone()[0], f"{rid}@{rev}"))
    # the publication boundary refuses rule alerts without a passing rule check
    view = type("V", (), {"mode": "production", "rule_ref": f"{rid}@1"})()
    for check in (None, lambda ref, mode: False):
        with pytest.raises(PublicationRefused):
            alerts.publish(settings, env.spy, view, check)
    assert env.spy.calls == []
    # manual alerts stay analyst-only and carry no rule reference
    period = Interval(start=at(3), end=at(4))
    with env.db.transaction() as conn:
        uid = conn.execute("SELECT id FROM users WHERE username = 'user-a'").fetchone()[0]
        a = alerts.create_manual(conn, env.app.state.settings, env.spy, actor=uid,
                                 permissions=frozenset({"alerts.create"}), case_id=env.case, job_id=env.job,
                                 run_is_test=True, evidence=(EventRef(source_id="src-1", raw_locator="row:2"),),
                                 period=period, subject_ref="subj-a", reason="reason-1")
    assert a.origin == "manual" and a.rule_ref is None and env.spy.calls == []
    # the alert creation route has no way to name a rule
    body = {"job_id": env.job, "evidence": [{"source_id": "src-1", "raw_locator": "row:2"}], "reason": "reason-1",
            "period": {"start": at(3).isoformat(), "end": at(4).isoformat()}, "rule_ref": f"{rid}@1"}
    assert env.c.post(f"{API}/alerts", json=body, headers=env.h["user-a"]).status_code == 422


def test_rules_package_never_writes_or_publishes_alerts():
    root = Path(argus.__file__).parent
    for path in (root / "rules").glob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert not (node.module or "").startswith("argus.alerts"), path
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert "INTO alerts" not in node.value, path
    writers = {p.relative_to(root).as_posix() for p in root.rglob("*.py") if "INSERT INTO alerts " in p.read_text()}
    assert writers == {"alerts/store.py"}  # the manual creation path is the only writer
    routes = (root / "api" / "rules_routes.py").read_text()
    assert "create_manual" not in routes and "publish(" not in routes
