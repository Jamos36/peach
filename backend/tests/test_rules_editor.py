"""15D rule and workflow editors: validation with paths (typed attributes, missing sources and modules, scope
expansion), workflow graphs (cycles, unknown steps, missing references, scope), hash-bound workflow approvals that
edits revoke, model suggestions that only ever become testable drafts, and replay metrics with analyst time that is
measured, configured or unknown. Structural fixtures only (opaque tokens, inline deviations for a tmp job)."""

import sqlite3

import pytest
from test_discovery_api import ANALYTICS, API, DAY, dev, make_env
from test_rules_api import LIMITS, Script, ScriptedInference, definition, final

from argus.analytics.store import store
from argus.auth import create_session, create_user
from argus.db import SourceConfig, save_source
from argus.rules.proposal import RulesConfig
from argus.rules.workflow import WorkflowDefinition, graph_issues

MODULES = frozenset({"file_export", "analytics", "discovery", "inference", "alerts", "rules", "correlation"})


@pytest.fixture
def env(tmp_path):
    e = make_env(tmp_path, MODULES)
    e.app.state.rules_config = None
    with e.db.transaction() as conn:
        save_source(conn, SourceConfig(id="src-2", kind="file_export", name="source-2", read_only=True, options={
            "path": "unused.csv", "definition": "def-1", "subject_identity": "direct"}))
        e.scope = conn.execute("SELECT id FROM scopes").fetchone()[0]  # approved: subj-a, src-1
        uid = create_user(conn, "reviewer-1", "testpass0001", {"alert_reviewer"})
        conn.execute("INSERT INTO case_members (case_id, user_id) VALUES (?, ?)", (e.case, uid))
        e.reviewer = uid
        out = create_user(conn, "reviewer-2", "testpass0001", {"alert_reviewer"})  # not in the case
        e.outsider = out
        a2 = create_user(conn, "approver-2", "testpass0001", {"approver"})  # approvers are never case members
        e.h["approver-2"] = {"Authorization": f"Bearer {create_session(conn, a2, DAY)}"}
    store(e.db, e.job, ANALYTICS, (dev(3, 4.0), dev(4, 3.5), dev(6, 1.0), dev(8, 9.0)))
    return e


def issues(resp) -> dict[str, str]:
    body = resp.json()
    found = body["issues"] if "issues" in body else body["detail"]["issues"]
    return {i["path"]: i["code"] for i in found}


def validate(e, defn, scope_id=None, user="user-a"):
    body = {"definition": defn, **({"scope_id": scope_id} if scope_id else {})}
    return e.c.post(f"{API}/rules/validate", json=body, headers=e.h[user])


def src_test(*values, op="eq"):
    return {"field": "source", "op": op, "value": list(values) if op == "in" else values[0]}


# Rule validation ---------------------------------------------------------------------------------------------

def test_rule_validation_reports_typed_attribute_problems_at_their_paths(env):
    defn = definition(condition={"type": "all", "of": [
        {"type": "fact", "kind": "deviation", "where": [{"field": "flags", "op": "eq", "value": "x"}]},
        {"type": "not", "of": {"type": "any", "of": [
            {"type": "fact", "kind": "candidate", "where": [
                {"field": "isolated", "op": "gt", "value": True},
                {"field": "robust_z", "op": "gte", "value": "high"}]}]}}]})
    r = validate(env, defn)
    assert r.status_code == 200 and r.json()["valid"] is False and r.json()["content_hash"] is None
    assert issues(r) == {"condition.of.0.where.0.field": "unknown_attribute",
                         "condition.of.1.of.of.0.where.0.op": "operator_mismatch",
                         "condition.of.1.of.of.0.where.1.value": "value_type"}
    bad = validate(env, {**definition(), "dedup_by": []})
    assert issues(bad) == {"dedup_by": "schema"}


