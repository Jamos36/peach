"""16A assistant plans: request -> typed PlanDraft (no query text in the schema) -> id validation -> in-scope
proposal with a shared-service estimate, cost and delta, or a scope-change proposal with the exact delta; launch
only with the proposal's token and the unmodified plan. Structural fixtures only (opaque tokens, a few inline rows
in a tmp file export)."""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from test_runs_single_source import DEFINITION, ROWS, Spy, approved_scope, iv

from argus.api.assistant_routes import AssistantConfig
from argus.app import create_app
from argus.assistant.plans import PlanDraft, ProposedPlan, plan_hash
from argus.auth import create_session, create_user
from argus.db import SourceConfig, save_source
from argus.inference.config import ModelProvider
from argus.inference.service import Inference, Limits, RouteModel
from argus.settings import Settings

API = "/api/v1"
DAY = timedelta(days=1)
LIMITS = Limits(requests=3, output_retries=1, tool_calls=0, total_tokens=None, timeout_seconds=5)  # test values
MODULES = frozenset({"file_export", "inference", "assistant"})


class Script:
    """Scripted model: returns each step in turn and records the prompts it was sent."""

    def __init__(self, *steps):
        self.steps, self.n, self.seen = list(steps), 0, []

    async def __call__(self, messages, info: AgentInfo) -> ModelResponse:
        self.seen.append(json.dumps([m.model_dump(mode="json") if hasattr(m, "model_dump") else str(m)
                                     for m in messages], default=str))
        step = self.steps[min(self.n, len(self.steps) - 1)]
        self.n += 1
        return ModelResponse(parts=[ToolCallPart(tool_name="final_result", args=step)])


class ScriptedInference(Inference):
    def __init__(self, script, assignments=None, classes=("metadata", "identity", "free_text_content")):
        provider = ModelProvider(id="prov-1", kind="openai_compatible", base_url="http://llm-a.internal",
                                 assignments=assignments if assignments is not None else {"assistant.plan": "m-1"},
                                 allowed_data_classes=classes)
        super().__init__(Settings(), [provider])
        self.script = script

    def open_route(self, route, *, timeout):
        return RouteModel(route, FunctionModel(self.script, model_name="m-1"), httpx.AsyncClient())


def make_env(tmp_path, modules=MODULES):
    original = tmp_path / "exports" / "export.csv"
    original.parent.mkdir()
    original.write_text("ts,subj,res,act,eid\n" + "".join(f"{t},{u},{r},act-1,ev-{i}\n"
                                                         for i, (t, u, r) in enumerate(ROWS)))
    (tmp_path / "config" / "sources").mkdir(parents=True)
    (tmp_path / "config" / "sources" / "def-1.json").write_text(json.dumps(DEFINITION))
    s = Settings(state_dir=tmp_path / "state", scratch_dir=tmp_path / "scratch", config_dir=tmp_path / "config",
                 import_dir=tmp_path / "exports", worker_in_process=False, enabled_modules=modules,
                 scratch_quota_bytes=1_000_000, scratch_total_bytes=10_000_000, pipeline_memory_bytes=50_000_000,
                 pipeline_batch_rows=50)
    app = create_app(s)
    app.state.adapter_factory = Spy()
    app.state.assistant_config = AssistantConfig(plan=LIMITS)
    tokens = {}
    with app.state.db.transaction() as conn:
        create_user(conn, "admin-1", "testpass0001", {"admin"})
        for name, roles in (("user-a", {"analyst"}), ("user-b", {"analyst"}), ("approver-1", {"approver"})):
            uid = create_user(conn, name, "testpass0001", roles)
            tokens[name] = {"Authorization": f"Bearer {create_session(conn, uid, timedelta(hours=1))}"}
        for sid in ("src-1", "src-2"):
            save_source(conn, SourceConfig(id=sid, kind="file_export", name=f"source-{sid}", read_only=True, options={
                "path": str(original), "definition": "def-1", "subject_identity": "direct"}))
    c = TestClient(app)
    case = c.post(f"{API}/cases", json={"title": "case-1"}, headers=tokens["user-a"]).json()["case_id"]
    e = type("Env", (), {})()
    e.c, e.app, e.s, e.spy, e.h, e.case = c, app, s, app.state.adapter_factory, tokens, case
    e.scope = approved_scope(e)  # subj-a, src-1, days 0-3
    return e


@pytest.fixture
def env(tmp_path):
    return make_env(tmp_path)


def draft(e, **kw) -> dict:
    return {"case_id": e.case, "subject_ids": ["subj-a"], "source_ids": ["src-1"], "interval": iv(0, 2),
            "purpose": "purpose-1", **kw}


