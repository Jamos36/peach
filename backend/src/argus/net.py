"""Outbound endpoint allowlist. Every adapter and model client must build its httpx client here.

    with egress_client(settings, timeout=30) as client: ...          # sync
    async with async_egress_client(settings) as client: ...           # async (e.g. pass as http_client)

Each request, including every redirect hop, is checked before it reaches the network. TLS trusts
`settings.ca_bundle` when set (else the bundled public roots); an explicit `verify=` (a per-source CA file)
overrides it.

Allowlist entries: a host, a leading-dot suffix (".corp.internal") or an IP literal, each optionally with a port
("es.internal:9200", "[2001:db8::1]:8443"). An entry without a port allows any port on that host. Hosts must be
letters, digits, dots and dashes after IDNA normalization (or an IP literal).
"""

import ipaddress
import re
import ssl

import httpx

from argus.settings import Settings


class EgressDenied(ValueError):
    """Endpoint not permitted. Deliberately not an httpx error, so clients never retry it."""


_HOST = re.compile(r"^[a-z0-9.-]+$")
_DEFAULT_PORT = {"https": 443, "http": 80}


def _entry(entry: str) -> tuple[str, int | None]:
    """(host, port or None) of an allowlist entry."""
    entry = entry.strip().lower()
    if entry.startswith("["):  # [v6] or [v6]:port
        host, _, rest = entry[1:].partition("]")
        return host, int(rest[1:]) if rest.startswith(":") else None
    host, sep, port = entry.rpartition(":")
    if sep and ":" not in host and port.isdigit():
        return host, int(port)
    return entry, None  # bare host or bare IPv6 literal


def _allowed(host: str, ip, port: int, entries: frozenset[str]) -> bool:
    for raw in entries:
        name, entry_port = _entry(raw)
        if entry_port is not None and entry_port != port:
            continue
        if ip is not None:
            try:
                if ipaddress.ip_address(name) == ip:
                    return True
            except ValueError:
                pass
            continue
        name = name.rstrip(".")
        if name.startswith("."):
            if host.endswith(name) and host != name[1:]:
                return True
        elif host == name:
            return True
    return False


def check_endpoint(url: str | httpx.URL, settings: Settings) -> httpx.URL:
    """Return the parsed URL if allowed, else raise EgressDenied. Messages name the rule, never the URL."""
    url = httpx.URL(url)
    if url.scheme not in {"https", "http"}:
        raise EgressDenied("scheme not allowed")
    if url.userinfo:
        raise EgressDenied("credentials in URL not allowed")
    host = url.raw_host.decode("ascii").lower().rstrip(".").strip("[]")  # raw_host is IDNA-encoded
    if not host:
        raise EgressDenied("missing host")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
        if not _HOST.match(host):
            raise EgressDenied("invalid host") from None
    port = url.port or _DEFAULT_PORT[url.scheme]
    if not _allowed(host, ip, port, settings.egress_allowlist):
        raise EgressDenied("host not in egress allowlist")
    if url.scheme == "http" and not _allowed(host, ip, port, settings.egress_http_allowlist):
        raise EgressDenied("plain http not allowed for host")
    return url


def _verify(settings: Settings, kwargs: dict) -> ssl.SSLContext | bool:
    if "verify" in kwargs:
        return kwargs.pop("verify")
    return ssl.create_default_context(cafile=str(settings.ca_bundle)) if settings.ca_bundle else True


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
    inner = transport or httpx.HTTPTransport(verify=_verify(settings, kwargs))
    return httpx.Client(transport=_Checked(inner, settings), trust_env=False, **kwargs)


def async_egress_client(settings: Settings, transport: httpx.AsyncBaseTransport | None = None,
                        **kwargs) -> httpx.AsyncClient:
    inner = transport or httpx.AsyncHTTPTransport(verify=_verify(settings, kwargs))
    return httpx.AsyncClient(transport=_AsyncChecked(inner, settings), trust_env=False, **kwargs)
