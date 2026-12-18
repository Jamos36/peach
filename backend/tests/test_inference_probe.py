"""07A: capability probes, stored probe status, POST /settings/models/{id}/test and GET /inference/status."""

import asyncio
import json
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from argus.app import create_app
from argus.auth import create_session, create_user
from argus.inference.config import KNOWN_TASKS, ModelProvider
from argus.inference.probe import probe
from argus.settings import Settings

KEY_VALUE = "secret-value-p2"


def completion(args: dict) -> dict:
    tc = {"id": "call-1", "type": "function", "function": {"name": "final_result", "arguments": json.dumps(args)}}
    return {"id": "res-1", "object": "chat.completion", "created": 0, "model": "m-1",
            "choices": [{"index": 0, "finish_reason": "tool_calls",
                         "message": {"role": "assistant", "content": None, "tool_calls": [tc]}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}}


class Endpoint:
    def __init__(self, models=("m-1",), status=200, structured=None):
        self.models, self.status, self.structured, self.seen = models, status, structured, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append((request.method, request.url.path))
        if self.status != 200:
            return httpx.Response(self.status, headers={"location": "http://llm-a.internal/x"},
                                  json={"detail": KEY_VALUE})
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"object": "list", "data": [{"id": m} for m in self.models]})
        return httpx.Response(200, json=completion(self.structured))

    @property
    def transport(self):
        return httpx.MockTransport(self)


@pytest.fixture
def settings(tmp_path):
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "key-1").write_text(KEY_VALUE, encoding="utf-8")
    return Settings(secrets_dir=tmp_path / "secrets", state_dir=tmp_path / "state",
                    egress_allowlist={"llm-a.internal"}, egress_http_allowlist={"llm-a.internal"},
                    enabled_modules={"inference"}, worker_in_process=False)


def provider(**kw) -> ModelProvider:
    return ModelProvider.model_validate(
        {"id": "prov-a", "kind": "openai_compatible", "base_url": "http://llm-a.internal/v1", "secret_ref": "key-1",
         "assignments": {"discovery.context": "m-1"}, "allowed_data_classes": ["metadata"]} | kw)


def test_probe_lists_models_and_checks_assignments(settings):
    endpoint = Endpoint(models=("m-1", "m-9"))
    result = asyncio.run(probe(provider(), settings, transport=endpoint.transport))
    assert result.outcome == "connected" and result.models_listed == 2 and isinstance(result.latency_ms, int)
    assert result.structured_output == "not_run" and endpoint.seen == [("GET", "/v1/models")]
    result = asyncio.run(probe(provider(fallback_for={"assistant.plan": "m-2"}), settings,
                               transport=Endpoint().transport))
    assert (result.outcome, result.code, result.missing_models) == ("failed", "model_not_listed", ("m-2",))


def test_probe_structured_output(settings):
    ok = Endpoint(structured={"ok": True})
    result = asyncio.run(probe(provider(probe_structured_output=True), settings, transport=ok.transport))
    assert (result.outcome, result.structured_output) == ("connected", "ok")
    assert ok.seen == [("GET", "/v1/models"), ("POST", "/v1/chat/completions")]
    bad = Endpoint(structured={"ok": "maybe"})
    result = asyncio.run(probe(provider(probe_structured_output=True), settings, transport=bad.transport))
    assert (result.outcome, result.code, result.structured_output) == \
        ("failed", "structured_output_invalid_model_output", "failed")


@pytest.mark.parametrize(("status", "code"), [(401, "unauthorized"), (301, "endpoint_redirect"),
                                              (500, "unavailable")])
def test_probe_failures_are_codes_only(settings, status, code):
    result = asyncio.run(probe(provider(), settings, transport=Endpoint(status=status).transport))
    assert (result.outcome, result.code) == ("failed", code) and KEY_VALUE not in result.model_dump_json()


def test_probe_trust_and_rest_without_probe(settings):
    result = asyncio.run(probe(provider(base_url="https://llm-a.internal/v1"), settings,
                               transport=Endpoint().transport))
    assert result.code == "trust_not_configured"
    rest = provider(kind="rest", rest={"request_template": {"q": "{{prompt}}"}, "response_path": ["out"]})
    result = asyncio.run(probe(rest, settings, transport=Endpoint().transport))
    assert (result.outcome, result.code) == ("unavailable", "probe_not_configured")
    rest = provider(kind="rest", rest={"request_template": {"q": "{{prompt}}"}, "response_path": ["out"],
                                       "health_path": "/health"})
    endpoint = Endpoint()
    assert asyncio.run(probe(rest, settings, transport=endpoint.transport)).outcome == "connected"
    assert endpoint.seen == [("GET", "/v1/health")]