def test_rule_validation_rejects_missing_sources_modules_and_scope_expansion(env):
    defn = definition(condition={"type": "all", "of": [
        {"type": "fact", "kind": "deviation", "where": [src_test("src-1", "src-9", op="in")]},
        {"type": "fact", "kind": "change_point", "where": [src_test("src-2")]},
        {"type": "fact", "kind": "aigov", "where": []}]})
    assert issues(validate(env, defn)) == {"condition.of.0.where.0.value": "missing_source",
                                           "condition.of.2.kind": "module_unavailable"}
    scoped = validate(env, defn, scope_id=env.scope)
    assert issues(scoped)["condition.of.1.where.0.value"] == "scope_expansion"  # src-2 is outside the scope
    assert validate(env, defn, scope_id=env.scope, user="user-b").status_code == 404  # not a case member
    ok = validate(env, definition(condition={"type": "fact", "kind": "deviation", "where": [src_test("src-1")]}),
                  scope_id=env.scope).json()
    assert ok["valid"] and ok["issues"] == []
    created = env.c.post(f"{API}/rules", json=definition(condition={"type": "fact", "kind": "deviation",
                                                                    "where": [src_test("src-1")]}),
                         headers=env.h["user-a"]).json()
    assert created["content_hash"] == ok["content_hash"]  # the editor shows the hash that will be saved


def test_saving_a_rule_refuses_missing_sources_and_modules(env):
    r = env.c.post(f"{API}/rules", json=definition(condition={"type": "fact", "kind": "deviation",
                                                              "where": [src_test("src-9")]}), headers=env.h["user-a"])
    assert r.status_code == 422 and r.json()["code"] == "invalid_definition"
    assert issues(r) == {"condition.where.0.value": "missing_source"}
    rid = env.c.post(f"{API}/rules", json=definition(), headers=env.h["user-a"]).json()["rule_id"]
    r = env.c.post(f"{API}/rules/{rid}/revisions", json=definition(condition={"type": "fact", "kind": "command"}),
                   headers=env.h["user-a"])
    assert r.status_code == 422 and issues(r) == {"condition.kind": "module_unavailable"}


def test_catalog_lists_typed_attributes_step_types_and_sources(env):
    cat = env.c.get(f"{API}/rules/catalog", headers=env.h["user-a"]).json()
    kinds = {k["kind"]: k for k in cat["kinds"]}
    assert kinds["deviation"]["fields"]["robust_z"] == "num" and kinds["deviation"]["available"] is True
    assert kinds["command"]["available"] is False and "abs_gte" in cat["operators"]["num"]
    assert {s["type"]: s["available"] for s in cat["step_types"]} == {
        "rule_match": True, "enrich_correlation": True, "enrich_summary": True, "model_review": True,
        "route_queue": True}
    assert [s["source_id"] for s in cat["sources"]] == ["src-1", "src-2"]
    assert cat["analyst_minutes_configured"] is False


# Workflows ---------------------------------------------------------------------------------------------------

def rule(e) -> str:
    return e.c.post(f"{API}/rules", json=definition(), headers=e.h["user-a"]).json()["rule_id"]


def workflow(e, rid, **over):
    steps = [{"id": "match", "type": "rule_match", "rule_id": rid, "revision": 1},
             {"id": "corr", "type": "enrich_correlation", "after": ["match"], "source_ids": ["src-1"],
              "subjects": "matched"},
             {"id": "review", "type": "model_review", "after": ["corr"], "task": "rules.review",
              "prompt_template": "tpl-1", "prompt_version": "1", "route": "prov-1"},
             {"id": "route", "type": "route_queue", "after": ["review"], "queue": "alert_review",
              "assignee": e.reviewer}]
    return {"name": "wf-1", "scope_id": e.scope, "steps": steps, **over}


def wf_validate(e, defn, user="user-a"):
    return e.c.post(f"{API}/rules/workflows/validate", json={"definition": defn}, headers=e.h[user])


def wf_create(e, defn, user="user-a"):
    return e.c.post(f"{API}/rules/workflows", json={"definition": defn}, headers=e.h[user])