def ask(e, *steps, request="request-1", user="user-a"):
    script = Script(*steps)
    e.app.state.inference_factory = lambda conn, s: ScriptedInference(script)
    r = e.c.post(f"{API}/assistant/plan", json={"case_id": e.case, "request": request}, headers=e.h[user])
    assert r.status_code == 200, r.json()
    return r.json(), script


def launch(e, proposal, key="key-1", user="user-a", plan=None, token=None):
    body = {"launch_token": token or proposal["launch_token"], "plan": plan or proposal["plan"]}
    return e.c.post(f"{API}/assistant/plan/{proposal['proposal_id']}/launch", json=body,
                    headers={**e.h[user], "Idempotency-Key": key})


def count(e, table) -> int:
    with e.app.state.db.transaction() as conn:
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


# In scope ------------------------------------------------------------------------------------------------------

def test_in_scope_request_gives_typed_plan_estimate_delta_and_launches_once(env):
    view, script = ask(env, draft(env, budgets={"max_rows": 2}))
    assert view["state"] == "proposal", view
    p = view["proposal"]
    assert p["outcome"] == "in_scope" and p["launch_token"]
    plan = p["plan"]
    assert (plan["scope_id"], plan["subject_ids"], plan["source_ids"], plan["modules"], plan["test"]) == (
        env.scope, ["subj-a"], ["src-1"], ["core"], True)
    assert {k: datetime.fromisoformat(v) for k, v in plan["interval"].items()} == {
        k: datetime.fromisoformat(v) for k, v in iv(0, 2).items()}
    assert p["plan_hash"] == plan_hash(ProposedPlan.model_validate(plan))
    # scope delta: nothing beyond the approved scope
    assert p["scope_delta"]["base_scope_id"] == env.scope and p["scope_delta"]["reasons"] == []
    assert p["scope_delta"]["added_subject_ids"] == [] and p["scope_delta"]["interval_after"] is None
    # cost: measured by the shared estimate (subj-a has 3 rows on days 0-1), unknowns listed, tokens unknown
    cost = p["cost"]
    assert (cost["rows"], cost["windows"], cost["queries"], cost["tokens"]) == (3, 2, None, None)
    assert set(cost["unknown"]) == {"queries", "tokens"}
    assert [w["code"] for w in cost["sources"][0]["warnings"]] == ["rows_over_budget"]
    # diff vs the wizard defaults
    assert [c["field"] for c in p["changes"]] == ["budgets"] and p["changes"][0]["proposed"] == {"max_rows": 2}
    # the model saw ids and names only: no record content
    assert "res-1" not in script.seen[0] and "ev-0" not in script.seen[0] and "subj-a" in script.seen[0]
    # nothing but the typed plan is stored: no request text, no token
    with env.app.state.db.transaction() as conn:
        stored = conn.execute("SELECT * FROM assistant_proposals").fetchone()
    assert "request-1" not in stored["proposal_json"] and p["launch_token"] not in stored["proposal_json"]

    r = launch(env, p)
    assert r.status_code == 201, r.json()
    inv = r.json()
    assert (inv["state"], inv["kind"], inv["plan"]["scope_ref"], inv["plan"]["subject_ids"]) == (
        "queued", "investigation.planned", env.scope, ["subj-a"])
    assert inv["plan"]["budgets"]["max_rows"] == 2 and inv["plan"]["purpose"] == "purpose-1"
    again = launch(env, p)
    assert again.status_code == 200 and again.json()["job_id"] == inv["job_id"]
    assert launch(env, p, key="key-2").json()["code"] == "proposal_launched"
    assert count(env, "jobs") == 1


def test_launch_requires_the_token_and_the_unmodified_plan(env):
    p = ask(env, draft(env))[0]["proposal"]
    assert launch(env, p, token="other-token").json()["code"] == "launch_token_invalid"
    for change in ({"subject_ids": ["subj-a", "subj-b"]}, {"interval": iv(0, 3)}, {"test": False},
                   {"budgets": {"max_rows": 10}}, {"source_ids": ["src-2"]}):
        r = launch(env, p, plan={**p["plan"], **change})
        assert (r.status_code, r.json()["code"]) == (409, "plan_modified"), change
    assert launch(env, p, user="user-b").status_code == 404  # not their proposal (and not a case member)
    r = env.c.post(f"{API}/assistant/plan/{p['proposal_id']}/launch",
                   json={"launch_token": p["launch_token"], "plan": p["plan"]}, headers=env.h["user-a"])
    assert r.json()["code"] == "idempotency_key_required"
    assert count(env, "jobs") == 0


