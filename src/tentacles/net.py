"""Outbound HTTP. Every request in the system goes through an HttpPool, whose
transport can be injected — the single network boundary tests replace."""

from __future__ import annotations

import ipaddress
import socket
import typing

import httpcore
import httpx

from tentacles.asyncutil import run_blocking

USER_AGENT = "tentacles/0.2 (+personal feed reader)"


class BlockedPrivateHostError(httpx.ConnectError):
    """Raised when an SSRF-guarded connection targets or resolves to a non-public IP address."""


class HostResolutionError(httpx.ConnectError):
    """Raised when DNS resolution fails before establishing an SSRF-guarded connection."""


def _is_public_ip(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    # Explicitly unwrap IPv4-mapped IPv6 addresses (`::ffff:0:0/96`) rather than relying
    # on Python patch-level semantics for `IPv6Address.is_global` (CVE-2024-4032).
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not (
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
        or ip.is_reserved or ip.is_unspecified
    )


def resolve_public_ips(host: str) -> list[str]:
    """Validate and resolve `host` to public IP addresses.

    Raises `BlockedPrivateHostError` for loopback/private/link-local/reserved hosts or IPs,
    and `HostResolutionError` when DNS resolution itself fails.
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
        raise HostResolutionError(f'host resolution failed: {type(exc).__name__}') from None
    if not infos:
        raise HostResolutionError(f'host resolution returned no addresses: {host}')
    ips: list[str] = []
    for info in infos:
        addr = str(info[4][0])
        if not _is_public_ip(addr):
            raise BlockedPrivateHostError(f'host resolved to non-public IP: {host}')
        if addr not in ips:
            ips.append(addr)
    return ips


class _PublicOnlyNetworkBackend(httpcore.AsyncNetworkBackend):
    """Connection-layer SSRF guard: resolves DNS once, validates every IP, and dials the pinned IP."""

    def __init__(self, inner: httpcore.AsyncNetworkBackend | None = None) -> None:
        self._inner: httpcore.AsyncNetworkBackend = inner or httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: typing.Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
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
        socket_options: typing.Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise BlockedPrivateHostError('unix sockets are blocked for public-only requests')

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _PublicPoolResponseStream(httpx.AsyncByteStream):
    def __init__(self, stream: typing.AsyncIterable[bytes]) -> None:
        self._stream = stream

    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        try:
            async for chunk in self._stream:
                yield chunk
        except httpcore.TimeoutException as exc:
            raise httpx.ReadTimeout(str(exc)) from exc
        except httpcore.NetworkError as exc:
            raise httpx.ReadError(str(exc)) from exc
        except httpcore.ProtocolError as exc:
            raise httpx.RemoteProtocolError(str(exc)) from exc

    async def aclose(self) -> None:
        close = getattr(self._stream, 'aclose', None)
        if close is not None:
            await close()


class _PublicOnlyTransport(httpx.AsyncBaseTransport):
    """Direct HTTP transport built solely on public httpcore APIs with IP-pinned SSRF enforcement."""

    def __init__(self) -> None:
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            max_connections=100,
            max_keepalive_connections=20,
            keepalive_expiry=5.0,
            http1=True,
            http2=False,
            network_backend=_PublicOnlyNetworkBackend(),
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        assert isinstance(request.stream, httpx.AsyncByteStream)
        core_req = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        try:
            resp = await self._pool.handle_async_request(core_req)
        except (BlockedPrivateHostError, HostResolutionError):
            raise
        except httpcore.ConnectTimeout as exc:
            raise httpx.ConnectTimeout(str(exc)) from exc
        except httpcore.ReadTimeout as exc:
            raise httpx.ReadTimeout(str(exc)) from exc
        except httpcore.WriteTimeout as exc:
            raise httpx.WriteTimeout(str(exc)) from exc
        except httpcore.PoolTimeout as exc:
            raise httpx.PoolTimeout(str(exc)) from exc
        except httpcore.TimeoutException as exc:
            raise httpx.TimeoutException(str(exc)) from exc
        except httpcore.ConnectError as exc:
            raise httpx.ConnectError(str(exc)) from exc
        except httpcore.ReadError as exc:
            raise httpx.ReadError(str(exc)) from exc
        except httpcore.WriteError as exc:
            raise httpx.WriteError(str(exc)) from exc
        except httpcore.NetworkError as exc:
            raise httpx.NetworkError(str(exc)) from exc
        except httpcore.ProtocolError as exc:
            raise httpx.ProtocolError(str(exc)) from exc
        except httpcore.UnsupportedProtocol as exc:
            raise httpx.UnsupportedProtocol(str(exc)) from exc

        assert isinstance(resp.stream, typing.AsyncIterable)
        return httpx.Response(
            status_code=resp.status,
            headers=resp.headers,
            stream=_PublicPoolResponseStream(resp.stream),
            extensions=resp.extensions,
        )

    async def aclose(self) -> None:
        await self._pool.aclose()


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
            if transport is None and public_only and effective_proxy is None:
                transport = _PublicOnlyTransport()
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
