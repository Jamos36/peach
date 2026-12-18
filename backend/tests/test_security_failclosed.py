"""20A fail-closed checks: denied routes, missing credentials, unavailable identity provider, unauthorized fallback.

Every flow runs under a DEBUG log capture; secret file contents, session tokens and the setup token must never
appear in logs or responses. Structural fixtures only (opaque tokens, no records).
"""

import asyncio
import json
import logging
import sys
import types
from datetime import timedelta

import httpx
import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from pydantic import BaseModel

from argus.app import create_app
from argus.auth import ROLES, create_session, create_user
from argus.cases import add_member, create_case
from argus.inference.config import ModelProvider
from argus.inference.errors import DataClassNotAllowed, EgressBlocked, ModelRouteUnavailable, SecretMissing
from argus.inference.service import Inference, Limits
from argus.net import EgressDenied, check_endpoint, egress_client
from argus.registry import MANIFESTS, ModuleRegistry
from argus.registry.manifests import _SRC, _m
from argus.settings import Settings

PW = "testpass0001"
SECRET_VALUE = "placeholder-secret-value-20a"
PROMPT = "prompt-sentinel-20a"
LOOPBACK = ("127.0.0.1", 50000)
LIMITS = Limits(requests=2, output_retries=0, tool_calls=2, total_tokens=None, timeout_seconds=5)


class Out(BaseModel):
    n: int


def _completion(n: int) -> dict:
    tc = {"id": "call-1", "type": "function", "function": {"name": "final_result", "arguments": json.dumps({"n": n})}}
    return {"id": "res-1", "object": "chat.completion", "created": 0, "model": "m-1",
            "choices": [{"index": 0, "finish_reason": "tool_calls",
                         "message": {"role": "assistant", "content": None, "tool_calls": [tc]}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}


class Recorder:
    """Mock network: records every request that would have left the process."""

    def __init__(self, answers: dict[str, tuple[int, dict]] | None = None):
        self.answers, self.seen = answers or {}, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request.url.host)
        status, body = self.answers.get(request.url.host, (200, {}))
        return httpx.Response(status, json=body)


@pytest.fixture(autouse=True)
def no_secret_in_logs(caplog):
    """Every test in this module: secrets and tokens it registers never reach a log record."""
    caplog.set_level(logging.DEBUG)
    forbidden: list[str] = [SECRET_VALUE, PROMPT]
    yield forbidden
    # In teardown caplog.text covers the teardown phase only: read the setup and call records explicitly.
    records = caplog.get_records("setup") + caplog.get_records("call")
    text = "\n".join(f"{r.name} {r.getMessage()} {r.exc_text or ''}" for r in records)
    leaked = [i for i, value in enumerate(forbidden) if value and value in text]
    assert not leaked, f"sensitive values at positions {leaked} appeared in logs"


def _bearer(conn, user_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_session(conn, user_id, timedelta(hours=1))}"}


@pytest.fixture
def world(tmp_path, monkeypatch, no_secret_in_logs):
    """Configured deployment: one user per role, a source module whose test reaches the network via argus.net."""
    probe = types.ModuleType("argus_test_failclosed")

    class Adapter:
        def __init__(self, cfg, settings):
            self.cfg, self.settings = cfg, settings

        async def health(self):
            token = self.settings.read_secret(self.cfg.secret_ref).get_secret_value()
            with egress_client(self.settings, transport=httpx.MockTransport(world_net)) as client:
                client.get(str(self.cfg.options["url"]), headers={"Authorization": f"Bearer {token}"})
            raise AssertionError("egress must have been refused")

    probe.from_source_config = Adapter
    monkeypatch.setitem(sys.modules, "argus_test_failclosed", probe)
    world_net = Recorder()
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "src-token").write_text(SECRET_VALUE, encoding="utf-8")
    (secrets / "model-key").write_text(SECRET_VALUE, encoding="utf-8")
    settings = Settings(state_dir=tmp_path / "state", secrets_dir=secrets, config_dir=tmp_path / "config",
                        egress_allowlist={"src.internal", "llm-a.internal"},
                        enabled_modules={m.id for m in MANIFESTS} | {"probe_src"},
                        worker_in_process=False)
    manifests = list(MANIFESTS) + [
        _m("probe_src", "argus_test_failclosed", {"source.probe_src"}, ("probe retrieval",), contracts=_SRC)]
    registry = ModuleRegistry.resolve(manifests, settings, is_installed=lambda m: True)
    app = create_app(settings, registry)
    model_net = Recorder()
    app.state.inference_transport = httpx.MockTransport(model_net)
    with app.state.db.transaction() as conn:
        users = {role: create_user(conn, f"user-{role}", PW, {role}) for role in sorted(ROLES)}
        users["outsider"] = create_user(conn, "user-outsider", PW, {"analyst"})
        h = {name: _bearer(conn, uid) for name, uid in users.items()}
        case = create_case(conn, "case-1", owner_id=users["analyst"])
        add_member(conn, case, users["approver"])
        grants = {}
        for role, permission in conn.execute("SELECT role, permission FROM role_permissions"):
            grants.setdefault(role, set()).add(permission)
    no_secret_in_logs += [v["Authorization"].split()[1] for v in h.values()]
    no_secret_in_logs.append(_setup_token_or_none(settings))
    client = TestClient(app, client=LOOPBACK)
    return {"forbidden": no_secret_in_logs, "app": app, "c": client, "h": h, "users": users, "case": case, "grants": grants,
            "source_net": world_net, "model_net": model_net}


