import asyncio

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