def test_expired_proposal_cannot_launch(env):
    p = ask(env, draft(env))[0]["proposal"]
    with env.app.state.db.transaction() as conn:
        conn.execute("UPDATE assistant_proposals SET expires_at = '2000-01-01T00:00:00.000000+00:00'")
    r = launch(env, p)
    assert (r.status_code, r.json()["code"]) == (410, "proposal_expired") and count(env, "jobs") == 0


def test_launch_is_gated_again_when_the_scope_expired(env):
    p = ask(env, draft(env))[0]["proposal"]
    with env.app.state.db.transaction() as conn:
        conn.execute("UPDATE scopes SET valid_until = '2000-01-01T00:00:00.000000+00:00'")
    r = launch(env, p)
    assert (r.status_code, r.json()["code"]) == (403, "scope_expired") and count(env, "jobs") == 0


# Outside the approved scope ------------------------------------------------------------------------------------

def test_extra_accounts_produce_a_scope_change_with_the_exact_delta_and_no_launch(env):
    view, _ = ask(env, draft(env, subject_ids=["subj-a", "subj-b"], interval=iv(0, 5)),
                  request="request-1 subj-b")  # the analyst named the extra account
    assert view["state"] == "proposal", view
    p = view["proposal"]
    assert p["outcome"] == "scope_change" and p["launch_token"] is None and p["cost"] is None
    d = p["scope_delta"]
    assert d["base_scope_id"] == env.scope and d["added_subject_ids"] == ["subj-b"] and d["added_source_ids"] == []
    assert d["interval_before"] is None
    assert datetime.fromisoformat(d["interval_after"]["start"]) == datetime.fromisoformat(iv(3, 2)["start"])
    assert datetime.fromisoformat(d["interval_after"]["end"]) == datetime.fromisoformat(iv(3, 2)["end"])
    assert d["reasons"] == ["subject_out_of_scope", "interval_out_of_scope"]
    assert env.spy.calls == []  # no source contacted outside the approved scope
    # no launch: there is no token, and any token is refused
    r = launch(env, p, token="any-token")
    assert (r.status_code, r.json()["code"]) == (409, "scope_change_required")
    # the normal scope request flow: exactly the plan's subjects, sources and interval, pending approval
    valid = (datetime.now(UTC) + DAY).isoformat()
    r = env.c.post(f"{API}/assistant/plan/{p['proposal_id']}/request-scope", json={"valid_until": valid},
                   headers=env.h["user-a"])
    assert r.status_code == 201, r.json()
    scope = r.json()
    assert (scope["status"], scope["subject_ids"], scope["source_ids"], scope["approved_by"]) == (
        "pending", ["subj-a", "subj-b"], ["src-1"], None)
    assert datetime.fromisoformat(scope["interval"]["end"]) == datetime.fromisoformat(iv(0, 5)["end"])
    again = env.c.post(f"{API}/assistant/plan/{p['proposal_id']}/request-scope", json={"valid_until": valid},
                       headers=env.h["user-a"])
    assert again.status_code == 200 and again.json()["scope_id"] == scope["scope_id"]
    assert count(env, "jobs") == 0 and count(env, "scopes") == 2


def test_extra_source_and_no_approved_scope(env, tmp_path):
    view, _ = ask(env, draft(env, source_ids=["src-1", "src-2"]))
    d = view["proposal"]["scope_delta"]
    assert view["proposal"]["outcome"] == "scope_change" and d["added_source_ids"] == ["src-2"]
    with env.app.state.db.transaction() as conn:
        conn.execute("UPDATE scopes SET approved_by = NULL, approved_at = NULL")
    view, _ = ask(env, draft(env))
    d = view["proposal"]["scope_delta"]
    assert view["proposal"]["outcome"] == "scope_change" and d["base_scope_id"] is None
    assert d["reasons"] == ["no_approved_scope"] and env.spy.calls == []


# Validation ----------------------------------------------------------------------------------------------------

def test_unknown_ids_are_rejected_and_nothing_is_stored(env):
    view, _ = ask(env, draft(env, subject_ids=["subj-a", "subj-zz"], source_ids=["src-9"]))
    assert view["state"] == "rejected" and view["proposal"] is None
    assert {r["code"]: r["ids"] for r in view["rejected"]} == {"unknown_source": ["src-9"],
                                                               "unknown_subject": ["subj-zz"]}
    view, _ = ask(env, draft(env, scope_id="scope-unknown"))
    assert view["rejected"] == [{"code": "unknown_scope", "ids": ["scope-unknown"]}]
    view, _ = ask(env, draft(env, case_id="case-other"))
    assert view["rejected"] == [{"code": "case_mismatch", "ids": ["case-other"]}]
    view, _ = ask(env, draft(env, modules=["analytics"]))
    assert view["rejected"] == [{"code": "module_unavailable", "ids": ["analytics"]}]
    assert count(env, "assistant_proposals") == 0 and env.spy.calls == []