def with_step(defn, i, **change):
    steps = [dict(s) for s in defn["steps"]]
    steps[i] = {**steps[i], **change}
    return {**defn, "steps": steps}


def test_valid_workflow_is_saved_as_a_hashed_draft(env):
    defn = workflow(env, rule(env))
    v = wf_validate(env, defn).json()
    assert v["valid"] and v["issues"] == [], v
    r = wf_create(env, defn)
    assert r.status_code == 201, r.json()
    rev = r.json()
    assert rev["state"] == "draft" and rev["content_hash"] == v["content_hash"] and rev["revision"] == 1
    assert [w["workflow_id"] for w in env.c.get(f"{API}/rules/workflows", headers=env.h["user-a"]).json()] == [
        rev["workflow_id"]]
    assert env.c.get(f"{API}/rules/workflows", headers=env.h["user-b"]).json() == []  # other case: not listed
    assert env.c.get(f"{API}/rules/workflows/{rev['workflow_id']}", headers=env.h["user-b"]).status_code == 404


def test_workflow_cycles_are_rejected_with_the_closing_edge(env):
    defn = with_step(workflow(env, rule(env)), 1, after=["match", "review"])  # corr <- review <- corr
    r = wf_create(env, defn)
    assert r.status_code == 422 and r.json()["code"] == "invalid_definition"
    found = r.json()["detail"]["issues"]
    cycle = [i for i in found if i["code"] == "cycle"]
    assert len(cycle) == 1 and cycle[0]["path"].startswith("steps.") and "corr" in cycle[0]["message"]
    self_loop = with_step(workflow(env, rule(env)), 2, after=["review"])
    assert issues(wf_validate(env, self_loop)) == {"steps.2.after.0": "cycle"}
    with env.db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM rule_workflows").fetchone()[0] == 0


def test_graph_rules_unit():
    base = {"name": "wf-1", "scope_id": "scope-1", "steps": [
        {"id": "a", "type": "rule_match", "rule_id": "rul-1", "revision": 1},
        {"id": "b", "type": "enrich_summary", "after": ["c"], "subjects": "matched"},
        {"id": "c", "type": "model_review", "after": ["b"], "task": "t", "prompt_template": "p",
         "prompt_version": "1", "route": "r"},
        {"id": "d", "type": "route_queue", "after": ["a", "x"], "queue": "alert_review"},
        {"id": "e", "type": "enrich_summary", "after": ["d"], "subjects": "matched"}]}
    got = {(i.path, i.code) for i in graph_issues(WorkflowDefinition.model_validate(base))}
    assert ("steps.3.after.1", "missing_step") in got and ("steps.4.after.0", "invalid_order") in got
    assert any(code == "cycle" for _, code in got)
    no_trigger = {**base, "steps": [{"id": "z", "type": "enrich_summary", "subjects": "matched"}]}
    got = {(i.path, i.code) for i in graph_issues(WorkflowDefinition.model_validate(no_trigger))}
    assert got == {("steps.0.after", "invalid_order"), ("steps", "missing_trigger")}


def test_unknown_step_types_and_missing_references_are_rejected(env):
    rid = rule(env)
    defn = workflow(env, rid)
    assert issues(wf_validate(env, with_step(defn, 2, type="run_script"))) == {"steps.2.type": "unknown_step_type"}
    assert issues(wf_validate(env, with_step(defn, 0, revision=7))) == {"steps.0.rule_id": "missing_rule"}
    assert issues(wf_validate(env, with_step(defn, 1, source_ids=["src-9"]))) == {
        "steps.1.source_ids.0": "missing_source"}
    assert issues(wf_validate(env, {**defn, "scope_id": "scope-none"}))["scope_id"] == "missing_scope"
    # a module that is not available
    env.app.state.registry = type(env.app.state.registry).resolve(
        settings=env.app.state.settings.model_copy(update={"enabled_modules": MODULES - {"correlation"}}))
    assert issues(wf_validate(env, defn)) == {"steps.1.type": "module_unavailable"}