def _setup_token_or_none(settings: Settings) -> str:
    path = settings.state_dir / "setup-token"
    return path.read_text().strip() if path.exists() else ""


def _api_routes(app) -> list[APIRoute]:
    out = []
    for included in app.router.routes:
        router = getattr(included, "original_router", None)
        out += [r for r in (router.routes if router else [included]) if isinstance(r, APIRoute)]
    return out


def _dependencies(dependant) -> list:
    out = []
    for sub in dependant.dependencies:
        out += [sub.call, *_dependencies(sub)]
    return out


def _required_permission(route: APIRoute) -> str | None:
    for call in _dependencies(route.dependant):
        if getattr(call, "__qualname__", "") == "require.<locals>.check":
            return call.__closure__[0].cell_contents
    return None


def _authenticated(route: APIRoute) -> bool:
    return any(getattr(c, "__name__", "") == "current_principal" for c in _dependencies(route.dependant))


def _concrete(path: str) -> str:
    return path.replace("{", "x-").replace("}", "")


# Intentionally reachable without a session: health/version, first-run setup, sign-in/out and the external alert
# intake (its own per-integration token, tested below).
OPEN_ROUTES = {"/api/v1/health", "/api/v1/version", "/api/v1/setup/status", "/api/v1/setup/admin",
               "/api/v1/auth/login", "/api/v1/auth/logout", "/api/v1/selections/external"}


# Denied routes ---------------------------------------------------------------------------------------------

def test_every_api_route_needs_a_session_except_the_open_list(world):
    routes = _api_routes(world["app"])
    assert len(routes) > 100
    assert {r.path for r in routes if not _authenticated(r)} == OPEN_ROUTES
    for route in routes:
        if route.path in OPEN_ROUTES:
            continue
        for method in sorted(route.methods):
            for headers in ({}, {"Authorization": "Bearer not-a-session"}):
                r = world["c"].request(method, _concrete(route.path), headers=headers)
                assert r.status_code == 401, (method, route.path)
                assert r.json() == {"code": "unauthenticated", "message": "authentication required",
                                    "detail": None}


def test_identity_headers_and_basic_auth_are_not_a_fallback(world):
    """No proxy-header or HTTP Basic sign-in exists: anything but a session token is unauthenticated."""
    c, me = world["c"], "/api/v1/auth/me"
    for headers in ({"X-Remote-User": "user-admin"}, {"X-Forwarded-User": "user-admin"},
                    {"Remote-User": "user-admin"}, {"Authorization": "Basic dXNlci1hZG1pbjp0ZXN0cGFzczAwMDE="},
                    {"Cookie": "argus_session="}):
        r = c.get(me, headers=headers)
        assert r.status_code == 401 and r.json()["code"] == "unauthenticated", headers
    assert c.get(me, headers=world["h"]["admin"]).json()["username"] == "user-admin"