def test_missing_fields_ask_for_clarification(env):
    view, _ = ask(env, {"case_id": env.case, "subject_ids": ["subj-a"]})
    assert view["state"] == "clarification" and view["missing"] == ["sources", "interval", "purpose"]
    assert count(env, "assistant_proposals") == 0


def test_schema_has_no_query_text_and_extra_fields_fail_validation(env):
    fields = set(PlanDraft.model_fields)
    assert fields == {"case_id", "scope_id", "subject_ids", "source_ids", "interval", "modules", "analysis_mode",
                      "budgets", "retention", "test", "purpose"}
    for extra in ({"query": "q-1"}, {"budgets": {"query": "q-1"}}, {"interval": {**iv(0, 1), "filter": "f-1"}}):
        with pytest.raises(ValidationError):
            PlanDraft.model_validate(draft(env, **extra))
    with pytest.raises(ValidationError):  # ids are opaque tokens, not expressions
        PlanDraft.model_validate(draft(env, subject_ids=["subj-a OR 1=1"]))
    # a model that insists on adding query text never yields a plan
    view, _ = ask(env, draft(env, query="q-1"))
    assert (view["state"], view["reason"]) == ("failed", "invalid_model_output")
    assert count(env, "assistant_proposals") == 0 and env.spy.calls == []


def test_non_member_cannot_ask_for_a_case(env):
    r = env.c.post(f"{API}/assistant/plan", json={"case_id": env.case, "request": "request-1"},
                   headers=env.h["user-b"])
    assert r.status_code == 404


# Unavailable inference: the wizard still works ------------------------------------------------------------------

def wizard(e, key="wiz-1"):
    body = {"case_id": e.case, "scope_id": e.scope, "subject_id": "subj-a", "source_id": "src-1",
            "reason": "reason-a", "interval": iv(0, 3), "budgets": {}}
    est = e.c.post(f"{API}/investigations/estimate", json=body, headers=e.h["user-a"])
    run = e.c.post(f"{API}/investigations/launch", json=body, headers={**e.h["user-a"], "Idempotency-Key": key})
    return est, run


def test_inference_unavailable_reports_unavailable_and_the_wizard_is_unaffected(tmp_path):
    e = make_env(tmp_path, frozenset({"file_export"}))
    r = e.c.post(f"{API}/assistant/plan", json={"case_id": e.case, "request": "request-1"}, headers=e.h["user-a"])
    assert r.json() == {"state": "unavailable", "reason": "module_unavailable", "missing": [], "rejected": [],
                        "proposal": None}
    est, run = wizard(e)
    assert est.status_code == 200 and est.json()["rows"] == 4
    assert run.status_code == 201 and run.json()["kind"] == "investigation.single_source"


def test_unconfigured_route_or_config_reports_unavailable(env):
    env.app.state.inference_factory = lambda conn, s: ScriptedInference(Script(draft(env)), assignments={})
    r = env.c.post(f"{API}/assistant/plan", json={"case_id": env.case, "request": "request-1"}, headers=env.h["user-a"])
    assert (r.json()["state"], r.json()["reason"]) == ("unavailable", "route_not_configured")
    env.app.state.assistant_config = None
    r = env.c.post(f"{API}/assistant/plan", json={"case_id": env.case, "request": "request-1"}, headers=env.h["user-a"])
    assert (r.json()["state"], r.json()["reason"]) == ("unavailable", "config_unset")
    est, run = wizard(env)
    assert est.status_code == 200 and run.status_code == 201


def test_request_and_case_title_are_declared_and_redacted_before_the_model(env):
    """M7: the plan request carries analyst free text, the case title and subject ids: it declares identity and
    free_text_content, and analyst text is redacted (invisible characters stripped first) before it is sent."""
    zwsp, secret = chr(0x200B), "pw-x9q7z"
    with env.app.state.db.transaction() as conn:
        conn.execute("UPDATE cases SET title = ? WHERE id = ?", (f"case-1 to{zwsp}ken={secret}", env.case))
    view, script = ask(env, draft(env), request=f"request-1 subj-a pass{zwsp}word={secret}")
    assert view["state"] == "proposal", view
    assert secret not in script.seen[0] and zwsp not in script.seen[0] and "\\u200b" not in script.seen[0]
    assert "request-1 subj-a" in script.seen[0] and "case-1" in script.seen[0]

    script = Script(draft(env))
    env.app.state.inference_factory = lambda conn, s: ScriptedInference(script, classes=("metadata",))
    r = env.c.post(f"{API}/assistant/plan", json={"case_id": env.case, "request": "request-1"}, headers=env.h["user-a"])
    assert r.json()["reason"] == "data_class_not_allowed" and script.seen == []
