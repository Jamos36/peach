"""07C scheduler: priority, fair background share, per-route concurrency, rate control with a fake clock, bounded
queue, cancellation of queued and running calls, fallback accounting and durable per-job budgets.

Endpoints are emulated with httpx.MockTransport (test_inference_service helpers); structural tokens only.
"""

import asyncio
import threading

import httpx
import pytest
from _worker_support import make_db
from _worker_support import settings as worker_settings
from test_inference_service import LIMITS, Out, Server, completion
from test_inference_service import provider as service_provider

from argus.inference.config import ModelProvider
from argus.inference.errors import (
    InferenceBudgetExhausted,
    InferenceBusy,
    InferenceCancelled,
    InferenceLimitsUnset,
    InferenceQueueFull,
)
from argus.inference.routing import Route
from argus.inference.scheduler import (
    CallContext,
    Counters,
    JobBudget,
    Scheduler,
    UsageLedger,
    read_spend,
    run_for_job,
)
from argus.inference.service import Inference, Limits
from argus.settings import Settings

BG = {"max_concurrent": 1, "max_queued": 10}


def provider(*args, **kw) -> ModelProvider:
    return service_provider(*args, **{"secret_ref": None, **kw})


@pytest.fixture
def settings(tmp_path):
    hosts = {"llm-a.internal", "llm-b.internal"}
    return Settings(state_dir=tmp_path / "state", egress_allowlist=hosts, egress_http_allowlist=hosts)


def route(pid="prov-a", **kw) -> Route:
    p = ModelProvider.model_validate({"id": pid, "kind": "openai_compatible", "base_url": "http://llm-a.internal",
                                      "assignments": {"task.x": "m-1"}, **kw})
    return Route("task.x", p, "m-1", "primary")


def bg(job: str, ledger=None) -> CallContext:
    return CallContext.background(job, ledger)


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += seconds
        await asyncio.sleep(0)


async def hold(s: Scheduler, r: Route, call: CallContext, gate: asyncio.Event, log: list, name: str,
               spent: Counters | None = None, timeout: float = 5):
    async with s.slot(r, call, tokens=None, requests=4, timeout=timeout) as grant:
        log.append(name)
        await gate.wait()
        if spent is not None:
            grant.used(spent)


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


def open_gate() -> asyncio.Event:
    g = asyncio.Event()
    g.set()
    return g


# Priority and fairness -------------------------------------------------------------------------------------

def test_interactive_goes_before_queued_background():
    async def main():
        s, r, log, gate = Scheduler(), route(**BG), [], asyncio.Event()
        first = asyncio.create_task(hold(s, r, bg("job-h"), gate, log, "held"))
        await settle()
        tasks = [asyncio.create_task(hold(s, r, bg("job-a"), open_gate(), log, "bg-a")),
                 asyncio.create_task(hold(s, r, bg("job-b"), open_gate(), log, "bg-b"))]
        await settle()
        tasks.append(asyncio.create_task(hold(s, r, CallContext.interactive(), open_gate(), log, "inter")))
        await settle()
        assert s.snapshot()["prov-a"] == {"running": 1, "queued": 3}
        gate.set()
        await asyncio.gather(first, *tasks)
        return log

    assert asyncio.run(main()) == ["held", "inter", "bg-a", "bg-b"]


def test_background_jobs_are_served_round_robin():
    async def main():
        s, r, log, gate = Scheduler(), route(**BG), [], asyncio.Event()
        first = asyncio.create_task(hold(s, r, bg("job-h"), gate, log, "held"))
        await settle()
        tasks = []
        for job, n in (("job-a", 3), ("job-b", 2)):
            for i in range(n):
                tasks.append(asyncio.create_task(hold(s, r, bg(job), open_gate(), log, f"{job}-{i}")))
                await settle()
        gate.set()
        await asyncio.gather(first, *tasks)
        return log

    assert asyncio.run(main()) == ["held", "job-a-0", "job-b-0", "job-a-1", "job-b-1", "job-a-2"]


