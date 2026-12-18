"""07C with jobs: spent inference budget survives resume, background review is idempotent across resumes, the
interactive route shares the job budget and can be cancelled, usage is exposed per route, and with the model
offline the timeline and statistics answer normally with the review shown unavailable.

Structural fixtures only (opaque tokens, inline rows); models are scripted or emulated transports.
"""

import asyncio
import threading
import time

import httpx
import pytest
from _worker_support import Clock, job, make_db, queued_job, requeue, window
from _worker_support import settings as worker_settings
from pydantic_ai.messages import ModelResponse
from test_discovery_api import (
    ANALYTICS,
    API,
    CONFIG,
    ScriptedInference,
    candidates,
    dev,
    make_env,
    reviewed,
    save,
)
from test_inference_service import Out, Server, completion, provider

from argus.analytics.store import store
from argus.contracts import RunPlan
from argus.discovery.background import review_job, with_review
from argus.inference.config import ModelProvider
from argus.inference.errors import InferenceBudgetExhausted
from argus.inference.scheduler import CallContext, JobBudget, Scheduler, UsageLedger, run_for_job
from argus.inference.scoped import open_scope
from argus.inference.service import Inference, Limits
from argus.pipeline import KIND as PIPELINE_KIND
from argus.settings import Settings
from argus.worker import BudgetExhausted, JobPaused, Outcome, Runner, Worker

LIMITED = {"max_concurrent": 2, "max_queued": 4}
HOST = "llm-a.internal"


def limited(svc: Inference) -> Inference:
    svc.providers = tuple(p.model_copy(update=LIMITED) for p in svc.providers)
    return svc


def usage_rows(db, job_id) -> dict[str, int]:
    with db.transaction() as conn:
        return dict(conn.execute("SELECT name, amount FROM job_usage WHERE job_id = ? AND name LIKE 'inference_%' "
                                 "AND name NOT LIKE 'inference_route|%'", (job_id,)).fetchall())


def set_budget(db, job_id, **budgets) -> None:
    with db.transaction() as conn:
        plan = RunPlan.model_validate_json(conn.execute("SELECT plan_json FROM jobs WHERE id = ?",
                                                        (job_id,)).fetchone()[0])
        new = RunPlan.model_validate({**plan.model_dump(mode="json"), "budgets": budgets, "config_hash": ""})
        conn.execute("UPDATE jobs SET plan_json = ? WHERE id = ?", (new.model_dump_json(), job_id))


# Spent budget across resume (worker) -----------------------------------------------------------------------

def test_spent_inference_budget_survives_resume(tmp_path):
    s = worker_settings(tmp_path, egress_allowlist={HOST}, egress_http_allowlist={HOST})
    db = make_db(s)
    job_id = queued_job(db)
    server = Server(llm_a=[(200, completion({"label": "tok-a", "n": 1}))])  # 7 measured tokens per answer
    sched = Scheduler()
    svc = Inference(s, [provider(secret_ref=None, **LIMITED)], transport=httpx.MockTransport(server), scheduler=sched)
    attempts = []

    def run(ctx):
        attempts.append(ctx.attempt)
        call = CallContext.background(ctx.job_id, UsageLedger(db, ctx.job_id, JobBudget(tokens=10)))

        async def infer():
            return await svc.run_structured("task.x", Out, ["p"], {"metadata"}, limits(), prompt_version="t/1",
                                            call=call)

        if not ctx.is_committed(window(0)):
            ctx.commit_window(window(0), {"rows": 1})
        try:
            run_for_job(sched, ctx.job_id, lambda: ctx.cancelled, infer, poll_seconds=1)
        except InferenceBudgetExhausted:
            raise BudgetExhausted("inference_budget_exhausted") from None
        raise JobPaused("paused")  # first attempt stops after spending

    w = Worker(s, db, runners={"test-windows": Runner(run=run, needs_scratch=False)}, clock=Clock())
    assert w.startup()
    w.run_once()
    assert job(db, job_id)["state"] == "paused"
    spent_first = usage_rows(db, job_id)
    assert spent_first["inference_input_tokens"] + spent_first["inference_output_tokens"] == 7
    requeue(db, job_id)
    w.run_once()
    row = job(db, job_id)
    assert row["state"] == "partial" and row["error_code"] == "inference_budget_exhausted"
    spent = usage_rows(db, job_id)
    assert spent["inference_requests"] == 2  # never reset: 7 + the capped second call
    assert spent["inference_input_tokens"] + spent["inference_output_tokens"] == 14
    requeue_count = len(server.seen)
    with pytest.raises(InferenceBudgetExhausted):  # a third attempt is refused before any request
        asyncio.run(svc.run_structured("task.x", Out, ["p"], {"metadata"}, limits(), prompt_version="t/1",
                                       call=CallContext.background(job_id, UsageLedger(db, job_id,
                                                                                       JobBudget(tokens=10)))))
    assert len(server.seen) == requeue_count