def test_every_permission_route_refuses_roles_without_it(world):
    checked = 0
    for route in _api_routes(world["app"]):
        permission = _required_permission(route)
        if permission is None:
            continue
        lacking = sorted(role for role in ROLES if permission not in world["grants"].get(role, set()))
        assert lacking, permission  # no permission is held by every role
        for method in sorted(route.methods):
            r = world["c"].request(method, _concrete(route.path), headers=world["h"][lacking[0]])
            assert r.status_code == 403, (method, route.path, lacking[0])
            assert r.json() == {"code": "forbidden", "message": "permission required",
                                "detail": {"permission": permission}}
            checked += 1
    assert checked > 100


def test_admin_cannot_read_case_content_and_non_member_gets_plain_404(world):
    c, h, case = world["c"], world["h"], world["case"]
    assert c.get("/api/v1/cases", headers=h["admin"]).json() == {
        "code": "forbidden", "message": "permission required", "detail": {"permission": "cases.read"}}
    member = c.get(f"/api/v1/cases/{case}", headers=h["analyst"])
    assert member.status_code == 200
    denied = c.get(f"/api/v1/cases/{case}", headers=h["outsider"])
    missing = c.get("/api/v1/cases/case-absent", headers=h["outsider"])
    assert denied.status_code == missing.status_code == 404 and denied.json() == missing.json()
    with world["app"].state.db.transaction() as conn:
        outcomes = [r[0] for r in conn.execute("SELECT outcome FROM audit WHERE actor = ? ORDER BY id",
                                               (world["users"]["outsider"],))]
    assert outcomes == ["denied", "missing"]


def test_external_alert_intake_refuses_without_configuration(world):
    r = world["c"].post("/api/v1/selections/external", content=b"{}",
                        headers={"X-Argus-Integration": "int-1", "X-Argus-Token": SECRET_VALUE})
    assert r.status_code == 401 and r.json()["code"] == "external_auth_failed"
    assert SECRET_VALUE not in r.text


# Missing credentials ---------------------------------------------------------------------------------------

def _save_source(world, **kw):
    cfg = {"id": "src-1", "kind": "probe_src", "name": "source-1", "read_only": True, "secret_ref": "src-token",
           "options": {"url": "https://src.internal/health"}} | kw
    r = world["c"].put("/api/v1/sources/src-1", json=cfg, headers=world["h"]["admin"])
    assert r.status_code == 200


def test_source_test_with_unmounted_secret_fails_with_code(world):
    _save_source(world, secret_ref="absent-token")
    r = world["c"].post("/api/v1/sources/src-1/test", headers=world["h"]["admin"])
    view = r.json()
    assert view["secret"] == "missing"
    assert (view["connection"]["state"], view["connection"]["code"]) == ("failed", "secret_missing")
    assert world["source_net"].seen == []


def test_source_test_to_unlisted_host_is_refused_before_io_and_keeps_secret_out(world):
    _save_source(world, options={"url": "https://unlisted.internal/health"})
    r = world["c"].post("/api/v1/sources/src-1/test", headers=world["h"]["admin"])
    assert r.json()["connection"]["code"] == "egress_denied"
    assert {c["code"] for c in r.json()["checks"]} >= {"not_allowlisted"}
    assert world["source_net"].seen == [] and SECRET_VALUE not in r.text
    secrets = world["c"].get("/api/v1/settings/secrets", headers=world["h"]["admin"])
    assert {s["name"] for s in secrets.json()["references"]} == {"src-token", "model-key"}
    assert SECRET_VALUE not in secrets.text


def _save_model(world, **kw):
    cfg = {"id": "prov-a", "kind": "openai_compatible", "base_url": "http://llm-a.internal/v1",
           "secret_ref": "model-key", "assignments": {"discovery.context": "m-1"},
           "allowed_data_classes": ["metadata"]} | kw
    r = world["c"].put("/api/v1/settings/models/prov-a", json=cfg, headers=world["h"]["admin"])
    assert r.status_code == 200
    return world["c"].post("/api/v1/settings/models/prov-a/test", headers=world["h"]["admin"]).json()


