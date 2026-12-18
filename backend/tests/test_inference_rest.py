"""07A: configurable REST provider (request template, response path) and provider configuration validation."""

import asyncio
import json

import httpx
import pytest
from pydantic import BaseModel, ValidationError

from argus.inference.config import ModelProvider
from argus.inference.errors import EndpointRedirect, InvalidModelOutput, ModelCallFailed
from argus.inference.service import Inference, Limits
from argus.settings import Settings

KEY_VALUE = "secret-value-r4"
LIMITS = Limits(requests=4, output_retries=1, tool_calls=4, total_tokens=None, timeout_seconds=5)
TEMPLATE = {"engine": "{{model}}", "input": {"text": "{{prompt}}", "turns": "{{messages}}"},
            "format": "{{schema}}", "note": "literal {{prompt}} stays"}


class Out(BaseModel):
    label: str


@pytest.fixture
def settings(tmp_path):
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "key-r").write_text(KEY_VALUE, encoding="utf-8")
    return Settings(secrets_dir=tmp_path / "secrets", state_dir=tmp_path / "state",
                    egress_allowlist={"rest-a.internal"}, egress_http_allowlist={"rest-a.internal"})


def rest_provider(**rest) -> ModelProvider:
    options = {"path": "/generate", "request_template": TEMPLATE, "response_path": ["result", 0, "output"],
               "auth_header": "X-Api-Key", "auth_scheme": ""} | rest
    return ModelProvider(id="prov-r", kind="rest", base_url="http://rest-a.internal/api", secret_ref="key-r",
                         assignments={"task.x": "m-r"}, allowed_data_classes=["metadata"], rest=options)


def serve(*answers):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        status, body = answers[min(len(seen), len(answers)) - 1]
        if 300 <= status < 400:
            return httpx.Response(status, headers={"location": "http://rest-a.internal/other"})
        return httpx.Response(status, json=body)

    return httpx.MockTransport(handler), seen


def run(cfg, settings, transport):
    service = Inference(settings, [cfg], transport=transport)
    return asyncio.run(service.run_structured("task.x", Out, ["prompt-r1"], {"metadata"}, LIMITS,
                                              prompt_version="t/1", instructions="instr-r1"))


def test_rest_template_and_response_path_give_validated_output(settings):
    transport, seen = serve((200, {"result": [{"output": json.dumps({"label": "tok-r"})}]}))
    result = run(rest_provider(), settings, transport)
    assert result.output == Out(label="tok-r")
    assert result.usage.unmeasured_requests == 1 and result.usage.input_tokens == 0  # never estimated
    (req,) = seen
    body = json.loads(req.content)
    assert req.method == "POST" and req.url.path == "/api/generate" and req.headers["x-api-key"] == KEY_VALUE
    assert body["engine"] == "m-r" and body["note"] == "literal {{prompt}} stays"
    assert body["format"]["required"] == ["label"]
    assert "prompt-r1" in body["input"]["text"] and '"label"' in body["input"]["text"]
    assert body["input"]["turns"][:2] == [{"role": "system", "content": "instr-r1"},
                                          {"role": "user", "content": "prompt-r1"}]


def test_rest_object_output_accepted(settings):
    transport, _ = serve((200, {"result": [{"output": {"label": "tok-o"}}]}))
    assert run(rest_provider(), settings, transport).output.label == "tok-o"


def test_rest_invalid_output_retries_with_feedback_then_fails(settings):
    transport, seen = serve((200, {"result": [{"output": "not json"}]}))
    with pytest.raises(InvalidModelOutput):
        run(rest_provider(), settings, transport)
    assert len(seen) == LIMITS.output_retries + 1
    turns = json.loads(seen[-1].content)["input"]["turns"]
    assert [t["role"] for t in turns[-2:]] == ["assistant", "user"]  # previous answer and the retry prompt


@pytest.mark.parametrize(("answer", "error", "code"), [
    ((200, {"other": 1}), ModelCallFailed, "response_path_missing"),
    ((302, {}), EndpointRedirect, "endpoint_redirect"),
    ((503, {}), ModelCallFailed, "unavailable"),
    ((403, {"detail": KEY_VALUE}), ModelCallFailed, "unauthorized"),
])
def test_rest_failures_map_to_safe_codes(settings, answer, error, code):
    transport, seen = serve(answer)
    with pytest.raises(error) as e:
        run(rest_provider(), settings, transport)
    assert e.value.code == code and KEY_VALUE not in str(e.value) and len(seen) == 1


def test_provider_config_validation():
    with pytest.raises(ValidationError):
        rest_provider(request_template={"text": "prefix {{prompt}}"})  # no whole-value placeholder
    with pytest.raises(ValidationError):
        ModelProvider(id="prov-r", kind="rest", base_url="http://rest-a.internal/api")  # rest options missing
    with pytest.raises(ValidationError):
        ModelProvider(id="prov-a", kind="openai_compatible", base_url="http://rest-a.internal/v1",
                      rest={"request_template": TEMPLATE, "response_path": ["x"]})
    with pytest.raises(ValidationError):
        ModelProvider(id="prov-a", kind="openai_compatible", base_url="http://rest-a.internal/v1",
                      assignments={"task.x": "m-1"}, fallback_for={"task.x": "m-2"})
    with pytest.raises(ValidationError):
        rest_provider(path="/x?key=1")