def test_per_route_concurrency_limit():
    async def main():
        s, gate = Scheduler(), asyncio.Event()
        r1, r2 = route("prov-a", max_concurrent=2, max_queued=10), route("prov-b", **BG)
        log: list = []
        tasks = [asyncio.create_task(hold(s, r1, bg(f"job-{i}"), gate, log, f"a{i}")) for i in range(5)]
        await settle()
        other = asyncio.create_task(hold(s, r2, bg("job-x"), open_gate(), log, "b"))
        await settle()
        snap = s.snapshot()
        gate.set()
        await asyncio.gather(*tasks, other)
        return snap, log

    snap, log = asyncio.run(main())
    assert snap["prov-a"] == {"running": 2, "queued": 3}  # bounded per provider
    assert "b" in log[:3]  # another provider is not blocked by prov-a's queue
    assert sorted(log) == ["a0", "a1", "a2", "a3", "a4", "b"]


def test_queue_is_bounded_for_background_only():
    async def main():
        s, r, gate, log = Scheduler(), route(max_concurrent=1, max_queued=1), asyncio.Event(), []
        first = asyncio.create_task(hold(s, r, bg("job-h"), gate, log, "held"))
        await settle()
        queued = asyncio.create_task(hold(s, r, bg("job-a"), open_gate(), log, "queued"))
        await settle()
        with pytest.raises(InferenceQueueFull) as e:
            await hold(s, r, bg("job-b"), open_gate(), log, "refused")
        inter = asyncio.create_task(hold(s, r, CallContext.interactive(), open_gate(), log, "inter"))
        await settle()
        gate.set()
        await asyncio.gather(first, queued, inter)
        return e.value.code, log

    code, log = asyncio.run(main())
    assert code == "inference_queue_full" and "refused" not in log and log[1] == "inter"


def test_background_needs_site_limits_and_interactive_waits_bounded():
    async def main():
        s = Scheduler()
        with pytest.raises(InferenceLimitsUnset):
            await hold(s, route(), bg("job-a"), open_gate(), [], "x")
        r, gate = route(max_concurrent=1), asyncio.Event()
        first = asyncio.create_task(hold(s, r, CallContext.interactive(), gate, [], "held"))
        await settle()
        with pytest.raises(InferenceBusy):
            await hold(s, r, CallContext.interactive(), open_gate(), [], "late", timeout=0.05)
        gate.set()
        await first
        assert s.snapshot()["prov-a"] == {"running": 0, "queued": 0}

    asyncio.run(main())


# Rate control ----------------------------------------------------------------------------------------------

def test_request_rate_limit_with_fake_clock():
    async def main():
        clock = FakeClock()
        s, r, times = Scheduler(clock=clock, sleep=clock.sleep), route(**BG, requests_per_minute=2), []
        for _ in range(4):
            async with s.slot(r, bg("job-a"), tokens=None, requests=1, timeout=5):
                times.append(clock.t)
        return times

    assert asyncio.run(main()) == pytest.approx([0.0, 0.0, 30.0, 60.0])


def test_token_rate_debits_measured_usage():
    async def main():
        clock = FakeClock()
        s, r = Scheduler(clock=clock, sleep=clock.sleep), route(**BG, tokens_per_minute=60)
        async with s.slot(r, bg("job-a"), tokens=None, requests=1, timeout=5) as g:
            g.used(Counters(requests=1, input_tokens=100, output_tokens=20))
        async with s.slot(r, bg("job-a"), tokens=None, requests=1, timeout=5):
            return clock.t

    # 60 in the bucket - 120 used = -60: one token per second refills to 1 after 61 s.
    assert asyncio.run(main()) == pytest.approx(61.0)


def test_unset_rate_means_only_concurrency_applies():
    async def main():
        clock = FakeClock()
        s, r = Scheduler(clock=clock, sleep=clock.sleep), route(**BG)
        for _ in range(50):
            async with s.slot(r, bg("job-a"), tokens=None, requests=1, timeout=5) as g:
                g.used(Counters(requests=3, input_tokens=10_000))
        return clock.t

    assert asyncio.run(main()) == 0.0


# Cancellation ----------------------------------------------------------------------------------------------

