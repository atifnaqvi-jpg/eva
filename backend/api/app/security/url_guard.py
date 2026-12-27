"""Shared SSRF guard for tenant-controlled outbound URLs (S5, I23/I24).

Two callers reach this module: tenant webhooks (``handover.webhooks``) and the
website crawler (``ingestion.crawler``, also run by the worker). Both fetch an
address the tenant chose from inside our network, so the same rules apply to
both:

* **http/https only, no embedded credentials, allowlisted ports.** A URL is an
  HTTP endpoint, not a port probe.
* **Every resolved address must be globally routable.** Not "no private flag":
  ``100.64.0.0/10`` (CGNAT/tailnet) is not ``is_private`` in Python and NAT64
  ``64:ff9b::/96`` wraps an arbitrary IPv4 while ``is_global`` stays true, so
  both are checked explicitly. One public and one private answer is a refusal.
* **Connect to an address that was validated, not to the name again.** DNS is
  mutable; a second resolution between check and connect is a rebinding hole.
  :func:`pinned_stream` resolves once, validates every answer and connects to a
  listed address, keeping the original name for the Host header and TLS SNI.
* **Redirects are never followed implicitly.** Callers either refuse 3xx or walk
  the hops themselves, re-validating each one.

The rules are deliberately shared by import (the worker image copies ``api/app``
to ``/srv/app``): a second copy of this logic is how the crawler ended up with
no guard at all.
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpcore
import httpx

# Ports allowed on tenant-supplied outbound URLs. A webhook/crawl endpoint is an
# HTTP endpoint; permitting arbitrary ports invites SMTP/Redis/Postgres probing.
ALLOWED_PORTS = frozenset({80, 443, 8080, 8443})

# CGNAT/tailnet range (RFC 6598). Python's ``is_private`` is False for it, so
# ``is_global`` is the only cover — checked explicitly so the reason is clear.
_CGNAT = ipaddress.ip_network("100.64.0.0/10")
# RFC 6052 well-known NAT64 prefix: the low 32 bits are an IPv4 address, and
# ``ip.is_global`` is True for the wrapped form. The embedded address must pass
# the same checks as a literal one.
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class URLRejected(ValueError):
    """The URL is not a permissible outbound target."""


@dataclass(frozen=True)
class ValidatedURL:
    """A URL that passed the guard, with the addresses it resolved to."""

    url: str
    host: str
    port: int
    addresses: tuple[str, ...]


def _embedded_ipv4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """The IPv4 address an IPv6 form actually routes to, if any."""
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip.sixtofour is not None:
        return ip.sixtofour
    if ip.teredo is not None:
        return ip.teredo[1]
    if ip in _NAT64:
        return ipaddress.IPv4Address(ip.packed[12:16])
    return None


def is_public_address(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True only when ``ip`` (and any IPv4 it embeds) is globally routable."""
    if not ip.is_global:
        return False
    if isinstance(ip, ipaddress.IPv4Address):
        if ip in _CGNAT:
            return False
    else:
        if ip in _NAT64:
            embedded = ipaddress.IPv4Address(ip.packed[12:16])
            if not is_public_address(embedded):
                return False
        elif (embedded := _embedded_ipv4(ip)) is not None:
            # ::ffff:127.0.0.1 and 2002:7f00:1:: route to the embedded v4.
            if not is_public_address(embedded):
                return False
    return True