def limits() -> Limits:
    return Limits(requests=2, output_retries=0, tool_calls=0, total_tokens=None, timeout_seconds=5)


# Background review: idempotent across resume ---------------------------------------------------------------

@pytest.fixture
def env(tmp_path):
    e = make_env(tmp_path)
    store(e.db, e.job, ANALYTICS, (dev(3, 4.0), dev(4, 3.5), dev(6, 1.0), dev(8, 9.0)))
    e.sched = Scheduler()
    return e


def background(e, script=None, budget=None):
    svc = limited(ScriptedInference(script or e.script))
    svc.scheduler = e.sched
    with e.db.transaction() as conn:
        row = conn.execute("SELECT case_id, plan_json FROM jobs WHERE id = ?", (e.job,)).fetchone()
    plan = RunPlan.model_validate_json(row["plan_json"])

    def opener():
        with e.db.transaction() as conn:
            return open_scope(conn, plan, row["case_id"], e.app.state.settings, factory=e.app.state.adapter_factory,
                              job_id=e.job)

    call = CallContext.background(e.job, UsageLedger(e.db, e.job, budget or JobBudget.from_plan(plan)))
    return asyncio.run(review_job(e.db, e.job, CONFIG, svc, opener, call))


def review_rows(e) -> int:
    with e.db.transaction() as conn:
        return conn.execute("SELECT count(*) FROM discovery_reviews WHERE job_id = ?", (e.job,)).fetchone()[0]


def test_repeated_background_review_after_resume_returns_stored(env):
    first = background(env)
    assert (first.state, first.reviewed, first.reused) == ("available", 1, 0)
    calls, spent = env.script.n, usage_rows(env.db, env.job)
    assert calls > 0 and spent["inference_requests"] > 0
    second = background(env)  # a resumed attempt
    assert (second.reviewed, second.reused) == (0, 1)
    assert env.script.n == calls and usage_rows(env.db, env.job) == spent and review_rows(env) == 1
    # The interactive route returns the same stored review without a model call.
    cid = candidates(env).json()["candidates"][0]["candidate"]["candidate_id"]
    rv = reviewed(env, cid).json()
    assert rv["state"] == "complete" and env.script.n == calls and env.calls == 0
    # Keeping a finding twice with the same key (a retried request) creates one finding.
    a, b = save(env, cid, claims=[0]), save(env, cid, claims=[0])
    assert (a.status_code, b.status_code) == (201, 200) and a.json()["finding"] == b.json()["finding"]


