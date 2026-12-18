"""07A: routing, data-class checks, redirects, egress, trust, secrets and validated structured output.

Endpoints are emulated with httpx.MockTransport; content is opaque structural tokens only.
"""

import asyncio
import json
import logging

import httpx
import pytest
from pydantic import BaseModel
from pydantic_ai.models.test import TestModel

from argus.inference.config import ModelProvider
from argus.inference.errors import (
    DataClassNotAllowed,
    EgressBlocked,
    EndpointRedirect,
    InferenceLimitExceeded,
    InvalidModelOutput,
    ModelCallFailed,
    ModelRouteUnavailable,
    TrustNotConfigured,
)
from argus.inference.service import Inference, Limits, RouteModel
from argus.settings import Settings

KEY_VALUE = "secret-value-x9"
PROMPT = "prompt-sentinel-7"
LIMITS = Limits(requests=4, output_retries=1, tool_calls=4, total_tokens=None, timeout_seconds=5)


class Out(BaseModel):
    label: str
    n: int


def completion(args: dict | str, tool: str = "final_result") -> dict:
    tc = {"id": "call-1", "type": "function",
          "function": {"name": tool, "arguments": args if isinstance(args, str) else json.dumps(args)}}
    return {"id": "res-1", "object": "chat.completion", "created": 0, "model": "m-1",
            "choices": [{"index": 0, "finish_reason": "tool_calls",
                         "message": {"role": "assistant", "content": None, "tool_calls": [tc]}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}}


class Server:
    """OpenAI-compatible endpoint per host. `answers[host]` is a list of (status, json) used in order (last repeats)."""

    def __init__(self, **answers):
        self.answers = {h.replace("_", "-") + ".internal": a for h, a in answers.items()}
        self.seen: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        queue = self.answers[request.url.host]
        status, body = queue.pop(0) if len(queue) > 1 else queue[0]
        if 300 <= status < 400:
            return httpx.Response(status, headers={"location": "https://elsewhere.internal/v1/chat/completions"})
        return httpx.Response(status, json=body)

    def hosts(self) -> list[str]:
        return [r.url.host for r in self.seen]


def fail_if_called(request: httpx.Request) -> httpx.Response:
    raise AssertionError("no request may be sent")


@pytest.fixture
def settings(tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "key-1").write_text(KEY_VALUE, encoding="utf-8")
    hosts = {"llm-a.internal", "llm-b.internal", "elsewhere.internal"}
    return Settings(secrets_dir=secrets, state_dir=tmp_path / "state", egress_allowlist=hosts,
                    egress_http_allowlist=hosts)


def provider(id="prov-a", host="llm-a", **kw) -> ModelProvider:
    base = {"id": id, "kind": "openai_compatible", "base_url": f"http://{host}.internal/v1", "secret_ref": "key-1",
            "assignments": {"task.x": "m-1"}, "allowed_data_classes": ["metadata"]}
    return ModelProvider.model_validate(base | kw)


def run(service: Inference, data_classes=("metadata",), task="task.x"):
    return asyncio.run(service.run_structured(task, Out, [PROMPT], data_classes, LIMITS, prompt_version="t/1"))


def test_compatible_endpoint_returns_validated_structured_output(settings):
    server = Server(llm_a=[(200, completion({"label": "tok-a", "n": 3}))])
    result = run(Inference(settings, [provider()], transport=httpx.MockTransport(server)))
    assert result.output == Out(label="tok-a", n=3)
    p = result.provenance
    assert (p.provider, p.model, p.route, p.prompt_version) == ("prov-a", "m-1", "primary", "t/1")
    assert (result.usage.requests, result.usage.input_tokens, result.usage.output_tokens) == (1, 5, 2)
    assert result.fallback_after is None
    (req,) = server.seen
    body = json.loads(req.content)
    assert req.url.path == "/v1/chat/completions" and req.headers["authorization"] == f"Bearer {KEY_VALUE}"
    assert body["model"] == "m-1" and body["tools"][0]["function"]["parameters"]["required"] == ["label", "n"]
    assert PROMPT in req.content.decode()


def test_schema_violation_retries_then_invalid_output(settings):
    server = Server(llm_a=[(200, completion({"label": 1}))])
    with pytest.raises(InvalidModelOutput) as e:
        run(Inference(settings, [provider()], transport=httpx.MockTransport(server)))
    assert e.value.code == "invalid_model_output"
    assert len(server.seen) == LIMITS.output_retries + 1


def test_retry_recovers_with_valid_second_answer(settings):
    server = Server(llm_a=[(200, completion("not json")), (200, completion({"label": "tok-b", "n": 1}))])
    result = run(Inference(settings, [provider()], transport=httpx.MockTransport(server)))
    assert result.output.label == "tok-b" and result.usage.requests == 2


def test_disallowed_data_class_blocked_before_transmission(settings):
    service = Inference(settings, [provider()], transport=httpx.MockTransport(fail_if_called))
    with pytest.raises(DataClassNotAllowed) as e:
        run(service, data_classes=("metadata", "identity"))
    assert e.value.classes == ("identity",) and e.value.code == "data_class_not_allowed"
    with pytest.raises(DataClassNotAllowed):
        service.get_model("task.x", {"command_text"}, timeout=1)
    with pytest.raises(ValueError, match="declare"):
        run(service, data_classes=())


def test_missing_or_ambiguous_route_has_no_fallback(settings):
    transport = httpx.MockTransport(fail_if_called)
    other = provider("prov-b", "llm-b", assignments={"task.y": "m-2"}, allowed_data_classes=["metadata"])
    with pytest.raises(ModelRouteUnavailable) as e:
        run(Inference(settings, [other], transport=transport))
    assert e.value.code == "route_not_configured"
    # A provider approved only as fallback does not serve a task without a primary route.
    fb = provider("prov-b", "llm-b", assignments={}, fallback_for={"task.x": "m-2"})
    with pytest.raises(ModelRouteUnavailable):
        run(Inference(settings, [fb], transport=transport))
    twice = [provider(), provider("prov-b", "llm-b")]
    with pytest.raises(ModelRouteUnavailable) as e:
        run(Inference(settings, twice, transport=transport))
    assert e.value.code == "route_ambiguous"


def test_primary_failure_without_approved_fallback_never_reroutes(settings):
    server = Server(llm_a=[(503, {})], llm_b=[(200, completion({"label": "tok-b", "n": 1}))])
    other = provider("prov-b", "llm-b", assignments={"task.y": "m-2"})  # serves another task, not approved here
    with pytest.raises(ModelCallFailed) as e:
        run(Inference(settings, [provider(), other], transport=httpx.MockTransport(server)))
    assert e.value.code == "unavailable" and server.hosts() == ["llm-a.internal"]


def test_approved_fallback_used_after_availability_failure(settings):
    server = Server(llm_a=[(503, {})], llm_b=[(200, completion({"label": "tok-b", "n": 2}))])
    fb = provider("prov-b", "llm-b", assignments={}, fallback_for={"task.x": "m-2"})
    result = run(Inference(settings, [provider(), fb], transport=httpx.MockTransport(server)))
    assert result.output.n == 2 and result.fallback_after == "unavailable"
    assert (result.provenance.provider, result.provenance.model, result.provenance.route) == \
        ("prov-b", "m-2", "fallback")
    assert server.hosts() == ["llm-a.internal", "llm-b.internal"]


def test_fallback_blocked_when_its_data_classes_disallow(settings):
    server = Server(llm_a=[(503, {})], llm_b=[(200, completion({"label": "tok-b", "n": 2}))])
    fb = provider("prov-b", "llm-b", assignments={}, fallback_for={"task.x": "m-2"}, allowed_data_classes=["other"])
    with pytest.raises(DataClassNotAllowed) as e:
        run(Inference(settings, [provider(), fb], transport=httpx.MockTransport(server)))
    assert e.value.provider_id == "prov-b" and server.hosts() == ["llm-a.internal"]


@pytest.mark.parametrize(("status", "code"), [(401, "unauthorized"), (400, "request_rejected"), (302, "endpoint_redirect")])
def test_policy_and_request_failures_do_not_fall_back(settings, status, code):
    server = Server(llm_a=[(status, {})], llm_b=[(200, completion({"label": "tok-b", "n": 2}))])
    fb = provider("prov-b", "llm-b", assignments={}, fallback_for={"task.x": "m-2"})
    with pytest.raises(Exception) as e:
        run(Inference(settings, [provider(), fb], transport=httpx.MockTransport(server)))
    assert e.value.code == code and server.hosts() == ["llm-a.internal"]


def test_redirect_is_not_followed(settings):
    server = Server(llm_a=[(307, {})], elsewhere=[(200, completion({"label": "tok-a", "n": 3}))])
    with pytest.raises(EndpointRedirect):
        run(Inference(settings, [provider()], transport=httpx.MockTransport(server)))
    assert server.hosts() == ["llm-a.internal"]


def test_off_allowlist_endpoint_blocked_before_transmission(settings):
    off = provider(base_url="http://unlisted.internal/v1")
    with pytest.raises(EgressBlocked):
        run(Inference(settings, [off], transport=httpx.MockTransport(fail_if_called)))


def test_https_requires_ca_bundle(settings, tmp_path):
    https = provider(base_url="https://llm-a.internal/v1")
    with pytest.raises(TrustNotConfigured) as e:
        run(Inference(settings, [https], transport=httpx.MockTransport(fail_if_called)))
    assert e.value.code == "trust_not_configured"
    missing = settings.model_copy(update={"ca_bundle": tmp_path / "absent.pem"})
    with pytest.raises(TrustNotConfigured):
        run(Inference(missing, [https], transport=httpx.MockTransport(fail_if_called)))
    bundle = tmp_path / "ca.pem"
    bundle.write_text("placeholder", encoding="utf-8")  # the mock transport performs no TLS
    server = Server(llm_a=[(200, completion({"label": "tok-a", "n": 3}))])
    trusted = settings.model_copy(update={"ca_bundle": bundle})
    assert run(Inference(trusted, [https], transport=httpx.MockTransport(server))).output.n == 3


def test_missing_secret_blocked_before_transmission(settings):
    absent = provider(secret_ref="absent-key")
    with pytest.raises(Exception) as e:
        run(Inference(settings, [absent], transport=httpx.MockTransport(fail_if_called)))
    assert e.value.code == "secret_missing"


def test_secret_prompt_and_output_never_in_errors_or_logs(settings, caplog):
    caplog.set_level(logging.DEBUG)
    echo = {"error": {"message": f"bad key {KEY_VALUE} for {PROMPT}"}}
    server = Server(llm_a=[(401, echo)])
    with pytest.raises(ModelCallFailed) as e:
        run(Inference(settings, [provider()], transport=httpx.MockTransport(server)))
    assert e.value.__cause__ is None and e.value.__suppress_context__
    server = Server(llm_a=[(200, completion({"label": "output-sentinel-3", "n": 3}))])
    run(Inference(settings, [provider()], transport=httpx.MockTransport(server)))
    text = caplog.text + str(e.value)
    for sentinel in (KEY_VALUE, PROMPT, "output-sentinel-3"):
        assert sentinel not in text
    assert "inference.ok task=task.x provider=prov-a model=m-1 route=primary" in caplog.text


def test_usage_limit_maps_to_safe_error(settings, monkeypatch):
    """Pydantic AI TestModel: an output that never validates within the request budget."""
    service = Inference(settings, [provider()], transport=httpx.MockTransport(fail_if_called))

    class _Unused:
        async def aclose(self):
            pass

    def test_route(route, *, timeout):
        return RouteModel(route, TestModel(custom_output_args={"label": 1}), _Unused())

    monkeypatch.setattr(service, "open_route", test_route)
    limits = LIMITS.model_copy(update={"requests": 1, "output_retries": 3})
    with pytest.raises(InferenceLimitExceeded):
        asyncio.run(service.run_structured("task.x", Out, [PROMPT], {"metadata"}, limits, prompt_version="t/1"))
    monkeypatch.setattr(service, "open_route", lambda route, *, timeout: RouteModel(
        route, TestModel(custom_output_args={"label": "tok-c", "n": 4}), _Unused()))
    result = asyncio.run(service.run_structured("task.x", Out, [PROMPT], {"metadata"}, LIMITS, prompt_version="t/1"))
    assert result.output == Out(label="tok-c", n=4)


def test_get_model_returns_bound_primary_route(settings):
    service = Inference(settings, [provider()], transport=httpx.MockTransport(fail_if_called))

    async def go():
        async with service.get_model("task.x", {"metadata"}, timeout=1) as bound:
            return bound.route

    route = asyncio.run(go())
    assert (route.provider.id, route.model_name, route.role) == ("prov-a", "m-1", "primary")


def test_keyless_compatible_endpoint_sends_no_authorization(settings):
    server = Server(llm_a=[(200, completion({"label": "tok-a", "n": 3}))])
    result = run(Inference(settings, [provider(secret_ref=None)], transport=httpx.MockTransport(server)))
    assert result.output.n == 3 and "authorization" not in server.seen[0].headers