def classify_address(address: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """Parse ``address`` and raise :class:`URLRejected` when it is not public."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        raise URLRejected(f"unparsable address: {address}") from None
    if not is_public_address(ip):
        # Blocks metadata, the compose network, localhost, CGNAT/tailnet and
        # NAT64-wrapped private targets. This is the guard that makes a
        # tenant-supplied URL safe to fetch.
        raise URLRejected(f"address {ip} is not a public address")
    return ip


def resolve_host(host: str, port: int) -> tuple[str, ...]:
    """All A/AAAA answers for ``host``. Raises :class:`URLRejected` on failure."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise URLRejected(f"could not resolve host: {exc}") from exc
    addresses = tuple(dict.fromkeys(info[4][0] for info in infos))
    if not addresses:
        raise URLRejected("could not resolve host: no addresses")
    return addresses


def validate_url(
    url: str,
    *,
    resolve: bool = True,
    allow_private: bool = False,
    allowed_ports: Iterable[int] | None = ALLOWED_PORTS,
) -> ValidatedURL:
    """Validate a tenant-controlled URL and return its validated addresses.

    ``resolve=False`` skips DNS (used at webhook creation time, where a transient
    resolver failure should not reject a legitimate endpoint), but an IP literal
    is still classified — ``http://169.254.169.254/`` needs no DNS to be known
    bad. Every *send/fetch* path must resolve.

    ``allow_private`` exists for tests and the explicit operator escape hatch
    (``config.WEBHOOK_ALLOW_PRIVATE_HOSTS``, default false). The crawler never
    honours it.
    """
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise URLRejected("url must be http or https")
    if not parts.hostname:
        raise URLRejected("url must include a host")
    if parts.username or parts.password:
        raise URLRejected("url must not embed credentials")

    port = parts.port or (443 if parts.scheme == "https" else 80)
    if allowed_ports is not None and port not in allowed_ports:
        raise URLRejected(f"port {port} is not allowed")

    host = parts.hostname
    if resolve:
        addresses = resolve_host(host, port)
    else:
        try:
            ipaddress.ip_address(host)
        except ValueError:
            addresses = ()
        else:
            addresses = (host,)

    if not allow_private:
        for address in addresses:
            classify_address(address)

    return ValidatedURL(url=url, host=host, port=port, addresses=addresses)


def pinned_stream(validated: ValidatedURL, *, timeout: float | None = None) -> socket.socket:
    """Connect a TCP socket to one of ``validated.addresses``, never re-resolving.

    The original hostname stays in ``validated.host`` for the Host header and TLS
    SNI: rewriting the URL to the IP would break virtual hosting and certificate
    verification. No ``getaddrinfo`` call happens here — every candidate came from
    the single ``validate_url`` call that produced ``validated``.
    """
    last_error: OSError | None = None
    for address in validated.addresses:
        ip = ipaddress.ip_address(address)
        sock = socket.socket(
            socket.AF_INET6 if ip.version == 6 else socket.AF_INET, socket.SOCK_STREAM
        )
        if timeout is not None:
            sock.settimeout(timeout)
        try:
            sock.connect((address, validated.port))
            return sock
        except OSError as exc:
            sock.close()
            last_error = exc
    if last_error is None:
        raise OSError("no validated address to connect to")
    raise last_error


# Ports allowed on a custom LLM base URL. Same shape as webhooks: an HTTPS
# endpoint on the usual ports, not an arbitrary-port prober.
LLM_ALLOWED_PORTS = ALLOWED_PORTS


def validate_llm_base_url(url: str) -> ValidatedURL:
    """Validate a tenant's custom LLM base URL for an outbound provider request.

    Required to be ``https`` unless the operator escape hatch
    (``config.WEBHOOK_ALLOW_PRIVATE_HOSTS``) is explicitly set. Every resolved
    address must be globally routable; the returned addresses are what the caller
    must pin the connection to.
    """
    from app import config

    allow_private = config.WEBHOOK_ALLOW_PRIVATE_HOSTS
    if not allow_private:
        try:
            scheme = urlsplit(url).scheme
        except ValueError:
            scheme = ""
        if scheme != "https":
            raise URLRejected("url must be https")
    return validate_url(
        url,
        resolve=True,
        allow_private=allow_private,
        allowed_ports=None if allow_private else LLM_ALLOWED_PORTS,
    )


PinKey = tuple[str, int]
Pins = dict[PinKey, tuple[str, ...]]


def pin_key(host: str, port: int) -> PinKey:
    return (host.strip("[]").lower(), port)


class PinnedAsyncBackend(httpcore.AsyncNetworkBackend):
    """A network backend that connects only to addresses placed in ``pins``.

    httpcore still sees the original hostname in the URL, so it emits the right
    Host header and TLS SNI, but this backend replaces the TCP connect target
    with a validated IP — there is no second DNS lookup between validation and
    connection.
    """

    def __init__(self, pins: Pins, inner: httpcore.AsyncNetworkBackend | None = None) -> None:
        self._pins = pins
        self._inner = inner or httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: object | None = None,
    ) -> httpcore.AsyncNetworkStream:
        addresses = self._pins.get(pin_key(host, port))
        if not addresses:
            raise httpcore.ConnectError(f"no validated address for {host}:{port}")
        last_error: Exception | None = None
        for address in addresses:
            try:
                return await self._inner.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,  # type: ignore[arg-type]
                )
            except Exception as exc:  # noqa: BLE001 - try the next validated IP
                last_error = exc
        raise httpcore.ConnectError(
            f"could not connect to a validated address for {host}:{port}"
        ) from last_error

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: object | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise httpcore.ConnectError("unix sockets are not a valid outbound target")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def pinned_async_transport(pins: Pins) -> httpx.AsyncHTTPTransport:
    """An ``httpx`` transport whose TCP connects come only from ``pins``.

    ``trust_env=False`` so proxy environment variables cannot route the request
    around the pinned backend. Redirects are left to the caller to seal
    (``follow_redirects=False``), because a jump to a new origin needs its own
    ``validate_url`` call and pin entry.
    """
    transport = httpx.AsyncHTTPTransport(verify=True, trust_env=False, retries=0)
    # httpcore's pool is constructed with an AutoBackend by httpx; replace it so
    # every connect goes through the pinned backend.
    transport._pool._network_backend = PinnedAsyncBackend(pins)  # type: ignore[attr-defined]
    return transport


