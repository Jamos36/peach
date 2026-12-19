"""In-process inference scheduling (07C): priority, fair background share, per-route concurrency, rate control,
cancellation and durable per-job spend.

    call = CallContext.background(job_id, UsageLedger(db, job_id, JobBudget.from_plan(plan)))
    result = await inference.run_structured(task, Out, parts, classes, limits, prompt_version=v, call=call)
    scheduler.cancel_job(job_id)      # queued and running calls of the job end with InferenceCancelled

Rules (one scheduler per process, shared by API threads and the in-process worker; thread safe, each caller may
run its own event loop):
- Every model call on a route takes a slot on the route's provider. Concurrency per provider is its
  `max_concurrent`; the approved fallback takes a slot on the fallback provider, under the same job budget.
- Priority: interactive calls (analyst-triggered review, assistant) go before every waiting background call of
  the provider. They never count against the background queue and wait at most their own `timeout_seconds`
  (then InferenceBusy).
- Background calls (job-driven) need the provider's `max_concurrent` and `max_queued` (else
  `inference_limits_unset`). At most `max_queued` wait per provider (else `inference_queue_full`, nothing is
  queued). Waiting jobs are served round robin: one call per job in turn, FIFO within a job.
- Rate (`requests_per_minute`, `tokens_per_minute`): token buckets per provider with one minute of burst. A call is
  admitted when a request token is available and the token bucket is not in debt; after the call its measured
  usage is debited (further requests of the same call, measured tokens), so the long-run rate holds while a single
  call stays bounded only by its Limits. Unset rates do not limit (site decision; concurrency still applies).
- Budget: a call with a ledger is admitted only while the job's measured spend plus the reservations of its
  running calls is under the budget. The call's Limits are capped to the remainder and always reserved (released
  for its measured spend when it ends), so concurrent calls together cannot
  run past the budget by more than the last response; a call stopped by that cap or refused for a spent budget
  raises InferenceBudgetExhausted. Spend is written to `job_usage` (the worker's durable budget table) after
  every call, successful or not, and is never reset by resume. Unmeasured responses (REST routes without token
  counts) are counted as `inference_unmeasured_requests`; token budgets then bound measured tokens only.
- Cancellation: `cancel_job` cancels the job's queued and running calls (asyncio cancellation of the caller's
  task; the HTTP request is aborted) and refuses new ones until `reopen_job`. `cancel_request(owner, id)` does the
  same for one interactive request. The caller sees InferenceCancelled.
"""

import asyncio
import contextlib
import itertools
import sqlite3
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal

from argus import perf
from argus.contracts import Contract, RunPlan
from argus.db import Database

from .config import ModelProvider
from .errors import (
    InferenceBudgetExhausted,
    InferenceBusy,
    InferenceCancelled,
    InferenceError,
    InferenceLimitsUnset,
    InferenceQueueFull,
)
from .routing import Route

Priority = Literal["interactive", "background"]

COUNTERS = ("requests", "input_tokens", "output_tokens", "tool_calls", "model_ms", "unmeasured_requests")
TOTAL_PREFIX = "inference_"
ROUTE_PREFIX = "inference_route|"


# Durable spend -----------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class JobBudget:
    """Inference budget of one job. None: not bounded (no implied policy)."""

    tokens: int | None = None    # measured input + output tokens
    requests: int | None = None  # model requests

    @classmethod
    def from_plan(cls, plan: RunPlan) -> "JobBudget":
        """The plan's token and model-request budgets. Pass the effective plan (argus.jobs.budgets.effective_plan)
        so the latest analyst revision applies."""
        return cls(tokens=plan.budgets.max_tokens, requests=plan.budgets.max_model_requests)


class Counters(Contract):
    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    tool_calls: int = 0
    model_ms: int = 0
    unmeasured_requests: int = 0

    @property
    def tokens(self) -> int:
        return self.input_tokens + self.output_tokens


class RouteSpend(Contract):
    task: str
    provider: str
    role: str
    model: str
    counters: Counters


def _route_key(counter: str, route: Route) -> str:
    # Task and provider ids are tokens without '|'; the model name is last so it may contain anything.
    return f"{ROUTE_PREFIX}{counter}|{route.task}|{route.provider.id}|{route.role}|{route.model_name}"