def test_background_review_through_the_worker_resumes_without_a_new_call(env):
    s = env.app.state.settings
    attempts = []

    def inner(ctx):
        return Outcome.complete()

    def svc_factory(conn):
        svc = limited(ScriptedInference(env.script))
        svc.scheduler = env.sched
        return svc

    reviewing = with_review(Runner(run=inner, needs_scratch=False), env.db, s, config=lambda: CONFIG,
                            inference=svc_factory, factory=env.app.state.adapter_factory, scheduler=env.sched,
                            poll_seconds=0.05)

    def outer(ctx):
        attempts.append(ctx.attempt)
        out = reviewing.run(ctx)
        if len(attempts) == 1:
            raise JobPaused("paused")  # stopped after the review was stored
        return out

    w = Worker(s, env.db, runners={PIPELINE_KIND: Runner(run=outer, needs_scratch=False)})
    assert w.startup()
    w.run_once()
    assert job(env.db, env.job)["state"] == "paused"
    calls, spent = env.script.n, usage_rows(env.db, env.job)
    requeue(env.db, env.job)
    w.run_once()
    assert job(env.db, env.job)["state"] == "complete"
    assert env.script.n == calls and usage_rows(env.db, env.job) == spent and review_rows(env) == 1


def test_background_budget_exhaustion_makes_the_job_partial(env):
    set_budget(env.db, env.job, max_tokens=1)
    s = env.app.state.settings

    def svc_factory(conn):
        svc = limited(ScriptedInference(env.script))
        svc.scheduler = env.sched
        return svc

    runner = with_review(Runner(run=lambda ctx: Outcome.complete(), needs_scratch=False), env.db, s,
                         config=lambda: CONFIG, inference=svc_factory, factory=env.app.state.adapter_factory,
                         scheduler=env.sched, poll_seconds=0.05)
    w = Worker(s, env.db, runners={PIPELINE_KIND: runner})
    assert w.startup()
    w.run_once()
    row = job(env.db, env.job)
    assert row["state"] == "partial" and row["error_code"] == "inference_budget_exhausted"
    rv = candidates(env).json()["candidates"][0]["review"]
    assert (rv["state"], rv["reason"]) == ("failed", "inference_budget_exhausted")
    # Interactive review of the same job is refused before any model call.
    cid = candidates(env).json()["candidates"][0]["candidate"]["candidate_id"]
    calls = env.script.n
    r = reviewed(env, cid)
    assert r.status_code == 409 and r.json()["code"] == "inference_budget_exhausted" and env.script.n == calls


def test_background_needs_site_limits(env):
    svc = ScriptedInference(env.script)  # provider without max_concurrent / max_queued
    svc.scheduler = env.sched
    with env.db.transaction() as conn:
        row = conn.execute("SELECT case_id, plan_json FROM jobs WHERE id = ?", (env.job,)).fetchone()
    plan = RunPlan.model_validate_json(row["plan_json"])

    def opener():
        with env.db.transaction() as conn:
            return open_scope(conn, plan, row["case_id"], env.app.state.settings,
                              factory=env.app.state.adapter_factory, job_id=env.job)

    out = asyncio.run(review_job(env.db, env.job, CONFIG, svc, opener, CallContext.background(env.job, None)))
    assert out.not_complete == {"unavailable": 1} and env.script.n == 0
    rv = candidates(env).json()["candidates"][0]["review"]
    assert (rv["state"], rv["reason"]) == ("unavailable", "inference_limits_unset")


# Interactive: usage and cancel -----------------------------------------------------------------------------

def test_interactive_review_is_charged_to_the_job_and_usage_is_reported(env):
    cid = candidates(env).json()["candidates"][0]["candidate"]["candidate_id"]
    assert reviewed(env, cid).json()["state"] == "complete"
    r = env.c.get(f"{API}/investigations/{env.job}/usage", headers=env.h["user-a"])
    assert r.status_code == 200, r.json()
    body = r.json()
    assert body["totals"]["requests"] == env.script.n and body["totals"]["model_ms"] >= 0
    (route,) = body["routes"]
    assert (route["task"], route["provider"], route["role"], route["model"]) == (
        "discovery.context", "prov-1", "primary", "m-1")
    assert route["counters"] == body["totals"]
    assert body["budget"] == {"tokens": None, "requests": None, "tokens_remaining": None,
                              "requests_remaining": None}
    assert env.c.get(f"{API}/investigations/{env.job}/usage", headers=env.h["user-b"]).status_code == 404