def test_scope_expansion_is_rejected(env):
    rid = rule(env)
    defn = workflow(env, rid)
    assert issues(wf_validate(env, with_step(defn, 1, source_ids=["src-1", "src-2"]))) == {
        "steps.1.source_ids.1": "scope_expansion"}  # configured but outside the approved scope
    assert issues(wf_validate(env, with_step(defn, 1, subjects="all"))) == {"steps.1.subjects": "scope_expansion"}
    assert issues(wf_validate(env, with_step(defn, 3, assignee=env.outsider))) == {
        "steps.3.assignee": "scope_expansion"}  # not a reviewer of the scope's case
    wide = env.c.post(f"{API}/rules", json=definition(condition={"type": "fact", "kind": "deviation",
                                                                 "where": [src_test("src-2")]}),
                      headers=env.h["user-a"]).json()["rule_id"]
    assert issues(wf_validate(env, with_step(defn, 0, rule_id=wide))) == {"steps.0.rule_id": "scope_expansion"}
    assert wf_create(env, with_step(defn, 1, subjects="all")).status_code == 422
    # another case's scope is invisible: same answer as a missing one
    assert issues(wf_validate(env, defn, user="user-b"))["scope_id"] == "missing_scope"


def test_workflow_edits_invalidate_approval_and_approval_revalidates(env):
    defn = workflow(env, rule(env))
    rev = wf_create(env, defn).json()
    wid = rev["workflow_id"]
    base = f"{API}/rules/workflows/{wid}/revisions"
    approve = lambda n, h, user="approver-2": env.c.post(f"{base}/{n}/approve", json={"revision_hash": h},
                                                         headers=env.h[user])
    assert approve(1, rev["content_hash"]).json()["code"] == "invalid_state"
    assert env.c.post(f"{base}/1/propose", headers=env.h["user-a"]).json()["state"] == "proposed"
    assert approve(1, "sha256:other").json()["code"] == "hash_mismatch"
    # Sentinel M2: approvers cannot be case members (D-013); they read the definition, its hash and issues and
    # approve on scope existence alone, without any case content
    seen = env.c.get(f"{API}/rules/workflows/{wid}", headers=env.h["approver-1"])
    assert seen.status_code == 200 and seen.json()[0]["content_hash"] == rev["content_hash"]
    assert [w["workflow_id"] for w in env.c.get(f"{API}/rules/workflows", headers=env.h["approver-1"]).json()] == [wid]
    assert env.c.get(f"{API}/cases/{env.case}", headers=env.h["approver-1"]).status_code in (403, 404)
    assert env.c.get(f"{API}/rules/workflows/wfl-none", headers=env.h["approver-1"]).status_code == 404
    ok = approve(1, rev["content_hash"])
    assert ok.status_code == 200 and ok.json()["state"] == "approved"
    edited = env.c.post(base, json={"definition": with_step(defn, 1, subjects="scope")}, headers=env.h["user-a"])
    assert edited.status_code == 201 and edited.json()["revision"] == 2
    revs = env.c.get(f"{API}/rules/workflows/{wid}", headers=env.h["user-a"]).json()
    assert revs[0]["state"] == "superseded" and revs[0]["approvals"][0]["revoked_reason"] == "superseded"
    assert revs[1]["content_hash"] != revs[0]["content_hash"] and revs[1]["state"] == "draft"
    env.c.post(f"{base}/2/propose", headers=env.h["user-a"])
    assert approve(2, revs[0]["content_hash"]).json()["code"] == "hash_mismatch"
    # the scope expires before approval: the revision no longer validates and cannot be approved
    with env.db.transaction() as conn:
        conn.execute("UPDATE scopes SET valid_until = '2000-01-01T00:00:00.000000+00:00' WHERE id = ?", (env.scope,))
    refused = approve(2, revs[1]["content_hash"])
    assert refused.status_code == 409 and refused.json()["code"] == "invalid_definition"
    with env.db.transaction() as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE rule_workflow_revisions SET definition_json = '{}' WHERE workflow_id = ?", (wid,))


