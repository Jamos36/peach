"""Task routing, data-class checks and validated structured output.

    service = Inference.from_db(conn, settings)
    result = await service.run_structured("discovery.context", Context, [prompt], {"metadata"}, limits,
                                          prompt_version="discovery.context/1")
    result.output        # validated Context
    result.provenance    # ModelProvenance for Finding.model_provenance
    result.usage         # counts only

Rules: every request declares its data classes and they are checked against the route's provider before any
network I/O. A task has one primary route; there is no fallback unless a provider lists the task in
`fallback_for`, and the fallback is tried only after an availability failure (connection, timeout, 429/5xx) on
the primary and only if its own data classes allow the request. Policy and configuration failures (data class,
allowlist, trust, secret, redirect, credentials, invalid output) never fall back.

Scheduling (07C, argus.inference.scheduler): every route attempt takes a slot on its provider under the call's
CallContext (default: interactive, no job). Pass `call=CallContext.background(job_id, ledger)` for job-driven work;
the fallback is admitted on its own provider and charged to the same job budget. Measured usage of every attempt
(also failed ones) is recorded to the ledger.

Logs carry codes, route identifiers and counts only: never prompts, outputs, response bodies or secrets.
"""

import logging
import sqlite3
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Self

import httpx
from pydantic import BaseModel, NonNegativeInt, PositiveFloat, PositiveInt
from pydantic_ai import Agent
from pydantic_ai.exceptions import (
    ModelAPIError,
    ModelAuthenticationError,
    ModelConnectionError,
    ModelHTTPError,
    ModelNotFoundError,
    ModelRateLimitError,
    ModelRequestTimeout,
    ModelServerError,
    ModelUnavailableError,
    UnexpectedModelBehavior,
    UsageLimitExceeded,
)
from pydantic_ai.models import Model
from pydantic_ai.usage import RunUsage, UsageLimits

from argus.contracts import Contract, ModelProvenance
from argus.net import EgressDenied
from argus.settings import Settings

from .clients import build_model, http_client, raise_for_status, read_key
from .config import ModelProvider
from .errors import (
    EgressBlocked,
    InferenceBudgetExhausted,
    InferenceError,
    InferenceLimitExceeded,
    InvalidModelOutput,
    ModelCallFailed,
)
from .routing import Route, check_data_classes, load_providers, resolve_routes
from .scheduler import INTERACTIVE, CallContext, Counters, Scheduler, shared

log = logging.getLogger("argus.inference")


class Limits(Contract):
    """Per-call bounds. No defaults: callers pass the site's operating budget (P-007)."""

    requests: PositiveInt            # model requests, including output retries
    output_retries: NonNegativeInt   # validation retries before InvalidModelOutput
    tool_calls: NonNegativeInt
    total_tokens: PositiveInt | None  # None: not bounded by tokens (REST routes report no token counts)
    timeout_seconds: PositiveFloat   # whole run, and each HTTP request


class Usage(Contract):
    requests: int
    input_tokens: int
    output_tokens: int
    tool_calls: int
    unmeasured_requests: int  # responses without token counts (token totals are then lower bounds)


@dataclass(frozen=True)
class StructuredResult[T]:
    output: T
    provenance: ModelProvenance
    usage: Usage
    fallback_after: str | None = None  # primary error code when the approved fallback answered


class RouteModel:
    """A Pydantic AI model bound to one checked route. Use as `async with`; closes its HTTP client."""

    def __init__(self, route: Route, model: Model, client: httpx.AsyncClient):
        self.route, self.model, self._client = route, model, client

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()


def _cause_chain(exc: BaseException) -> Iterable[BaseException]:
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__ or exc.__context__


def map_error(exc: BaseException) -> InferenceError:
    """Safe InferenceError for any failure during a model call. Never copies messages from the SDK."""
    for e in _cause_chain(exc):
        if isinstance(e, InferenceError):
            return e
        if isinstance(e, EgressDenied):
            return EgressBlocked()
    if isinstance(exc, UsageLimitExceeded):
        return InferenceLimitExceeded()
    if isinstance(exc, UnexpectedModelBehavior):  # includes output retries exceeded
        return InvalidModelOutput()
    if isinstance(exc, TimeoutError | ModelRequestTimeout):
        return ModelCallFailed("timeout", "the model endpoint did not answer in time", fallback_eligible=True)
    if isinstance(exc, ModelAuthenticationError):
        return ModelCallFailed("unauthorized", "the model endpoint refused the configured credentials")
    if isinstance(exc, ModelNotFoundError):
        return ModelCallFailed("not_found", "the model endpoint or model was not found")
    if isinstance(exc, ModelRateLimitError | ModelUnavailableError | ModelServerError):
        return ModelCallFailed("unavailable", "the model endpoint is unavailable or rate limited",
                               fallback_eligible=True)
    if isinstance(exc, ModelConnectionError):
        return ModelCallFailed("connection_failed", "the model endpoint could not be reached",
                               fallback_eligible=True)
    if isinstance(exc, ModelHTTPError):
        try:
            raise_for_status(exc.status_code)
        except ModelCallFailed as mapped:
            return mapped
    if isinstance(exc, ModelAPIError):
        return ModelCallFailed()
    return InferenceError()


def _usage(run_usage) -> Usage:
    return Usage(requests=run_usage.requests, input_tokens=run_usage.input_tokens,
                 output_tokens=run_usage.output_tokens, tool_calls=run_usage.tool_calls,
                 unmeasured_requests=getattr(run_usage, "unmeasured_requests", 0))


