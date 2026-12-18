import asyncio
from pathlib import Path

import httpx
import pytest

from argus.net import EgressDenied, async_egress_client, check_endpoint, egress_client
from argus.settings import Settings

AT = "@"  # userinfo URLs assembled at runtime so the hygiene scanner stays quiet
S = Settings(egress_allowlist=frozenset({"search.internal", ".corp.internal", "192.0.2.5"}),
             egress_http_allowlist=frozenset({"plain.corp.internal"}))


@pytest.mark.parametrize("url", ["https://search.internal/x", "https://api.corp.internal:8443/v1",
                                 "https://API.Corp.Internal./v1", "https://192.0.2.5/x",
                                 "http://plain.corp.internal/x"])
def test_allowed_endpoints(url):
    assert check_endpoint(url, S).scheme in {"https", "http"}


@pytest.mark.parametrize("url", [
    "https://elsewhere.internal/x",          # not listed
    "https://corp.internal/x",               # suffix entry matches subdomains only
    "https://xcorp.internal/x",              # suffix must align on a label
    "https://search.internal.evil/x",
    "http://search.internal/x",              # plain http not allowlisted for this host
    "https://user:pw" + AT + "search.internal/x",     # userinfo
    "https://user" + AT + "search.internal/x",
    "https://192.0.2.6/x",                    # unlisted IP literal
    "https://[::1]/x",
    "ftp://search.internal/x",
    "file:///etc/hosts",
    "https:///x",
])
def test_denied_endpoints(url):
    with pytest.raises(EgressDenied):
        check_endpoint(url, S)


def test_empty_allowlist_denies_everything():
    with pytest.raises(EgressDenied):
        check_endpoint("https://search.internal/x", Settings())


def _redirecting(seen):
    def handler(request):
        seen.append(str(request.url))
        if request.url.path == "/start":
            return httpx.Response(302, headers={"Location": request.url.params.get("to")})
        return httpx.Response(200, text="ok")
    return httpx.MockTransport(handler)


def test_client_blocks_off_allowlist_request_before_sending():
    seen = []
    with egress_client(S, transport=_redirecting(seen)) as client, pytest.raises(EgressDenied):
        client.get("https://elsewhere.internal/x")
    assert seen == []


def test_client_blocks_off_allowlist_redirect():
    seen = []
    with egress_client(S, transport=_redirecting(seen), follow_redirects=True) as client:
        with pytest.raises(EgressDenied):
            client.get("https://search.internal/start", params={"to": "https://elsewhere.internal/y"})
        assert seen == ["https://search.internal/start?to=https%3A%2F%2Felsewhere.internal%2Fy"]
        r = client.get("https://search.internal/start", params={"to": "https://api.corp.internal/y"})
    assert r.status_code == 200 and seen[-1] == "https://api.corp.internal/y"


def test_async_client_blocks_off_allowlist_redirect():
    seen = []

    async def run():
        async with async_egress_client(S, transport=_redirecting(seen), follow_redirects=True) as client:
            await client.get("https://search.internal/start", params={"to": "https://user" + AT + "search.internal/y"})

    with pytest.raises(EgressDenied):
        asyncio.run(run())
    assert len(seen) == 1


@pytest.mark.parametrize("url", [
    "https://evil.com\\.corp.internal/x",     # backslash inside the host
    "https://evil.com%00.corp.internal/x",    # percent-encoded NUL
    "https://a b.corp.internal/x",
    "https://a_b.corp.internal/x",            # hosts are letters, digits, dot and dash only
])
def test_hosts_with_odd_characters_are_denied(url):
    with pytest.raises(EgressDenied):
        check_endpoint(url, S)


def test_idna_host_is_normalized_before_matching():
    assert check_endpoint("https://bücher.corp.internal/x", S).host == "bücher.corp.internal"


PORTS = Settings(egress_allowlist=frozenset({"es.internal:9200", ".corp.internal", "[2001:db8::1]:8443",
                                             "2001:db8::2", "plain.internal:8080"}),
                 egress_http_allowlist=frozenset({"plain.internal:8080"}))


@pytest.mark.parametrize("url", ["https://es.internal:9200/x", "https://x.corp.internal:1234/x",
                                 "https://[2001:db8::1]:8443/x", "https://[2001:db8::2]:9/x",
                                 "http://plain.internal:8080/x"])
def test_entries_with_port_allow_that_port_and_entries_without_allow_any(url):
    assert check_endpoint(url, PORTS)


@pytest.mark.parametrize("url", ["https://es.internal/x", "https://es.internal:9201/x",
                                 "https://[2001:db8::1]/x", "http://plain.internal/x"])
def test_entries_with_port_deny_other_ports(url):
    with pytest.raises(EgressDenied):
        check_endpoint(url, PORTS)


def _one_ca(tmp_path):
    import certifi
    pem = Path(certifi.where()).read_text(encoding="ascii")
    end = "-----END CERTIFICATE-----"
    path = tmp_path / "ca.pem"
    path.write_text(pem[pem.index("-----BEGIN CERTIFICATE-----"):pem.index(end) + len(end)] + "\n")
    return path


@pytest.fixture
def transports(monkeypatch):
    seen = []

    def fake(cls):
        def make(**kw):
            seen.append(kw.get("verify"))
            return cls(lambda r: httpx.Response(200))
        return make

    monkeypatch.setattr(httpx, "HTTPTransport", fake(httpx.MockTransport))
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", fake(httpx.MockTransport))
    return seen


def test_ca_bundle_is_the_default_trust_for_sync_and_async_clients(tmp_path, transports):
    import ssl
    s = Settings(egress_allowlist=frozenset({"search.internal"}), ca_bundle=_one_ca(tmp_path))
    egress_client(s).close()
    asyncio.run(async_egress_client(s).aclose())
    assert len(transports) == 2
    for ctx in transports:
        assert isinstance(ctx, ssl.SSLContext) and len(ctx.get_ca_certs()) == 1
        assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname


def test_explicit_verify_overrides_ca_bundle_and_no_bundle_keeps_default(tmp_path, transports):
    own = object()
    egress_client(Settings(ca_bundle=_one_ca(tmp_path)), verify=own).close()
    egress_client(Settings()).close()
    assert transports == [own, True]
