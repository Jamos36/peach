"""Pydantic AI models for configured providers, built on the egress-checked HTTP client.

Every model client: allowlist check per request (argus.net), redirects never followed (any 3xx is an error),
https only with the internal CA bundle, secret read from the mount when the client is built, no SDK retries.
"""

import json
import logging
import ssl
from collections.abc import Sequence
from typing import Any

import httpx
import pydantic_ai
from openai import AsyncOpenAI
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    SystemPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai_compatible import OpenAICompatibleProvider
from pydantic_ai.usage import RequestUsage

from argus.net import EgressDenied, async_egress_client, check_endpoint
from argus.settings import Settings

from .config import ModelProvider, RestOptions
from .errors import EgressBlocked, EndpointRedirect, ModelCallFailed, SecretMissing, TrustNotConfigured

# Air gap: no first-run banner, and with it no update check against a public host.
pydantic_ai.BANNER_ENABLED = False
# The OpenAI SDK logs request options (prompts included) at DEBUG; keep it at WARNING whatever the root level.
logging.getLogger("openai").setLevel(logging.WARNING)

SCHEMA_NOTE = "Answer with only a JSON object that matches this JSON schema:"


class _RejectRedirects(httpx.AsyncBaseTransport):
    """Turns any 3xx answer into EndpointRedirect: model calls never follow redirects."""

    def __init__(self, inner: httpx.AsyncBaseTransport):
        self.inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self.inner.handle_async_request(request)
        if 300 <= response.status_code < 400:
            await response.aclose()
            raise EndpointRedirect()
        return response

    async def aclose(self) -> None:
        await self.inner.aclose()


def http_client(cfg: ModelProvider, settings: Settings, *, timeout: float,
                transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    """Egress-checked client for this provider. Raises before any I/O on allowlist or trust problems.

    `transport` replaces the network transport (tests); allowlist, redirect and trust checks still apply.
    """
    try:
        url = check_endpoint(cfg.base_url, settings)
    except EgressDenied:
        raise EgressBlocked() from None
    if url.scheme == "https" and (settings.ca_bundle is None or not settings.ca_bundle.is_file()):
        raise TrustNotConfigured()
    if transport is None:
        verify: ssl.SSLContext | bool = True
        if url.scheme == "https":
            verify = ssl.create_default_context(cafile=str(settings.ca_bundle))
        transport = httpx.AsyncHTTPTransport(verify=verify)
    return async_egress_client(settings, transport=_RejectRedirects(transport), follow_redirects=False,
                               timeout=timeout)


def read_key(cfg: ModelProvider, settings: Settings) -> str | None:
    if cfg.secret_ref is None:
        return None
    try:
        return settings.read_secret(cfg.secret_ref).get_secret_value()
    except (OSError, ValueError):
        raise SecretMissing() from None


def auth_headers(cfg: ModelProvider, key: str | None) -> dict[str, str]:
    if key is None:
        return {}
    if cfg.kind == "rest":
        assert cfg.rest is not None
        return {cfg.rest.auth_header: f"{cfg.rest.auth_scheme} {key}" if cfg.rest.auth_scheme else key}
    return {"Authorization": f"Bearer {key}"}


async def _drop_authorization(request: httpx.Request) -> None:
    request.headers.pop("authorization", None)


def build_model(cfg: ModelProvider, model_name: str, client: httpx.AsyncClient, key: str | None) -> Model:
    if cfg.kind == "openai_compatible":
        if key is None:  # keyless internal endpoint: the SDK insists on a key, so send none at all
            client.event_hooks["request"] = [*client.event_hooks["request"], _drop_authorization]
        sdk = AsyncOpenAI(base_url=cfg.base_url, api_key=key or "unused", http_client=client, max_retries=0,
                          organization="", project="")
        return OpenAIChatModel(model_name, provider=OpenAICompatibleProvider(cfg.id, openai_client=sdk))
    assert cfg.rest is not None
    return _rest_model(cfg.base_url, cfg.rest, model_name, client, auth_headers(cfg, key))


# REST provider ---------------------------------------------------------------------------------------------

def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, Sequence):
        return "\n".join(c for c in content if isinstance(c, str))  # non-text content is not sent to REST routes
    return str(content)