def test_author_cannot_approve_a_workflow(env):
    with env.db.transaction() as conn:
        uid = create_user(conn, "legacy-1", "testpass0001", {"analyst"})
        conn.execute("INSERT INTO user_roles (user_id, role) VALUES (?, 'approver')", (uid,))
        conn.execute("INSERT INTO case_members (case_id, user_id) VALUES (?, ?)", (env.case, uid))
        env.h["legacy-1"] = {"Authorization": f"Bearer {create_session(conn, uid, DAY)}"}
    rev = wf_create(env, workflow(env, rule(env)), user="legacy-1").json()
    base = f"{API}/rules/workflows/{rev['workflow_id']}/revisions/1"
    env.c.post(f"{base}/propose", headers=env.h["legacy-1"])
    r = env.c.post(f"{base}/approve", json={"revision_hash": rev["content_hash"]}, headers=env.h["legacy-1"])
    assert r.status_code == 403 and r.json()["code"] == "self_approval"


# Natural-language suggestions ----------------------------------------------------------------------------------

def test_suggestion_is_stored_only_as_a_testable_draft_with_its_issues(env):
    env.app.state.rules_config = RulesConfig(proposal=LIMITS)
    suggested = definition(condition={"type": "fact", "kind": "deviation", "where": [src_test("src-9")]})
    env.app.state.inference_factory = lambda conn, s: ScriptedInference(Script(final(suggested)))
    body = env.c.post(f"{API}/rules/proposals", json={"request": "request-1"}, headers=env.h["user-a"]).json()
    assert body["state"] == "complete", body
    rev = body["revision"]
    assert rev["origin"] == "model_proposal" and rev["state"] == "draft"
    assert {i["path"]: i["code"] for i in body["issues"]} == {"condition.where.0.value": "missing_source"}
    rid = rev["rule_id"]
    # testable: validation and replay work on the draft
    assert validate(env, rev["definition"]).json()["valid"] is False
    rp = env.c.post(f"{API}/rules/{rid}/revisions/1/replay", json={"job_ids": [env.job], "min_forecast_days": 1},
                    headers=env.h["user-a"])
    assert rp.status_code == 201
    # never proposed or approved from the suggestion
    assert env.c.post(f"{API}/rules/{rid}/revisions/1/propose",
                      headers=env.h["user-a"]).json()["code"] == "model_proposal_needs_analyst_revision"
    assert env.c.post(f"{API}/rules/{rid}/revisions/1/approve", json={"level": "shadow",
                                                                     "revision_hash": rev["content_hash"]},
                      headers=env.h["approver-1"]).json()["code"] == "invalid_state"


# Metrics -----------------------------------------------------------------------------------------------------

def replayed(e) -> tuple[str, str]:
    rid = rule(e)
    r = e.c.post(f"{API}/rules/{rid}/revisions/1/replay", json={"job_ids": [e.job], "min_forecast_days": 4},
                 headers=e.h["user-a"])
    return rid, r.json()["replay_id"]


def get_metrics(e, rid, rep, user="user-a"):
    return e.c.get(f"{API}/rules/{rid}/revisions/1/replays/{rep}/metrics", headers=e.h[user])


def test_metrics_report_matches_load_duplicates_and_unknown_analyst_time(env):
    rid, rep = replayed(env)
    m = get_metrics(env, rid, rep).json()
    assert (m["historical_matches"], m["would_alert"], m["duplicates"], m["cooled"]) == (3, 2, 0, 1)
    assert m["forecast"]["state"] == "available" and m["forecast"]["mean_per_day"] == 0.5
    assert len(m["days"]) == 4
    assert m["analyst_time"] == {"basis": "unknown", "minutes_per_alert": None, "reviewed_alerts": None,
                                 "historical_minutes": None, "expected_minutes_per_day": None,
                                 "reason": "no_reviewed_alerts_and_minutes_unset"}
    assert get_metrics(env, rid, rep, user="user-b").status_code == 404


