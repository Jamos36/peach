"""16B contextual assistant: POST /assistant/ask answers a question through a scoped 07B session (fixed tools,
frozen run scope), labels the answer a hypothesis, maps session citations to event references with source links,
reports every structured tool call (query inspection) including refusals, can be cancelled by its request id and
stores no transcript. Structural fixtures only (opaque tokens, inline rows; shared with test_discovery_api)."""

import asyncio
import logging
import threading
import time

import httpx
import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from test_discovery_api import API, LIMITS, TOKEN, at, db_text, make_env, window_call

from argus.api.assistant_routes import AssistantConfig
from argus.inference.config import ModelProvider
from argus.inference.scheduler import Scheduler
from argus.inference.service import Inference, RouteModel
from argus.settings import Settings

MODULES = frozenset({"file_export", "analytics", "discovery", "inference", "assistant"})
ASK = AssistantConfig(ask=LIMITS)
QUESTION = "question-zq-1"  # must never appear in logs or the database
ANSWER = "answer-zq-1"


class Script:
    def __init__(self, *steps):
        self.steps, self.n = list(steps), 0

    async def __call__(self, messages, info: AgentInfo) -> ModelResponse:
        step = self.steps[min(self.n, len(self.steps) - 1)]
        self.n += 1
        return ModelResponse(parts=list(step))


class AskInference(Inference):
    def __init__(self, script, scheduler=None, classes=("metadata", "event_fields", "free_text_content")):
        provider = ModelProvider(id="prov-1", kind="openai_compatible", base_url="http://llm-a.internal",
                                 assignments={"assistant.ask": "m-1"}, allowed_data_classes=classes)
        super().__init__(Settings(), [provider], scheduler=scheduler)
        self.script = script

    def open_route(self, route, *, timeout):
        return RouteModel(route, FunctionModel(self.script, model_name="m-1"), httpx.AsyncClient())


def answer(citations=("ev-1",), text=ANSWER) -> ToolCallPart:
    return ToolCallPart(tool_name="final_result", args={"answer": text, "citations": list(citations),
                                                        "uncertainty": "unc-1"})


def setup(tmp_path, modules=MODULES, config=ASK):
    e = make_env(tmp_path, modules=modules)
    e.app.state.assistant_config = config
    e.script = Script([window_call(3)], [answer(("ev-1", "ev-2"), f"{ANSWER} [ev-1]")])
    e.app.state.inference_factory = lambda conn, s: AskInference(e.script)
    return e


@pytest.fixture
def env(tmp_path):
    return setup(tmp_path)


def ask(e, *, job=True, user="user-a", headers=None, **context):
    body = {"case_id": e.case, "question": QUESTION, "context": context}
    if job:
        body["job_id"] = e.job
    return e.c.post(f"{API}/assistant/ask", json=body, headers={**e.h[user], **(headers or {})})


# Answer, citations and activity -----------------------------------------------------------------------------

def test_answer_is_a_hypothesis_with_citations_mapped_to_event_refs(env):
    r = ask(env)
    assert r.status_code == 200, r.json()
    v = r.json()
    assert v["state"] == "answer" and v["temporary"] is True
    a = v["answer"]
    assert a["label"] == "hypothesis" and a["text"] == f"{ANSWER} [ev-1]" and a["uncertainty"] == "unc-1"
    cites = {c["id"]: c for c in a["citations"]}
    assert set(cites) == {"ev-1", "ev-2"}
    assert {c["ref"]["raw_locator"] for c in cites.values()} == {"row:2", "row:3"}  # the day-3 rows of subj-a
    assert {c["status"] for c in cites.values()} == {"found"}
    assert all(c["link"]["source_id"] == "src-1" and c["link"]["raw_locator"] == c["ref"]["raw_locator"]
               for c in cites.values())
    assert v["scope"]["job_id"] == env.job and v["scope"]["source_ids"] == ["src-1"]
    assert v["usage"]["requests"] == 2 and v["model_provenance"]["prompt_version"] == "assistant.ask/1"
    assert TOKEN not in r.text  # record content never travels back in an answer view


