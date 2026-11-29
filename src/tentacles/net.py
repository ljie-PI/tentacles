"""Outbound HTTP. Every request in the system goes through an HttpPool, whose
transport can be injected — the single network boundary tests replace."""

from __future__ import annotations

import ipaddress
import socket
import typing

import httpcore
import httpx
from httpcore._backends.auto import AutoBackend
from httpcore._backends.base import SOCKET_OPTION, AsyncNetworkBackend, AsyncNetworkStream

from tentacles.asyncutil import run_blocking

USER_AGENT = "tentacles/0.2 (+personal feed reader)"


class BlockedPrivateHostError(httpx.ConnectError):
    """Raised when an SSRF-guarded connection resolves to a non-public IP address."""


def _is_public_ip(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return ip.is_global and not (
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
        or ip.is_reserved or ip.is_unspecified
    )


def resolve_public_ips(host: str) -> list[str]:
    """Validate and resolve `host` to public IP addresses; raise BlockedPrivateHostError otherwise.

    Literal IPs are validated directly without DNS; hostnames are resolved via DNS and every
    returned address must be globally routable (rejecting loopback, private, link-local,
    multicast, reserved, and unspecified ranges).
    """
    cleaned = host.strip().casefold().rstrip('.')
    if not cleaned or cleaned in {'localhost', 'localhost.localdomain'} or cleaned.endswith('.local'):
        raise BlockedPrivateHostError(f'blocked non-public host: {host}')
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        ip = None
    if ip is not None:
        if not _is_public_ip(str(ip)):
            raise BlockedPrivateHostError(f'blocked non-public IP: {host}')
        return [str(ip)]
    try:
        infos = socket.getaddrinfo(cleaned, None, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise BlockedPrivateHostError(f'host resolution failed: {type(exc).__name__}') from None
    if not infos:
        raise BlockedPrivateHostError(f'host resolution returned no addresses: {host}')
    ips: list[str] = []
    for info in infos:
        addr = str(info[4][0])
        if not _is_public_ip(addr):
            raise BlockedPrivateHostError(f'host resolved to non-public IP: {host}')
        if addr not in ips:
            ips.append(addr)
    return ips


class _PublicOnlyNetworkBackend(AsyncNetworkBackend):
    """Connection-layer SSRF guard: resolves DNS once, validates every IP, and dials the pinned IP."""

    def __init__(self, inner: AsyncNetworkBackend | None = None) -> None:
        self._inner: AsyncNetworkBackend = inner or AutoBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: typing.Iterable[SOCKET_OPTION] | None = None,
    ) -> AsyncNetworkStream:
        ips = await run_blocking(resolve_public_ips, host)
        last_exc: Exception | None = None
        for ip in ips:
            try:
                return await self._inner.connect_tcp(
                    ip,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: typing.Iterable[SOCKET_OPTION] | None = None,
    ) -> AsyncNetworkStream:
        raise BlockedPrivateHostError('unix sockets are blocked for public-only requests')

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _PublicOnlyTransport(httpx.AsyncHTTPTransport):
    """HTTP transport that pins every direct TCP connection to a verified public IP."""

    def __init__(self, *, proxy: str | None = None) -> None:
        super().__init__(proxy=proxy)
        if proxy is None and isinstance(self._pool, httpcore.AsyncConnectionPool):
            self._pool._network_backend = _PublicOnlyNetworkBackend()


class HttpPool:
    """Hands out AsyncClients per proxy/scope, sharing one transport.

    Optional scopes isolate source sessions; existing unscoped callers retain
    their shared clients.

    With an injected transport, proxies are ignored so the transport sees
    every request.
    """

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None, *, timeout: float = 30):
        self._transport = transport
        self._timeout = timeout
        self._clients: dict[tuple[str | None, str | None, bool], httpx.AsyncClient] = {}

    @property
    def has_custom_transport(self) -> bool:
        return self._transport is not None

    def client(self, proxy: str | None = None, *, scope: str | None = None,
               public_only: bool = False) -> httpx.AsyncClient:
        effective_proxy = None if self._transport else proxy
        key = (effective_proxy, scope, public_only)
        if key not in self._clients:
            transport = self._transport
            client_proxy = effective_proxy
            if transport is None and public_only:
                transport = _PublicOnlyTransport(proxy=effective_proxy)
                client_proxy = None
            self._clients[key] = httpx.AsyncClient(
                transport=transport, proxy=client_proxy, timeout=self._timeout,
                follow_redirects=True, headers={"User-Agent": USER_AGENT},
            )
        return self._clients[key]

    async def aclose(self) -> None:
        for c in self._clients.values():
            await c.aclose()
        self._clients.clear()

    async def __aenter__(self) -> "HttpPool":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()