def test_analyst_time_is_configured_when_set_and_measured_when_reviews_exist(env):
    rid, rep = replayed(env)
    env.app.state.rules_config = RulesConfig(analyst_minutes_per_alert=12.0)  # test value
    t = get_metrics(env, rid, rep).json()["analyst_time"]
    assert (t["basis"], t["minutes_per_alert"], t["historical_minutes"], t["expected_minutes_per_day"]) == (
        "configured", 12.0, 24.0, 6.0)
    # two reviewed alerts of this rule (rollout approval and activation inserted directly; 15C creates them)
    with env.db.transaction() as conn:
        rev = conn.execute("SELECT content_hash FROM rule_revisions WHERE rule_id = ?", (rid,)).fetchone()[0]
        approver = conn.execute("SELECT id FROM users WHERE username = 'approver-1'").fetchone()[0]
        author = conn.execute("SELECT id FROM users WHERE username = 'user-a'").fetchone()[0]
        aid = conn.execute("INSERT INTO rule_approvals (rule_id, revision, revision_hash, level, approver, "
                           "approved_at) VALUES (?, 1, ?, 'limited_rollout', ?, 'a')", (rid, rev, approver)).lastrowid
        conn.execute("INSERT INTO rule_rollout_approvals (approval_id, replay_id, shadow_runs, forecast_json, "
                     "case_ids_json, subject_refs_json, max_alerts_per_day) VALUES (?, 'rpl-1', 1, '{}', ?, '[]', 5)",
                     (aid, f'["{env.case}"]'))
        conn.execute("INSERT INTO rule_activations (id, rule_id, revision, approval_id, daily_ceiling, state, "
                     "activated_by, activated_at) VALUES ('act-1', ?, 1, ?, 5, 'active', ?, 'a')", (rid, aid, approver))
        for n, (created, closed) in enumerate((("2026-01-01T10:00:00.000000+00:00", "2026-01-01T10:20:00.000000+00:00"),
                                               ("2026-01-02T10:00:00.000000+00:00", "2026-01-02T10:40:00.000000+00:00"))):
            aid = f"alr-{n}"
            conn.execute("INSERT INTO alerts (id, case_id, job_id, author, reason, period_start, period_end, "
                         "evidence_json, rule_ref, mode, status, created_at, updated_at) VALUES (?, ?, ?, ?, 'r', "
                         "'a', 'b', '[]', ?, 'production', 'closed_valid', ?, ?)",
                         (aid, env.case, env.job, author, f"{rid}@1", created, closed))
            conn.execute("INSERT INTO audit (at, actor, action, object_type, object_id, outcome) VALUES "
                         "(?, ?, 'alert.status', 'alert', ?, 'in_review')", (created, author, aid))
            conn.execute("INSERT INTO audit (at, actor, action, object_type, object_id, outcome) VALUES "
                         "(?, ?, 'alert.status', 'alert', ?, 'closed_valid')", (closed, author, aid))
    t = get_metrics(env, rid, rep).json()["analyst_time"]
    assert (t["basis"], t["minutes_per_alert"], t["reviewed_alerts"], t["historical_minutes"]) == (
        "measured", 30.0, 2, 60.0)
    # measured only from alerts of the user's cases
    with env.db.transaction() as conn:
        conn.execute("DELETE FROM case_members WHERE case_id = ? AND user_id = "
                     "(SELECT id FROM users WHERE username = 'user-a')", (env.case,))
    with env.db.transaction() as conn:
        from argus.rules.metrics import review_minutes
        uid = conn.execute("SELECT id FROM users WHERE username = 'user-a'").fetchone()[0]
        assert review_minutes(conn, rid, uid) == []
