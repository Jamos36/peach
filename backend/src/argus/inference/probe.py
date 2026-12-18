"""Capability probes.

openai_compatible: GET <base_url>/models (lists models; every assigned and fallback model must be listed).
rest: GET <base_url><rest.health_path> when configured.
Either kind, when `probe_structured_output` is set: one structured-output request with a fixed, non-sensitive
prompt to the first assigned model. Outcomes carry a code and fixed message only (stored by `status`).
"""

import time

import httpx
from pydantic import BaseModel
from pydantic_ai import Agent

from argus.settings import Settings

from .clients import auth_headers, http_client, raise_for_status, read_key
from .config import ModelProvider
from .errors import InferenceError, ModelCallFailed
from .routing import Route
from .scheduler import INTERACTIVE
from .service import Inference, Limits
from .status import ProbeResult

PROBE_TIMEOUT_SECONDS = 15.0
PROBE_PROMPT = "Connection test. Set the field ok to true."
# Fixed bounds for the fixed probe prompt; not an operating budget for analysis.
PROBE_LIMITS = Limits(requests=2, output_retries=1, tool_calls=2, total_tokens=None,
                      timeout_seconds=PROBE_TIMEOUT_SECONDS)


class _ProbeOutput(BaseModel):
    ok: bool


def _failed(exc: InferenceError, **kw) -> ProbeResult:
    return ProbeResult(outcome="failed", code=exc.code, message=exc.message, **kw)


async def probe(cfg: ModelProvider, settings: Settings, *,
                transport: httpx.AsyncBaseTransport | None = None) -> ProbeResult:
    models = sorted(set(cfg.assignments.values()) | set(cfg.fallback_for.values()))
    listed: int | None = None
    missing: tuple[str, ...] = ()
    latency: int | None = None
    path = "/models" if cfg.kind == "openai_compatible" else cfg.rest.health_path  # type: ignore[union-attr]
    if path is None and not cfg.probe_structured_output:
        return ProbeResult(outcome="unavailable", code="probe_not_configured",
                           message="set a health path or enable the structured-output probe for this provider")
    try:
        key = read_key(cfg, settings)
        if path is not None:
            async with http_client(cfg, settings, timeout=PROBE_TIMEOUT_SECONDS, transport=transport) as client:
                started = time.perf_counter()
                try:
                    response = await client.get(cfg.base_url.rstrip("/") + path, headers=auth_headers(cfg, key))
                except httpx.TimeoutException:
                    raise ModelCallFailed("timeout", "the model endpoint did not answer in time") from None
                except httpx.TransportError:
                    raise ModelCallFailed("connection_failed", "the model endpoint could not be reached") from None
                latency = round((time.perf_counter() - started) * 1000)
                raise_for_status(response.status_code)
                if cfg.kind == "openai_compatible":
                    try:
                        ids = {m["id"] for m in response.json()["data"] if isinstance(m.get("id"), str)}
                    except (ValueError, KeyError, TypeError, AttributeError):
                        raise ModelCallFailed("invalid_response", "the endpoint did not answer with a model list") \
                            from None
                    listed, missing = len(ids), tuple(m for m in models if m not in ids)
    except InferenceError as exc:
        return _failed(exc, latency_ms=latency)
    detail = {"latency_ms": latency, "models_listed": listed, "missing_models": missing}
    if missing:
        return ProbeResult(outcome="failed", code="model_not_listed",
                           message=f"{len(missing)} assigned model(s) are not listed by the endpoint", **detail)
    if cfg.probe_structured_output:
        if not cfg.assignments:
            return ProbeResult(outcome="failed", code="no_assigned_model",
                               message="the structured-output probe needs an assigned model", **detail)
        task, model_name = min(cfg.assignments.items())
        route = Route(task, cfg, model_name, "primary")
        try:  # fixed non-sensitive prompt: no data-class check applies
            agent = Agent(output_type=_ProbeOutput, retries={"output": PROBE_LIMITS.output_retries})
            await Inference(settings, [cfg], transport=transport)._run_on_route(
                route, agent, None, [PROBE_PROMPT], PROBE_LIMITS, "probe/1", None, INTERACTIVE)
        except InferenceError as exc:
            return ProbeResult(outcome="failed", code=f"structured_output_{exc.code}",
                               message="the structured-output test request failed: " + exc.message,
                               structured_output="failed", **detail)
        return ProbeResult(outcome="connected", structured_output="ok", **detail)
    return ProbeResult(outcome="connected", **detail)