def test_activity_shows_the_exact_structured_calls(env):
    (call,) = ask(env).json()["activity"]
    assert call["tool"] == "get_events" and call["outcome"] == "ok" and call["code"] is None
    args = call["arguments"]
    assert args["source_id"] == "src-1" and args["subject"] is None and args["cursor"] is None
    assert args["start"].startswith(at(3).date().isoformat()) and args["end"].startswith(at(4).date().isoformat())
    assert args["page_size"] == LIMITS.events_per_call
    assert call["events"] == 2 and call["event_ids"] == ["ev-1", "ev-2"] and call["truncated"] is False


def test_out_of_scope_arguments_are_refused_and_shown(env):
    env.script = Script([ToolCallPart(tool_name="get_events", args={
        "source_id": "src-9", "start": at(3).isoformat(), "end": at(4).isoformat()}),
        ToolCallPart(tool_name="get_counts", args={
            "source_id": "src-1", "start": at(-5).isoformat(), "end": at(4).isoformat()})],
        [window_call(3)], [answer()])
    v = ask(env).json()
    assert v["state"] == "answer"
    refused = [c for c in v["activity"] if c["outcome"] == "refused"]
    assert [(c["tool"], c["code"], c["arguments"]["source_id"]) for c in refused] == [
        ("get_events", "source_out_of_scope", "src-9"), ("get_counts", "interval_out_of_scope", "src-1")]
    assert all(c["events"] is None for c in refused)


def test_repeated_refusals_stop_the_session_and_keep_the_activity(env):
    bad = ToolCallPart(tool_name="get_events", args={"source_id": "src-9", "start": at(3).isoformat(),
                                                     "end": at(4).isoformat()})
    env.script = Script([bad], [bad], [bad], [bad], [answer()])
    v = ask(env).json()
    assert (v["state"], v["reason"], v["answer"]) == ("refused", "scope_expansion_refused", None)
    assert [c["code"] for c in v["activity"]] == ["source_out_of_scope"] * (LIMITS.scope_violations + 1)


def test_window_narrows_the_scope_and_must_lie_inside_the_run(env):
    window = {"start": at(5).isoformat(), "end": at(6).isoformat()}
    v = ask(env, window=window).json()
    assert v["scope"]["interval"]["start"].startswith(at(5).date().isoformat())
    assert v["activity"][0]["code"] == "interval_out_of_scope"  # day 3 is outside the narrowed window
    wide = ask(env, window={"start": at(-1).isoformat(), "end": at(2).isoformat()})
    assert wide.status_code == 422 and wide.json()["code"] == "window_out_of_scope"


# Gates and states -------------------------------------------------------------------------------------------

def test_without_a_run_the_assistant_asks_for_one(env):
    v = ask(env, job=False).json()
    assert (v["state"], v["reason"]) == ("clarification", "run_required")
    assert env.script.n == 0


def test_other_case_and_unknown_finding_are_404(env):
    assert ask(env, user="user-b").status_code == 404
    other = env.c.post(f"{API}/cases", json={"title": "case-2"}, headers=env.h["user-a"]).json()["case_id"]
    r = env.c.post(f"{API}/assistant/ask", json={"case_id": other, "job_id": env.job, "question": QUESTION},
                   headers=env.h["user-a"])
    assert r.status_code == 404
    assert ask(env, finding_id="fnd-missing").status_code == 404
    assert env.script.n == 0


def test_unavailable_states_are_reported_without_a_model_call(tmp_path):
    e = setup(tmp_path, config=AssistantConfig())
    assert (ask(e).json()["state"], ask(e).json()["reason"]) == ("unavailable", "ask_unset")
    e.app.state.assistant_config = None
    assert ask(e).json()["reason"] == "config_unset"
    e.app.state.assistant_config = AssistantConfig(ask=LIMITS)
    with e.db.transaction() as conn:
        conn.execute("DELETE FROM checkpoints WHERE job_id = ?", (e.job,))
    assert (ask(e).json()["state"], ask(e).json()["reason"]) == ("unavailable", "run_data_expired")
    assert e.script.n == 0


def test_module_unavailable(tmp_path):
    e = setup(tmp_path, modules=MODULES - {"assistant"})
    assert (ask(e).json()["state"], ask(e).json()["reason"]) == ("unavailable", "module_unavailable")


def test_unrouted_model_is_unavailable(env):
    env.app.state.inference_factory = lambda conn, s: Inference(s, [])
    v = ask(env).json()
    assert (v["state"], v["reason"]) == ("unavailable", "route_not_configured")