def test_interactive_review_can_be_cancelled_by_its_owner(env):
    started = threading.Event()

    async def slow(messages, info):
        started.set()
        await asyncio.sleep(30)
        return ModelResponse(parts=[])

    env.app.state.inference_scheduler = env.sched  # the cancel route and the review share one scheduler
    svc = ScriptedInference(slow)
    svc.scheduler = env.sched
    env.app.state.inference_factory = lambda conn, settings: svc
    cid = candidates(env).json()["candidates"][0]["candidate"]["candidate_id"]
    result = {}

    def call():
        result["r"] = env.c.post(f"{API}/investigations/{env.job}/candidates/{cid}/review",
                                 headers={**env.h["user-a"], "Inference-Request-Id": "req-1"})

    t = threading.Thread(target=call)
    t0 = time.monotonic()
    t.start()
    assert started.wait(10)
    other = env.c.post(f"{API}/inference/requests/req-1/cancel", headers=env.h["user-b"])
    assert other.json() == {"request_id": "req-1", "cancelled": 0}
    mine = env.c.post(f"{API}/inference/requests/req-1/cancel", headers=env.h["user-a"])
    assert mine.json() == {"request_id": "req-1", "cancelled": 1}
    t.join(10)
    assert time.monotonic() - t0 < 10
    rv = result["r"].json()
    assert (rv["state"], rv["reason"]) == ("cancelled", "inference_cancelled")
    assert review_rows(env) == 0  # nothing stored: it may be requested again


# Inference offline -----------------------------------------------------------------------------------------

def offline(e) -> list[str]:
    hosts = []

    def refuse(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        raise httpx.ConnectError("refused")

    s = Settings(egress_allowlist={HOST}, egress_http_allowlist={HOST})
    p = ModelProvider(id="prov-1", kind="openai_compatible", base_url=f"http://{HOST}",
                      assignments={"discovery.context": "m-1"}, allowed_data_classes=("event_fields",), **LIMITED)
    e.app.state.inference_factory = lambda conn, settings: Inference(s, [p], transport=httpx.MockTransport(refuse),
                                                                     scheduler=e.sched)
    return hosts


def test_offline_model_leaves_timeline_and_statistics_working(env):
    hosts = offline(env)
    h = env.h["user-a"]
    body = candidates(env).json()
    assert body["state"] == "available" and len(body["candidates"]) == 2
    cid = body["candidates"][0]["candidate"]["candidate_id"]
    r = reviewed(env, cid)
    assert r.status_code == 200
    rv = r.json()
    assert (rv["state"], rv["reason"], rv["draft"]) == ("unavailable", "connection_failed", None)
    assert hosts and set(hosts) == {HOST}
    for path in ("deviations", "changes", "timeline", "coverage", "progress", "candidates", "usage"):
        r = env.c.get(f"{API}/investigations/{env.job}/{path}", headers=h)
        assert r.status_code == 200, (path, r.json())
    listed = candidates(env).json()["candidates"]
    assert listed[0]["review"]["state"] == "unavailable"
    assert listed[0]["candidate"]["signals"][0]["robust_z"] is not None  # statistics stand on their own


def test_offline_model_in_background_stores_unavailable_and_keeps_the_outcome(env):
    offline(env)
    factory = env.app.state.inference_factory
    runner = with_review(Runner(run=lambda ctx: Outcome.complete(), needs_scratch=False), env.db,
                         env.app.state.settings, config=lambda: CONFIG,
                         inference=lambda conn: factory(conn, None), factory=env.app.state.adapter_factory,
                         scheduler=env.sched, poll_seconds=0.05)
    w = Worker(env.app.state.settings, env.db, runners={PIPELINE_KIND: runner})
    assert w.startup()
    w.run_once()
    assert job(env.db, env.job)["state"] == "complete"
    rv = candidates(env).json()["candidates"][0]["review"]
    assert (rv["state"], rv["reason"]) == ("unavailable", "connection_failed")