@pytest.fixture
def api(settings):
    app = create_app(settings)
    with app.state.db.transaction() as conn:
        admin = create_user(conn, "admin-1", "testpass0001", {"admin"})
        analyst = create_user(conn, "user-a", "testpass0001", {"analyst"})
        h = {"Authorization": f"Bearer {create_session(conn, admin, timedelta(hours=1))}"}
        a = {"Authorization": f"Bearer {create_session(conn, analyst, timedelta(hours=1))}"}
    return app, TestClient(app), h, a


def test_model_test_route_records_probe(api):
    app, c, h, a = api
    app.state.inference_transport = Endpoint().transport
    body = provider().model_dump(mode="json")
    assert c.put("/api/v1/settings/models/prov-a", json=body, headers=h).json()["connection"]["state"] == "saved"
    r = c.post("/api/v1/settings/models/prov-a/test", headers=h)
    assert r.status_code == 200
    view = r.json()
    assert view["connection"]["state"] == "connected" and view["probe"]["models_listed"] == 1
    listed = c.get("/api/v1/settings/models", headers=h).json()
    assert listed[0]["connection"]["state"] == "connected"
    c.put("/api/v1/settings/models/prov-a", json=body, headers=h)
    assert c.get("/api/v1/settings/models", headers=h).json()[0]["connection"]["state"] == "saved"
    app.state.inference_transport = Endpoint(status=401).transport
    r = c.post("/api/v1/settings/models/prov-a/test", headers=h)
    assert r.json()["connection"]["code"] == "unauthorized" and KEY_VALUE not in r.text
    assert c.post("/api/v1/settings/models/absent/test", headers=h).status_code == 404
    assert c.post("/api/v1/settings/models/prov-a/test", headers=a).status_code == 403


def test_model_test_route_when_module_disabled(settings, tmp_path):
    app = create_app(settings.model_copy(update={"enabled_modules": frozenset()}))
    app.state.inference_transport = httpx.MockTransport(lambda r: pytest.fail("no request expected"))
    with app.state.db.transaction() as conn:
        admin = create_user(conn, "admin-1", "testpass0001", {"admin"})
        h = {"Authorization": f"Bearer {create_session(conn, admin, timedelta(hours=1))}"}
    c = TestClient(app)
    c.put("/api/v1/settings/models/prov-a", json=provider().model_dump(mode="json"), headers=h)
    r = c.post("/api/v1/settings/models/prov-a/test", headers=h).json()
    assert (r["connection"]["state"], r["connection"]["code"]) == ("unavailable", "module_unavailable")


def test_inference_status_reports_routes_without_endpoints(api):
    app, c, h, a = api
    app.state.inference_transport = Endpoint().transport
    c.put("/api/v1/settings/models/prov-a", json=provider().model_dump(mode="json"), headers=h)
    fallback = provider(id="prov-b", assignments={"custom.task": "m-3"}, fallback_for={"discovery.context": "m-2"})
    c.put("/api/v1/settings/models/prov-b", json=fallback.model_dump(mode="json"), headers=h)
    dup = provider(id="prov-c", assignments={"custom.task": "m-4"})
    c.put("/api/v1/settings/models/prov-c", json=dup.model_dump(mode="json"), headers=h)
    c.post("/api/v1/settings/models/prov-a/test", headers=h)
    r = c.get("/api/v1/inference/status", headers=a)
    assert r.status_code == 200 and "llm-a.internal" not in r.text
    status = r.json()
    tasks = {t["task"]: t for t in status["tasks"]}
    assert status["module"] == "available" and set(KNOWN_TASKS) <= tasks.keys()
    ctx = tasks["discovery.context"]
    assert ctx["state"] == "configured" and ctx["primary"] == {"provider": "prov-a", "model": "m-1",
                                                               "probe": "connected", "probe_code": None}
    assert ctx["fallback"]["provider"] == "prov-b" and ctx["fallback"]["probe"] == "saved"
    assert tasks["custom.task"]["state"] == "ambiguous"
    assert tasks["assistant.plan"] == {"task": "assistant.plan", "state": "not_configured", "primary": None,
                                       "fallback": None}