class PinnedBackend(httpcore.SyncBackend):
    """Sync counterpart of :class:`PinnedAsyncBackend` (``complete()``/model list)."""

    def __init__(self, pins: Pins, inner: httpcore.SyncBackend | None = None) -> None:
        self._pins = pins
        self._inner = inner or httpcore.SyncBackend()

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: object | None = None,
    ) -> httpcore.NetworkStream:
        addresses = self._pins.get(pin_key(host, port))
        if not addresses:
            raise httpcore.ConnectError(f"no validated address for {host}:{port}")
        last_error: Exception | None = None
        for address in addresses:
            try:
                return self._inner.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,  # type: ignore[arg-type]
                )
            except Exception as exc:  # noqa: BLE001 - try the next validated IP
                last_error = exc
        raise httpcore.ConnectError(
            f"could not connect to a validated address for {host}:{port}"
        ) from last_error

    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: object | None = None,
    ) -> httpcore.NetworkStream:
        raise httpcore.ConnectError("unix sockets are not a valid outbound target")

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


def pinned_transport(pins: Pins) -> httpx.HTTPTransport:
    """Sync counterpart of :func:`pinned_async_transport`."""
    transport = httpx.HTTPTransport(verify=True, trust_env=False, retries=0)
    transport._pool._network_backend = PinnedBackend(pins)  # type: ignore[attr-defined]
    return transport


__all__ = [
    "ALLOWED_PORTS",
    "LLM_ALLOWED_PORTS",
    "PinnedAsyncBackend",
    "PinnedBackend",
    "Pins",
    "URLRejected",
    "ValidatedURL",
    "classify_address",
    "is_public_address",
    "pin_key",
    "pinned_async_transport",
    "pinned_stream",
    "pinned_transport",
    "resolve_host",
    "validate_llm_base_url",
    "validate_url",
]