def test_cancel_job_cancels_its_queued_and_running_calls_only():
    async def main():
        s, r, log, gate = Scheduler(), route(**BG), [], asyncio.Event()
        running = asyncio.create_task(hold(s, r, bg("job-a"), gate, log, "a-run"))
        await settle()
        queued = asyncio.create_task(hold(s, r, bg("job-a"), open_gate(), log, "a-queued"))
        other = asyncio.create_task(hold(s, r, bg("job-b"), open_gate(), log, "b"))
        await settle()
        assert s.cancel_job("job-a") == 2
        results = await asyncio.gather(running, queued, other, return_exceptions=True)
        with pytest.raises(InferenceCancelled):  # refused until the job is reopened (resume)
            await hold(s, r, bg("job-a"), open_gate(), log, "a-new")
        s.reopen_job("job-a")
        await hold(s, r, bg("job-a"), open_gate(), log, "a-resumed")
        return results, log

    results, log = asyncio.run(main())
    assert [type(x).__name__ for x in results] == ["InferenceCancelled", "InferenceCancelled", "NoneType"]
    assert log == ["a-run", "b", "a-resumed"]


def test_job_cancel_aborts_the_http_call_from_another_thread(settings):
    started, seen = threading.Event(), []

    async def hang(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        started.set()
        await asyncio.sleep(30)
        return httpx.Response(200, json=completion({"label": "tok-a", "n": 1}))

    s = Scheduler()
    svc = Inference(settings, [provider(**BG)], transport=httpx.MockTransport(hang), scheduler=s)
    stop = threading.Event()
    threading.Thread(target=lambda: (started.wait(5), stop.set()), daemon=True).start()

    async def call():
        return await svc.run_structured("task.x", Out, ["p"], {"metadata"}, LIMITS, prompt_version="t/1",
                                        call=bg("job-a"))

    with pytest.raises(InferenceCancelled):
        run_for_job(s, "job-a", stop.is_set, call, poll_seconds=0.01)
    assert seen == ["llm-a.internal"] and s.snapshot()["prov-a"] == {"running": 0, "queued": 0}


def test_interactive_request_cancel_is_owner_bound():
    async def main():
        s, r, gate = Scheduler(), route(), asyncio.Event()
        call = CallContext.interactive(owner="user-a", request_id="req-1")
        t = asyncio.create_task(hold(s, r, call, gate, [], "x"))
        await settle()
        assert s.cancel_request("user-b", "req-1") == 0
        assert s.cancel_request("user-a", "req-1") == 1
        return await asyncio.gather(t, return_exceptions=True)

    (result,) = asyncio.run(main())
    assert isinstance(result, InferenceCancelled)


# Budgets and fallback --------------------------------------------------------------------------------------

@pytest.fixture
def db(tmp_path):
    from _worker_support import queued_job
    d = make_db(worker_settings(tmp_path))
    d.job_id = queued_job(d)
    return d


def test_fallback_is_charged_to_the_same_job_on_its_own_route(settings, db):
    server = Server(llm_a=[(503, {})], llm_b=[(200, completion({"label": "tok-b", "n": 2}))])
    fb = provider("prov-b", "llm-b", assignments={}, fallback_for={"task.x": "m-2"}, max_concurrent=1, max_queued=1)
    s = Scheduler()
    svc = Inference(settings, [provider(**BG), fb], transport=httpx.MockTransport(server), scheduler=s)
    ledger = UsageLedger(db, db.job_id, JobBudget(tokens=100))
    result = asyncio.run(svc.run_structured("task.x", Out, ["p"], {"metadata"}, LIMITS, prompt_version="t/1",
                                            call=bg(db.job_id, ledger)))
    assert result.fallback_after == "unavailable"
    assert [(p, j) for p, j, _ in s.admitted] == [("prov-a", db.job_id), ("prov-b", db.job_id)]
    with db.transaction() as conn:
        totals, routes = read_spend(conn, db.job_id)
    by_route = {(x.provider, x.role, x.model): x.counters for x in routes}
    assert by_route[("prov-b", "fallback", "m-2")].input_tokens == 5
    assert by_route[("prov-b", "fallback", "m-2")].output_tokens == 2
    assert totals.tokens == 7 and totals.requests == sum(c.requests for c in by_route.values())
    assert ("prov-a", "primary", "m-1") in by_route  # the failed primary attempt is measured too


def test_budget_caps_the_call_then_refuses_without_a_request(settings, db):
    server = Server(llm_a=[(200, completion({"label": "tok-a", "n": 1}))])  # 7 tokens per answer
    svc = Inference(settings, [provider(**BG)], transport=httpx.MockTransport(server), scheduler=Scheduler())
    ledger = UsageLedger(db, db.job_id, JobBudget(tokens=10))

    def call():
        return asyncio.run(svc.run_structured("task.x", Out, ["p"], {"metadata"}, LIMITS, prompt_version="t/1",
                                              call=bg(db.job_id, ledger)))

    call()  # 7 of 10
    with pytest.raises(InferenceBudgetExhausted) as e:
        call()  # capped at the remaining 3: the answer's 7 tokens stop it
    assert e.value.code == "inference_budget_exhausted" and ledger.totals().tokens == 14
    before = len(server.seen)
    with pytest.raises(InferenceBudgetExhausted):
        call()
    assert len(server.seen) == before  # refused before any network I/O


def test_request_budget_counts_every_request(settings, db):
    server = Server(llm_a=[(200, completion("not json")), (200, completion({"label": "tok-a", "n": 1}))])
    svc = Inference(settings, [provider(**BG)], transport=httpx.MockTransport(server), scheduler=Scheduler())
    ledger = UsageLedger(db, db.job_id, JobBudget(requests=2))
    asyncio.run(svc.run_structured("task.x", Out, ["p"], {"metadata"}, LIMITS, prompt_version="t/1",
                                   call=bg(db.job_id, ledger)))
    assert ledger.totals().requests == 2
    with pytest.raises(InferenceBudgetExhausted):
        asyncio.run(svc.run_structured("task.x", Out, ["p"], {"metadata"}, LIMITS, prompt_version="t/1",
                                       call=bg(db.job_id, ledger)))
    assert len(server.seen) == 2


def test_concurrent_calls_of_one_job_share_the_budget(settings, db):
    """Reservations: two parallel calls cannot both take the whole remainder."""
    server = Server(llm_a=[(200, completion({"label": "tok-a", "n": 1}))])
    svc = Inference(settings, [provider(max_concurrent=4, max_queued=4)], transport=httpx.MockTransport(server),
                    scheduler=Scheduler())
    ledger = UsageLedger(db, db.job_id, JobBudget(tokens=8))
    limits = Limits(requests=1, output_retries=0, tool_calls=0, total_tokens=None, timeout_seconds=5)

    async def main():
        return await asyncio.gather(*(svc.run_structured("task.x", Out, ["p"], {"metadata"}, limits,
                                                         prompt_version="t/1", call=bg(db.job_id, ledger))
                                      for _ in range(3)), return_exceptions=True)

    results = asyncio.run(main())
    assert sum(isinstance(r, InferenceBudgetExhausted) for r in results) == 2
    assert ledger.totals().tokens <= 8 + 7  # at most the last response past the budget


def test_uncapped_concurrent_grants_reserve_their_caps(db):
    """M5: a grant under a job budget reserves its caps even when the budget did not cap it, so two concurrent
    calls of 6000 tokens on a 10000 budget cannot both be granted 6000."""
    s = Scheduler()
    r = route(max_concurrent=4, max_queued=4)
    ledger = UsageLedger(db, db.job_id, JobBudget(tokens=10000, requests=10))
    grants = []

    async def one(gate: asyncio.Event):
        async with s.slot(r, bg(db.job_id, ledger), tokens=6000, requests=4, timeout=5) as grant:
            grants.append(grant)
            await gate.wait()
            grant.used(Counters(requests=1, input_tokens=100, output_tokens=100))

    async def main():
        gate = asyncio.Event()
        tasks = [asyncio.ensure_future(one(gate)) for _ in range(2)]
        while len(grants) < 2:
            await asyncio.sleep(0)
        gate.set()
        await asyncio.gather(*tasks)

    asyncio.run(main())
    assert sorted(g.tokens for g in grants) == [4000, 6000]
    assert sum(g.tokens for g in grants) <= 10000 and sum(g.requests for g in grants) <= 10
    assert ledger.totals().tokens == 400  # unused reservations released after measured usage

    async def later():
        async with s.slot(r, bg(db.job_id, ledger), tokens=6000, requests=4, timeout=5) as grant:
            return grant.tokens

    assert asyncio.run(later()) == 6000  # 9600 left: nothing stays reserved