def read_spend(conn: sqlite3.Connection, job_id: str) -> tuple[Counters, tuple[RouteSpend, ...]]:
    """Measured inference spend of a job: totals and per route (task, provider, role, model)."""
    totals: dict[str, int] = {}
    routes: dict[tuple[str, str, str, str], dict[str, int]] = {}
    for name, amount in conn.execute("SELECT name, amount FROM job_usage WHERE job_id = ? AND name LIKE 'inference%'",
                                     (job_id,)):
        if name.startswith(ROUTE_PREFIX):
            parts = name[len(ROUTE_PREFIX):].split("|", 4)
            if len(parts) == 5 and parts[0] in COUNTERS:
                routes.setdefault(tuple(parts[1:]), {})[parts[0]] = amount
        elif (counter := name.removeprefix(TOTAL_PREFIX)) in COUNTERS:
            totals[counter] = amount
    return Counters(**totals), tuple(RouteSpend(task=t, provider=p, role=r, model=m, counters=Counters(**c))
                                     for (t, p, r, m), c in sorted(routes.items()))


class UsageLedger:
    """Per-job inference spend in `job_usage`, the worker's durable budget table (never reset by resume)."""

    def __init__(self, db: Database, job_id: str, budget: JobBudget):
        self.db, self.job_id, self.budget = db, job_id, budget

    def totals(self) -> Counters:
        with self.db.transaction() as conn:
            return read_spend(conn, self.job_id)[0]

    def record(self, route: Route, spent: Counters) -> None:
        values = spent.model_dump()
        rows = [(self.job_id, name, values[c]) for c in COUNTERS if values[c] > 0
                for name in (TOTAL_PREFIX + c, _route_key(c, route))]
        if not rows:
            return
        with self.db.transaction() as conn:
            conn.executemany("INSERT INTO job_usage (job_id, name, amount) VALUES (?, ?, ?) "
                             "ON CONFLICT (job_id, name) DO UPDATE SET amount = amount + excluded.amount", rows)


# Calls -------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class CallContext:
    priority: Priority
    job_id: str | None = None
    ledger: UsageLedger | None = None
    owner: str | None = None       # interactive: the user who can cancel it
    request_id: str | None = None  # interactive: client-chosen cancel id

    @classmethod
    def background(cls, job_id: str, ledger: UsageLedger | None) -> "CallContext":
        return cls("background", job_id, ledger)

    @classmethod
    def interactive(cls, *, owner: str | None = None, request_id: str | None = None, job_id: str | None = None,
                    ledger: UsageLedger | None = None) -> "CallContext":
        return cls("interactive", job_id, ledger, owner, request_id)


INTERACTIVE = CallContext("interactive")


@dataclass
class Grant:
    """An admitted call. `tokens` / `requests` are the caps after the job budget (None: not capped by budget)."""

    route: Route
    tokens: int | None
    requests: int | None
    budget_capped_tokens: bool = False
    budget_capped_requests: bool = False
    spent: Counters | None = None

    def used(self, spent: Counters) -> None:
        self.spent = spent


@dataclass(eq=False)
class _Waiter:
    seq: int
    provider: str
    call: CallContext
    loop: asyncio.AbstractEventLoop
    task: asyncio.Task | None
    event: asyncio.Event
    running: bool = False
    budget_wait: bool = False
    cancelled: bool = False
    reserved_tokens: int = 0
    reserved_requests: int = 0


@dataclass
class _Bucket:
    rate_per_s: float
    level: float
    at: float

    def refill(self, now: float, capacity: float) -> None:
        self.level = min(capacity, self.level + (now - self.at) * self.rate_per_s)
        self.at = now


@dataclass
class _Provider:
    waiting: list[_Waiter] = field(default_factory=list)
    running: int = 0
    rotation: deque[str] = field(default_factory=deque)  # background job ids in round-robin order
    requests: _Bucket | None = None
    tokens: _Bucket | None = None


