"""Outbound endpoint allowlist. Every adapter and model client must build its httpx client here.

    with egress_client(settings, timeout=30) as client: ...          # sync
    async with async_egress_client(settings) as client: ...           # async (e.g. pass as http_client)

Each request, including every redirect hop, is checked before it reaches the network.
"""

import ipaddress

import httpx

from argus.settings import Settings


class EgressDenied(ValueError):
    """Endpoint not permitted. Deliberately not an httpx error, so clients never retry it."""


def _host_matches(host: str, entries: frozenset[str]) -> bool:
    for entry in entries:
        entry = entry.lower().rstrip(".")
        if entry.startswith("."):
            if host.endswith(entry) and host != entry[1:]:
                return True
        elif host == entry:
            return True
    return False


def check_endpoint(url: str | httpx.URL, settings: Settings) -> httpx.URL:
    """Return the parsed URL if allowed, else raise EgressDenied. Messages name the rule, never the URL."""
    url = httpx.URL(url)
    if url.scheme not in {"https", "http"}:
        raise EgressDenied("scheme not allowed")
    if url.userinfo:
        raise EgressDenied("credentials in URL not allowed")
    host = url.raw_host.decode("ascii").lower().rstrip(".").strip("[]")
    if not host:
        raise EgressDenied("missing host")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        allowed = any(_same_ip(e, ip) for e in settings.egress_allowlist)
    else:
        allowed = _host_matches(host, settings.egress_allowlist)
    if not allowed:
        raise EgressDenied("host not in egress allowlist")
    if url.scheme == "http" and not _host_matches(host, settings.egress_http_allowlist):
        raise EgressDenied("plain http not allowed for host")
    return url


def _same_ip(entry: str, ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    try:
        return ipaddress.ip_address(entry.strip("[]")) == ip
    except ValueError:
        return False


class _Checked(httpx.BaseTransport):
    def __init__(self, inner: httpx.BaseTransport, settings: Settings):
        self.inner, self.settings = inner, settings

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        check_endpoint(request.url, self.settings)
        return self.inner.handle_request(request)

    def close(self) -> None:
        self.inner.close()


class _AsyncChecked(httpx.AsyncBaseTransport):
    def __init__(self, inner: httpx.AsyncBaseTransport, settings: Settings):
        self.inner, self.settings = inner, settings

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        check_endpoint(request.url, self.settings)
        return await self.inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self.inner.aclose()


def egress_client(settings: Settings, transport: httpx.BaseTransport | None = None, **kwargs) -> httpx.Client:
    """httpx.Client whose every request and redirect target is allowlist-checked. Ignores proxy/netrc env."""
    inner = transport or httpx.HTTPTransport(verify=kwargs.pop("verify", True))
    return httpx.Client(transport=_Checked(inner, settings), trust_env=False, **kwargs)


def async_egress_client(settings: Settings, transport: httpx.AsyncBaseTransport | None = None,
                        **kwargs) -> httpx.AsyncClient:
    inner = transport or httpx.AsyncHTTPTransport(verify=kwargs.pop("verify", True))
    return httpx.AsyncClient(transport=_AsyncChecked(inner, settings), trust_env=False, **kwargs)