def flatten_messages(messages: list[ModelMessage], instructions: str | None) -> list[dict[str, str]]:
    """Messages as plain {role, content} pairs, in order."""
    out = [{"role": "system", "content": instructions}] if instructions else []
    for message in messages:
        for part in message.parts:
            if isinstance(message, ModelRequest):
                if isinstance(part, SystemPromptPart):
                    out.append({"role": "system", "content": part.content})
                elif isinstance(part, UserPromptPart):
                    out.append({"role": "user", "content": _text(part.content)})
                elif isinstance(part, RetryPromptPart):
                    out.append({"role": "user", "content": part.model_response()})
                elif isinstance(part, ToolReturnPart):
                    out.append({"role": "user", "content": part.model_response_str()})
            elif isinstance(part, TextPart):
                out.append({"role": "assistant", "content": part.content})
            elif isinstance(part, ToolCallPart):
                out.append({"role": "assistant", "content": part.args_as_json_str()})
    return out


def render_template(value: Any, values: dict[str, Any]) -> Any:
    if isinstance(value, str):
        return values.get(value, value)
    if isinstance(value, dict):
        return {k: render_template(v, values) for k, v in value.items()}
    if isinstance(value, list):
        return [render_template(v, values) for v in value]
    return value


def _extract(data: Any, path: tuple[str | int, ...]) -> Any:
    for step in path:
        if isinstance(step, int) and isinstance(data, list) and -len(data) <= step < len(data) or isinstance(step, str) and isinstance(data, dict) and step in data:
            data = data[step]
        else:
            return None
    return data


def raise_for_status(status: int) -> None:
    if status < 400:
        return
    if status in (401, 403):
        raise ModelCallFailed("unauthorized", "the model endpoint refused the configured credentials")
    if status == 404:
        raise ModelCallFailed("not_found", "the model endpoint or model was not found")
    if status == 429 or status >= 500:
        raise ModelCallFailed("unavailable", "the model endpoint is unavailable or rate limited",
                              fallback_eligible=True)
    raise ModelCallFailed("request_rejected", "the model endpoint rejected the request")


def _rest_model(base_url: str, rest: RestOptions, model_name: str, client: httpx.AsyncClient,
                headers: dict[str, str]) -> FunctionModel:
    url = base_url.rstrip("/") + rest.path

    async def call(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        conversation = flatten_messages(messages, info.instructions)
        schema = info.output_tools[0].parameters_json_schema if info.output_tools else None
        prompt = "\n\n".join(f"{m['role']}: {m['content']}" for m in conversation)
        if schema is not None:
            prompt += f"\n\n{SCHEMA_NOTE}\n{json.dumps(schema)}"
        body = render_template(rest.request_template, {"{{prompt}}": prompt, "{{messages}}": conversation,
                                                        "{{schema}}": schema, "{{model}}": model_name})
        try:
            response = await client.post(url, json=body, headers=headers)
        except httpx.TimeoutException:
            raise ModelCallFailed("timeout", "the model endpoint did not answer in time",
                                  fallback_eligible=True) from None
        except httpx.TransportError:
            raise ModelCallFailed("connection_failed", "the model endpoint could not be reached",
                                  fallback_eligible=True) from None
        raise_for_status(response.status_code)
        try:
            output = _extract(response.json(), rest.response_path)
        except ValueError:
            raise ModelCallFailed("invalid_response", "the model endpoint did not answer with JSON") from None
        if output is None:
            raise ModelCallFailed("response_path_missing", "the configured response path is not in the answer")
        usage = RequestUsage()
        usage.unmeasured_requests = 1  # REST routes report no token counts; never estimated
        if not info.output_tools:
            part = TextPart(output if isinstance(output, str) else json.dumps(output))
        else:
            part = ToolCallPart(info.output_tools[0].name, output if isinstance(output, str) else json.dumps(output))
        return ModelResponse(parts=[part], usage=usage)

    return FunctionModel(call, model_name=model_name)