# Cancel -----------------------------------------------------------------------------------------------------

def test_pending_answer_can_be_cancelled_by_its_owner(env):
    started = threading.Event()

    async def slow(messages, info):
        started.set()
        await asyncio.sleep(30)
        return ModelResponse(parts=[])

    sched = Scheduler()
    env.app.state.inference_scheduler = sched
    env.app.state.inference_factory = lambda conn, s: AskInference(slow, scheduler=sched)
    result = {}
    t = threading.Thread(target=lambda: result.update(r=ask(env, headers={"Inference-Request-Id": "req-1"})))
    t0 = time.monotonic()
    t.start()
    assert started.wait(10)
    other = env.c.post(f"{API}/inference/requests/req-1/cancel", headers=env.h["user-b"])
    assert other.json()["cancelled"] == 0
    assert env.c.post(f"{API}/inference/requests/req-1/cancel", headers=env.h["user-a"]).json()["cancelled"] == 1
    t.join(10)
    assert time.monotonic() - t0 < 10
    v = result["r"].json()
    assert (v["state"], v["reason"], v["answer"]) == ("cancelled", "inference_cancelled", None)


# Temporary by default ---------------------------------------------------------------------------------------

def test_no_transcript_is_stored_and_logs_omit_question_and_answer(env, caplog):
    caplog.set_level(logging.DEBUG)
    assert ask(env).json()["state"] == "answer"
    stored = db_text(env)
    assert QUESTION not in stored and ANSWER not in stored and "unc-1" not in stored
    assert "assistant.ask" in stored  # the audit records that a question was asked, not what
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert QUESTION not in logged and ANSWER not in logged


def test_finding_context_selects_its_run_and_is_named_to_the_model(tmp_path):
    from test_discovery_challenge_api import keep
    from test_discovery_challenge_api import setup as finding_env

    e = finding_env(tmp_path, modules=MODULES)
    fid = keep(e)
    e.app.state.assistant_config = ASK
    seen = []

    async def model(messages, info):
        seen.append(str(messages[0]))
        return ModelResponse(parts=[answer(())])

    e.app.state.inference_factory = lambda conn, s: AskInference(model)
    r = e.c.post(f"{API}/assistant/ask", json={"case_id": e.case, "question": QUESTION, "context": {"finding_id": fid}},
                 headers=e.h["user-a"])
    v = r.json()
    assert v["state"] == "answer", v
    assert (v["scope"]["job_id"], v["scope"]["finding_id"]) == (e.job, fid)
    assert fid in seen[0] and QUESTION in seen[0]
    other = e.c.post(f"{API}/assistant/ask", json={"case_id": e.case, "job_id": "job-other", "question": QUESTION,
                                                   "context": {"finding_id": fid}}, headers=e.h["user-a"])
    assert other.status_code == 404


# Analyst text (M7) --------------------------------------------------------------------------------------------

def test_question_is_declared_free_text_and_redacted_before_the_model(env):
    """The analyst's question is free text: it is declared `free_text_content` and redacted like record text
    (invisible characters stripped first, secrets removed, other identifiers pseudonymized)."""
    seen = []

    async def model(messages, info):
        seen.append(str(messages[0]))
        return ModelResponse(parts=[answer(())])

    zwsp, secret = chr(0x200B), "pw-x9q7z"
    question = f"{QUESTION} pass{zwsp}word={secret} other.person@corp.example"
    env.app.state.inference_factory = lambda conn, s: AskInference(model)
    body = {"case_id": env.case, "job_id": env.job, "question": question, "context": {}}
    assert env.c.post(f"{API}/assistant/ask", json=body, headers=env.h["user-a"]).json()["state"] == "answer"
    assert QUESTION in seen[0] and secret not in seen[0] and "other.person" not in seen[0]
    assert zwsp not in seen[0] and "\\u200b" not in seen[0] and "[redacted-secret]" in seen[0]

    env.app.state.inference_factory = lambda conn, s: AskInference(model, classes=("metadata", "event_fields"))
    v = env.c.post(f"{API}/assistant/ask", json=body, headers=env.h["user-a"]).json()
    assert (v["state"], v["reason"]) == ("failed", "data_class_not_allowed") and len(seen) == 1