@pytest.mark.parametrize(("change", "code"), [
    ({"secret_ref": "absent-key"}, "secret_missing"),
    ({"base_url": "https://llm-a.internal/v1"}, "trust_not_configured"),  # https without ARGUS_CA_BUNDLE
    ({"base_url": "http://llm-a.internal/v1"}, "egress_denied"),  # plain http without the http exception
    ({"base_url": "http://unlisted.internal/v1"}, "egress_denied"),
])
def test_model_probe_fails_closed_before_any_request(world, change, code):
    view = _save_model(world, **change)
    assert (view["connection"]["state"], view["connection"]["code"]) == ("failed", code)
    assert world["model_net"].seen == []
    assert SECRET_VALUE not in json.dumps(view)


def test_model_endpoint_refusing_credentials_echo_stays_out(world):
    world["app"].state.settings = world["app"].state.settings.model_copy(
        update={"egress_http_allowlist": frozenset({"llm-a.internal"})})
    world["model_net"].answers["llm-a.internal"] = (401, {"error": {"message": f"bad key {SECRET_VALUE}"}})
    view = _save_model(world)
    assert view["connection"]["code"] == "unauthorized" and world["model_net"].seen == ["llm-a.internal"]
    assert SECRET_VALUE not in json.dumps(view)


# Unavailable identity provider -----------------------------------------------------------------------------

def test_unconfigured_deployment_offers_setup_only(tmp_path, no_secret_in_logs, caplog):
    """There is no enterprise identity provider to be unavailable: local accounts are the only adapter. With no
    admin yet, sign-in and every other API answer setup_required; the setup token never reaches a log."""
    settings = Settings(state_dir=tmp_path / "state", worker_in_process=False)
    app = create_app(settings)
    no_secret_in_logs.append(_setup_token_or_none(settings))
    assert "first-run setup token written to" in caplog.text  # the capture sees argus logs; path only
    c = TestClient(app, client=LOOPBACK)
    for method, path in (("POST", "/api/v1/auth/login"), ("GET", "/api/v1/auth/me"),
                         ("POST", "/api/v1/admin/users"), ("GET", "/api/v1/settings/diagnostics")):
        r = c.request(method, path, json={"username": "user-a", "password": PW})
        assert r.status_code == 503 and r.json()["code"] == "setup_required", path
    r = c.post("/api/v1/setup/admin", json={"username": "admin-1", "password": PW, "setup_token": "wrong-token"})
    assert r.status_code == 403 and r.json()["code"] == "setup_token_invalid"
    r = TestClient(app, client=("198.51.100.9", 50000)).post(
        "/api/v1/setup/admin", json={"username": "admin-1", "password": PW,
                                     "setup_token": _setup_token_or_none(settings)})
    assert r.status_code == 403 and r.json()["code"] == "setup_local_only"


def test_failed_sign_in_never_falls_back(world):
    c = world["c"]
    r = c.post("/api/v1/auth/login", json={"username": "user-analyst", "password": SECRET_VALUE})
    assert r.status_code == 401 and r.json()["code"] == "invalid_credentials"
    r = c.post("/api/v1/auth/login", json={"username": "unknown-user", "password": SECRET_VALUE})
    assert r.status_code == 401 and r.json()["code"] == "invalid_credentials"
    assert "token" not in r.json() and "argus_session" not in r.headers.get("set-cookie", "")
    ok = c.post("/api/v1/auth/login", json={"username": "user-analyst", "password": PW})
    assert ok.status_code == 200
    token = ok.json()["token"]
    world["forbidden"].append(token)
    assert c.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 200


# Unauthorized fallback -------------------------------------------------------------------------------------

def _provider(pid: str, host: str, **kw) -> ModelProvider:
    return ModelProvider.model_validate(
        {"id": pid, "kind": "openai_compatible", "base_url": f"http://{host}/v1", "secret_ref": "model-key",
         "allowed_data_classes": ["metadata", "identity"]} | kw)