class Scheduler:
    """See the module docstring. `clock` (seconds, monotonic) and `sleep` are replaceable for tests."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep):
        self._clock, self._sleep = clock, sleep
        self._lock = threading.Lock()
        self._seq = itertools.count()
        self._providers: dict[str, _Provider] = {}
        self._calls: set[_Waiter] = set()
        self._cancelled_jobs: set[str] = set()
        self._released: dict[str | None, int] = {}  # per job: reservations released (spend re-read guard)
        self.admitted: list[tuple[str, str | None, Priority]] = []  # (provider, job, priority) order, last 1000

    # Cancellation ------------------------------------------------------------------------------------------

    def cancel_job(self, job_id: str) -> int:
        """Cancel the job's queued and running calls and refuse new ones until reopen_job. Returns calls hit."""
        with self._lock:
            self._cancelled_jobs.add(job_id)
            hit = [w for w in self._calls if w.call.job_id == job_id]
        return self._cancel(hit)

    def reopen_job(self, job_id: str) -> None:
        """Allow calls for the job again (a resumed attempt)."""
        with self._lock:
            self._cancelled_jobs.discard(job_id)

    def cancel_request(self, owner: str, request_id: str) -> int:
        """Cancel one interactive request's queued and running calls. Only its owner can cancel it."""
        with self._lock:
            hit = [w for w in self._calls if w.call.owner == owner and w.call.request_id == request_id]
        return self._cancel(hit)

    def _cancel(self, hit: list[_Waiter]) -> int:
        for w in hit:
            w.cancelled = True
            with contextlib.suppress(RuntimeError):  # loop already closed: the call is over
                w.loop.call_soon_threadsafe(self._cancel_if_active, w)
        return len(hit)

    def _cancel_if_active(self, w: _Waiter) -> None:
        """Runs on the call's own loop, so it cannot race the call's exit there."""
        with self._lock:
            active = w in self._calls
        if active and w.task is not None:
            w.task.cancel()

    # Introspection -------------------------------------------------------------------------------------------

    def snapshot(self) -> dict[str, dict[str, int]]:
        """Running and queued calls per provider (measured, this process)."""
        with self._lock:
            return {pid: {"running": p.running, "queued": len(p.waiting)} for pid, p in self._providers.items()}

    # Admission -----------------------------------------------------------------------------------------------

    def _state(self, provider: ModelProvider, now: float) -> _Provider:
        p = self._providers.setdefault(provider.id, _Provider())
        for attr, per_min in (("requests", provider.requests_per_minute), ("tokens", provider.tokens_per_minute)):
            bucket = getattr(p, attr)
            if per_min is None:
                setattr(p, attr, None)
            elif bucket is None:
                setattr(p, attr, _Bucket(per_min / 60.0, float(per_min), now))
            else:
                bucket.rate_per_s = per_min / 60.0
                bucket.refill(now, float(per_min))
        return p

    def _first(self, p: _Provider) -> _Waiter | None:
        """The waiter to serve next: oldest interactive, else round robin over background jobs."""
        ready = [w for w in p.waiting if not w.budget_wait]
        inter = [w for w in ready if w.call.priority == "interactive"]
        if inter:
            return min(inter, key=lambda w: w.seq)
        for job in p.rotation:
            mine = [w for w in ready if w.call.job_id == job]
            if mine:
                return min(mine, key=lambda w: w.seq)
        return None

    def _reserved(self, job_id: str | None) -> tuple[int, int, bool]:
        mine = [w for w in self._calls if w.running and job_id is not None and w.call.job_id == job_id]
        return sum(w.reserved_tokens for w in mine), sum(w.reserved_requests for w in mine), bool(mine)

    def _admit(self, w: _Waiter, route: Route, spent: Counters | None, tokens: int | None,
               requests: int, now: float) -> Grant | float | None:
        """Grant, seconds to wait for a rate token, or None (wait for a wake-up). Raises refusals."""
        provider = route.provider
        p = self._state(provider, now)
        if w.call.job_id in self._cancelled_jobs or w.cancelled:
            raise InferenceCancelled()
        cap_t, cap_r, capped_t, capped_r = tokens, requests, False, False
        w.budget_wait = False
        ledger = w.call.ledger
        if ledger is not None and spent is not None:
            res_t, res_r, inflight = self._reserved(w.call.job_id)
            left_t = None if ledger.budget.tokens is None else ledger.budget.tokens - spent.tokens - res_t
            left_r = None if ledger.budget.requests is None else ledger.budget.requests - spent.requests - res_r
            if (left_t is not None and left_t <= 0) or (left_r is not None and left_r <= 0):
                if inflight:
                    w.budget_wait = True  # a running call of the job may leave budget unused
                    return None
                raise InferenceBudgetExhausted()
            if left_t is not None and (cap_t is None or left_t < cap_t):
                cap_t, capped_t = left_t, True
            if left_r is not None and left_r < cap_r:
                cap_r, capped_r = left_r, True
        if self._first(p) is not w:
            return None
        if provider.max_concurrent is not None and p.running >= provider.max_concurrent:
            return None
        delay = 0.0
        if p.requests is not None and p.requests.level < 1:
            delay = (1 - p.requests.level) / p.requests.rate_per_s
        if p.tokens is not None and p.tokens.level < 1:
            delay = max(delay, (1 - p.tokens.level) / p.tokens.rate_per_s)
        if delay > 0:
            return delay
        if p.requests is not None:
            p.requests.level -= 1
        p.waiting.remove(w)
        p.running += 1
        w.running = True
        if w.call.priority == "background" and w.call.job_id in p.rotation:
            p.rotation.remove(w.call.job_id)  # served: to the back of the rotation
            if any(o.call.job_id == w.call.job_id for o in p.waiting):
                p.rotation.append(w.call.job_id)
        # Under a job budget every grant reserves its caps (capped by the budget or not) until it leaves, when
        # the measured usage recorded to the ledger replaces the reservation.
        budget = ledger.budget if ledger is not None and spent is not None else None
        w.reserved_tokens = cap_t if budget is not None and budget.tokens is not None and cap_t is not None else 0
        w.reserved_requests = cap_r if budget is not None and budget.requests is not None else 0
        self.admitted = [*self.admitted[-999:], (provider.id, w.call.job_id, w.call.priority)]
        return Grant(route, cap_t, cap_r, capped_t, capped_r)

    def _enqueue(self, provider: ModelProvider, call: CallContext) -> _Waiter:
        if call.priority == "background" and (provider.max_concurrent is None or provider.max_queued is None):
            raise InferenceLimitsUnset()
        with self._lock:
            if call.job_id is not None and call.job_id in self._cancelled_jobs:
                raise InferenceCancelled()
            p = self._state(provider, self._clock())
            if call.priority == "background" and \
                    sum(w.call.priority == "background" for w in p.waiting) >= provider.max_queued:
                raise InferenceQueueFull()
            w = _Waiter(next(self._seq), provider.id, call, asyncio.get_running_loop(), asyncio.current_task(),
                        asyncio.Event())
            p.waiting.append(w)
            if call.priority == "background" and call.job_id not in p.rotation:
                p.rotation.append(call.job_id)
            self._calls.add(w)
        return w

    def _wake_all(self) -> None:
        with self._lock:
            waiters = [w for p in self._providers.values() for w in p.waiting]
        for w in waiters:
            with contextlib.suppress(RuntimeError):
                w.loop.call_soon_threadsafe(w.event.set)

    def _leave(self, w: _Waiter, provider: ModelProvider) -> None:
        with self._lock:
            p = self._providers[w.provider]
            if w.running:
                p.running -= 1
            elif w in p.waiting:
                p.waiting.remove(w)
            self._calls.discard(w)
            if w.reserved_tokens or w.reserved_requests:
                self._released[w.call.job_id] = self._released.get(w.call.job_id, 0) + 1
            if not any(o.call.job_id == w.call.job_id for o in self._calls):
                self._released.pop(w.call.job_id, None)
            if w.call.job_id in p.rotation and not any(o.call.job_id == w.call.job_id for o in p.waiting):
                p.rotation.remove(w.call.job_id)
        self._wake_all()

    def _debit(self, provider: ModelProvider, spent: Counters) -> None:
        with self._lock:
            p = self._state(provider, self._clock())
            if p.requests is not None:
                p.requests.level -= max(spent.requests - 1, 0)
            if p.tokens is not None:
                p.tokens.level -= spent.tokens

    @contextlib.asynccontextmanager
    async def slot(self, route: Route, call: CallContext, *, tokens: int | None, requests: int,
                   timeout: float) -> AsyncIterator[Grant]:
        """Wait for admission on the route's provider; yields the Grant (caps after the job budget). The caller
        reports measured usage with `grant.used(counters)`; it is recorded to the ledger and debited on exit."""
        provider = route.provider
        w = self._enqueue(provider, call)
        deadline = self._clock() + timeout if call.priority == "interactive" else None
        grant: Grant | None = None
        waited = time.perf_counter_ns()  # 19A: queue delay and call time (recorded inside a measured job only)
        try:
            while True:
                w.event.clear()
                with self._lock:
                    generation = self._released.get(call.job_id, 0)
                spent = call.ledger.totals() if call.ledger is not None else None
                with self._lock:
                    if self._released.get(call.job_id, 0) != generation:
                        continue  # a call of the job left (its reservation became spend) while reading: re-read
                    outcome = self._admit(w, route, spent, tokens, requests, self._clock())
                if isinstance(outcome, Grant):
                    grant = outcome
                    perf.observe("inference.queue_wait", time.perf_counter_ns() - waited)
                    waited = time.perf_counter_ns()
                    break
                if deadline is not None:
                    left = deadline - self._clock()
                    if left <= 0:
                        raise InferenceBusy()
                    outcome = left if outcome is None else min(outcome, left)
                await self._wait(w.event, outcome)
            self._wake_all()  # the next waiter may be admissible now (another job, another provider)
            yield grant
        except asyncio.CancelledError:
            if w.cancelled:
                task = asyncio.current_task()
                if task is not None:
                    task.uncancel()
                raise InferenceCancelled() from None
            raise
        finally:
            if grant is not None:
                perf.observe("inference.call", time.perf_counter_ns() - waited)
            if grant is not None and grant.spent is not None:
                self._debit(provider, grant.spent)
                if call.ledger is not None:
                    call.ledger.record(route, grant.spent)
            self._leave(w, provider)

    async def _wait(self, event: asyncio.Event, delay: float | None) -> None:
        if delay is None:
            await event.wait()
            return
        waiter = asyncio.ensure_future(event.wait())
        sleeper = asyncio.ensure_future(self._sleep(delay))
        try:
            await asyncio.wait({waiter, sleeper}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for f in (waiter, sleeper):
                f.cancel()
            await asyncio.gather(waiter, sleeper, return_exceptions=True)


def run_for_job[T](scheduler: Scheduler, job_id: str, stop_requested: Callable[[], bool],
                   main: Callable[[], Awaitable[T]], *, poll_seconds: float) -> T:
    """Run `main()` on a new event loop (worker thread) while polling `stop_requested` (e.g. JobContext.cancelled:
    cancel, worker stop or lost lease) every poll_seconds; on a stop the job's queued and running calls are
    cancelled through the scheduler and `main` sees InferenceCancelled. Reopens the job first (a resumed attempt)."""

    async def go() -> T:
        scheduler.reopen_job(job_id)
        task = asyncio.ensure_future(main())
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=poll_seconds)
                if done:
                    return task.result()
                if await asyncio.to_thread(stop_requested):
                    scheduler.cancel_job(job_id)
                    await asyncio.wait({task})  # it ends with InferenceCancelled or its own result
                    return task.result()
        finally:
            scheduler.reopen_job(job_id)  # nothing of this attempt is left running

    return asyncio.run(go())


_shared: Scheduler | None = None
_shared_lock = threading.Lock()


def shared() -> Scheduler:
    """The process-wide scheduler (API threads and the in-process worker)."""
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = Scheduler()
        return _shared


__all__ = ["COUNTERS", "INTERACTIVE", "CallContext", "Counters", "Grant", "InferenceError", "JobBudget",
           "RouteSpend", "Scheduler", "UsageLedger", "read_spend", "run_for_job", "shared"]