class Inference:
    """Routes for the configured providers. `transport` replaces the network transport in tests only;
    `scheduler` defaults to the process-wide one."""

    def __init__(self, settings: Settings, providers: Iterable[ModelProvider], *,
                 transport: httpx.AsyncBaseTransport | None = None, scheduler: Scheduler | None = None):
        self.settings, self.providers, self.transport = settings, tuple(providers), transport
        self.scheduler = scheduler or shared()

    @classmethod
    def from_db(cls, conn: sqlite3.Connection, settings: Settings, *,
                transport: httpx.AsyncBaseTransport | None = None,
                scheduler: Scheduler | None = None) -> "Inference":
        return cls(settings, load_providers(conn), transport=transport, scheduler=scheduler)

    def routes(self, task: str) -> tuple[Route, ...]:
        return resolve_routes(task, self.providers)

    def open_route(self, route: Route, *, timeout: float) -> RouteModel:
        """Model for a route. Allowlist, trust and secret are checked here; no request is sent."""
        key = read_key(route.provider, self.settings)
        client = http_client(route.provider, self.settings, timeout=timeout, transport=self.transport)
        return RouteModel(route, build_model(route.provider, route.model_name, client, key), client)

    def get_model(self, task: str, data_classes: Iterable[str], *, timeout: float) -> RouteModel:
        """The task's primary route model, after the data-class check. Never falls back."""
        route = self.routes(task)[0]
        check_data_classes(route.provider, data_classes)
        return self.open_route(route, timeout=timeout)

    async def run_structured[T: BaseModel](
            self, task: str, output_type: type[T], prompt_parts: Sequence[str], data_classes: Iterable[str],
            limits: Limits, *, prompt_version: str, instructions: str | None = None,
            call: CallContext = INTERACTIVE) -> StructuredResult[T]:
        agent = Agent(output_type=output_type, instructions=instructions,
                      retries={"output": limits.output_retries, "tools": limits.output_retries})
        return await self.run_agent(task, agent, prompt_parts, data_classes, limits, prompt_version=prompt_version,
                                    call=call)

    async def run_agent[T](self, task: str, agent: Agent[Any, T], prompt_parts: Sequence[str],
                           data_classes: Iterable[str], limits: Limits, *, prompt_version: str,
                           deps: Any = None, call: CallContext = INTERACTIVE) -> StructuredResult[T]:
        """Run a caller-built agent (fixed tools, output type and validators) on the task's route, under the same
        data-class check, limits, error mapping and fallback rules as run_structured."""
        data_classes = frozenset(data_classes)
        routes = self.routes(task)
        check_data_classes(routes[0].provider, data_classes)
        primary_error: InferenceError | None = None
        for route in routes:
            if route.role == "fallback":
                if primary_error is None or not primary_error.fallback_eligible:
                    break
                check_data_classes(route.provider, data_classes)  # before any I/O to the fallback
                log.info("inference.fallback task=%s after=%s provider=%s", task, primary_error.code,
                         route.provider.id)
            try:
                return await self._run_on_route(route, agent, deps, prompt_parts, limits, prompt_version,
                                                primary_error, call)
            except InferenceError as exc:
                if route.role == "fallback":
                    raise
                primary_error = exc
        assert primary_error is not None
        raise primary_error

    async def _run_on_route[T](self, route: Route, agent: Agent[Any, T], deps: Any, prompt_parts: Sequence[str],
                               limits: Limits, prompt_version: str, primary_error: InferenceError | None,
                               call: CallContext) -> StructuredResult[T]:
        log_fields = (route.task, route.provider.id, route.model_name, route.role)
        async with self.scheduler.slot(route, call, tokens=limits.total_tokens, requests=limits.requests,
                                       timeout=limits.timeout_seconds) as grant:
            usage_limits = UsageLimits(request_limit=grant.requests, tool_calls_limit=limits.tool_calls,
                                       total_tokens_limit=grant.tokens)
            run_usage = RunUsage()
            started = time.monotonic()
            try:
                async with self.open_route(route, timeout=limits.timeout_seconds) as bound:
                    result = await agent.run(list(prompt_parts), model=bound.model, deps=deps,
                                             usage_limits=usage_limits, timeout=limits.timeout_seconds,
                                             usage=run_usage)
            except Exception as exc:  # noqa: BLE001 - mapped to a safe code; SDK messages may echo bodies
                error = map_error(exc)
                if isinstance(error, InferenceLimitExceeded) and (grant.budget_capped_tokens
                                                                  or grant.budget_capped_requests):
                    error = InferenceBudgetExhausted()
                log.warning("inference.failed task=%s provider=%s model=%s route=%s code=%s", *log_fields,
                            error.code)
                raise error from None
            finally:
                grant.used(_counters(run_usage, time.monotonic() - started))
        usage = _usage(result.usage)
        log.info("inference.ok task=%s provider=%s model=%s route=%s requests=%d input_tokens=%d "
                 "output_tokens=%d unmeasured=%d", *log_fields, usage.requests, usage.input_tokens,
                 usage.output_tokens, usage.unmeasured_requests)
        provenance = ModelProvenance(provider=route.provider.id, model=route.model_name, route=route.role,
                                     prompt_version=prompt_version, produced_at=datetime.now(UTC))
        return StructuredResult(result.output, provenance, usage,
                                primary_error.code if route.role == "fallback" and primary_error else None)


def _counters(run_usage: RunUsage, elapsed_s: float) -> Counters:
    u = _usage(run_usage)
    return Counters(requests=u.requests, input_tokens=u.input_tokens, output_tokens=u.output_tokens,
                    tool_calls=u.tool_calls, model_ms=round(elapsed_s * 1000), unmeasured_requests=u.unmeasured_requests)