@pytest.fixture
def model_settings(tmp_path):
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "model-key").write_text(SECRET_VALUE, encoding="utf-8")
    hosts = frozenset({"llm-a.internal", "llm-b.internal"})
    return Settings(secrets_dir=tmp_path / "secrets", state_dir=tmp_path / "state", egress_allowlist=hosts,
                    egress_http_allowlist=hosts)


def _run(service: Inference, data_classes):
    return asyncio.run(service.run_structured("task.x", Out, [PROMPT], data_classes, LIMITS, prompt_version="t/1"))


def test_fallback_not_approved_for_data_class_is_refused_before_io(model_settings):
    net = Recorder({"llm-a.internal": (503, {}), "llm-b.internal": (200, _completion(2))})
    primary = _provider("prov-a", "llm-a.internal", assignments={"task.x": "m-1"})
    fallback = _provider("prov-b", "llm-b.internal", fallback_for={"task.x": "m-2"},
                         allowed_data_classes=["metadata"])
    service = Inference(model_settings, [primary, fallback], transport=httpx.MockTransport(net))
    with pytest.raises(DataClassNotAllowed) as e:
        _run(service, {"metadata", "identity"})
    assert e.value.provider_id == "prov-b" and net.seen == ["llm-a.internal"]  # fallback never contacted
    assert _run(service, {"metadata"}).fallback_after == "unavailable"  # approved class: fallback answers


def test_no_fallback_without_explicit_approval_or_after_policy_failure(model_settings):
    net = Recorder({"llm-a.internal": (503, {}), "llm-b.internal": (200, _completion(2))})
    unapproved = _provider("prov-b", "llm-b.internal")  # serves no task and is no approved fallback
    with pytest.raises(ModelRouteUnavailable):
        _run(Inference(model_settings, [unapproved], transport=httpx.MockTransport(net)), {"metadata"})
    primary = _provider("prov-a", "llm-a.internal", assignments={"task.x": "m-1"}, secret_ref="absent-key")
    fallback = _provider("prov-b", "llm-b.internal", fallback_for={"task.x": "m-2"})
    with pytest.raises(SecretMissing):
        _run(Inference(model_settings, [primary, fallback], transport=httpx.MockTransport(net)), {"metadata"})
    off = _provider("prov-a", "llm-z.internal", assignments={"task.x": "m-1"})
    with pytest.raises(EgressBlocked):
        _run(Inference(model_settings, [off, fallback], transport=httpx.MockTransport(net)), {"metadata"})
    assert net.seen == []


def test_egress_refusals(model_settings, monkeypatch):
    s = model_settings.model_copy(update={"egress_allowlist": frozenset({"src.internal:9200", ".corp.internal"}),
                                          "egress_http_allowlist": frozenset()})
    for url, reason in (("https://unlisted.internal/", "host not in egress allowlist"),
                        ("https://src.internal/", "host not in egress allowlist"),  # wrong port
                        ("https://corp.internal/", "host not in egress allowlist"),  # suffix excludes the apex
                        ("https://evilcorp.internal/", "host not in egress allowlist"),
                        ("http://src.internal:9200/", "plain http not allowed for host"),
                        ("ftp://src.internal:9200/", "scheme not allowed")):
        with pytest.raises(EgressDenied) as e:
            check_endpoint(url, s)
        assert str(e.value) == reason, url
    assert check_endpoint("https://es.corp.internal/", s).host == "es.corp.internal"

    # Proxy variables are ignored (trust_env=False) and every redirect hop is re-checked.
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.corp.internal:3128")
    monkeypatch.setenv("ALL_PROXY", "http://proxy.corp.internal:3128")
    seen = []

    def redirect(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        return httpx.Response(302, headers={"location": "https://unlisted.internal/x"})

    with egress_client(s, transport=httpx.MockTransport(redirect), follow_redirects=True) as client:
        assert client.trust_env is False
        with pytest.raises(EgressDenied):
            client.get("https://es.corp.internal/start")
    assert seen == ["es.corp.internal"]
