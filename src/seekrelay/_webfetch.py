"""Download one web page without trusting the URL, the DNS or the server.

- Every connection goes through :class:`~seekrelay._netguard.GuardedBackend`: public addresses
  and allowed ports only, checked on the address actually connected to.
- Redirects are followed here, at most :data:`MAX_REDIRECTS`, and every hop passes the same
  checks as the first URL. ``Location`` is joined by the same URL parser that sends the request.
- No proxies from the environment, no cookies, no credentials: a plain connection pool of
  httpcore, not an ``httpx.AsyncClient``.
- Only gzip and deflate are accepted, and they are unpacked here with a hard output limit,
  so a small compressed body cannot grow into gigabytes in memory.
- One time limit covers the whole download, redirects included.

Failures raise :class:`FetchError` whose ``reason`` is a short code. Messages never contain the
URL, the host or an address: a URL handed to an agent may carry a token.
"""

from __future__ import annotations

import asyncio
import ssl
import zlib
from collections.abc import Collection
from dataclasses import dataclass

import httpcore
import httpx

from ._netguard import DEFAULT_PORTS, BlockedAddressError, GuardedBackend, Resolver, resolve
from ._version import __version__
from .models import validate_public_url
from .providers.base import parse_retry_after

__all__ = [
    "DEFAULT_MAX_BYTES",
    "HTML_TYPES",
    "MAX_REDIRECTS",
    "FetchError",
    "FetchedPage",
    "PageFetcher",
]

DEFAULT_MAX_BYTES = 4 * 1024 * 1024  # after unpacking
DEFAULT_FETCH_TIMEOUT = 20.0  # seconds, for the whole download with its redirects
MAX_REDIRECTS = 5
HTML_TYPES: frozenset[str] = frozenset({"text/html", "application/xhtml+xml", "text/plain"})
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_ACCEPT = b"text/html,application/xhtml+xml;q=0.9,text/plain;q=0.8"
_CHUNK = 64 * 1024


class FetchError(Exception):
    """A page was not fetched. ``reason`` is a short code, the message is the same code.

    Codes: ``blocked_url``, ``blocked_address``, ``blocked_port``, ``bad_redirect``,
    ``too_many_redirects``, ``http_<status>``, ``not_html``, ``too_large``, ``bad_encoding``,
    ``timeout``, ``tls_error``, ``network_error``.

    ``retry_after`` is the server's ``Retry-After`` in seconds on a 429 answer, else ``None``.
    """

    def __init__(
        self, reason: str, status_code: int | None = None, *, retry_after: float | None = None
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status_code = status_code
        self.retry_after = retry_after


@dataclass(frozen=True, slots=True)
class FetchedPage:
    """The body of a page as the server sent it, unpacked, with what is known about it."""

    url: str
    final_url: str
    status_code: int
    media_type: str
    charset: str | None
    headers: tuple[tuple[str, str], ...]
    body: bytes

    def header(self, name: str) -> str | None:
        """The first value of a response header (case-insensitive), or ``None``."""
        name = name.lower()
        return next((value for key, value in self.headers if key == name), None)


class PageFetcher:
    """Fetches pages over one guarded connection pool; close it with :meth:`aclose`."""

    def __init__(
        self,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        timeout: float = DEFAULT_FETCH_TIMEOUT,
        ports: Collection[int] = DEFAULT_PORTS,
        max_connections: int = 8,
        user_agent: str = f"seekrelay/{__version__}",
        resolver: Resolver = resolve,
        network_backend: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        if not timeout > 0:
            raise ValueError("timeout must be positive")
        self._max_bytes = max_bytes
        self._timeout = timeout
        self._ports = frozenset(ports)
        self._user_agent = user_agent.encode("ascii")
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            max_connections=max_connections,
            http1=True,
            http2=False,
            retries=0,
            network_backend=GuardedBackend(
                ports=self._ports, resolver=resolver, inner=network_backend
            ),
        )

    async def aclose(self) -> None:
        await self._pool.aclose()

    async def fetch(
        self,
        url: str,
        *,
        max_bytes: int | None = None,
        accept: Collection[str] = HTML_TYPES,
    ) -> FetchedPage:
        """Download ``url``, following redirects; raise :class:`FetchError` on any failure."""
        limit = self._max_bytes if max_bytes is None else max_bytes
        try:
            return await asyncio.wait_for(self._follow(url, limit, accept), self._timeout)
        except asyncio.TimeoutError:
            raise FetchError("timeout") from None

    async def _follow(self, url: str, limit: int, accept: Collection[str]) -> FetchedPage:
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            target = self._checked(current)
            status, headers, body = await self._get(target, limit, accept)
            if status not in _REDIRECTS:
                media_type, charset = _content_type(headers)
                return FetchedPage(
                    url=url,
                    final_url=str(target),
                    status_code=status,
                    media_type=media_type,
                    charset=charset,
                    headers=headers,
                    body=body,
                )
            location = _first(headers, "location")
            if not location:
                raise FetchError("bad_redirect", status)
            try:
                current = str(target.join(location).copy_with(fragment=None))
            except (httpx.InvalidURL, ValueError):
                raise FetchError("bad_redirect", status) from None
        raise FetchError("too_many_redirects")

    def _checked(self, url: str) -> httpx.URL:
        """The URL as the request will use it, after the checks that need no network."""
        try:
            target = httpx.URL(validate_public_url(url))
        except (httpx.InvalidURL, ValueError, TypeError):
            raise FetchError("blocked_url") from None
        if target.scheme not in ("http", "https") or not target.host:
            raise FetchError("blocked_url")
        port = target.port or (443 if target.scheme == "https" else 80)
        if port not in self._ports:
            raise FetchError("blocked_port")
        return target

    async def _get(
        self, target: httpx.URL, limit: int, accept: Collection[str]
    ) -> tuple[int, tuple[tuple[str, str], ...], bytes]:
        request_url = httpcore.URL(
            scheme=target.raw_scheme,
            host=target.raw_host,
            port=target.port,
            target=target.raw_path,
        )
        headers = [
            (b"User-Agent", self._user_agent),
            (b"Accept", _ACCEPT),
            (b"Accept-Encoding", b"gzip, deflate"),
        ]
        try:
            async with self._pool.stream("GET", request_url, headers=headers) as response:
                status = response.status
                received = tuple(
                    (k.decode("latin-1").lower(), v.decode("latin-1")) for k, v in response.headers
                )
                if status in _REDIRECTS:
                    return status, received, b""
                if not 200 <= status < 300:
                    wait = None
                    if status == 429:
                        wait = parse_retry_after(_first(received, "retry-after"))
                    raise FetchError(f"http_{status}", status, retry_after=wait)
                if _content_type(received)[0] not in accept:
                    raise FetchError("not_html", status)
                declared = _first(received, "content-length")
                if declared is not None and declared.strip().isdigit() and int(declared) > limit:
                    raise FetchError("too_large", status)
                body = await _read(response, _first(received, "content-encoding"), limit, status)
                return status, received, body
        except (FetchError, asyncio.CancelledError):
            raise
        except BlockedAddressError as exc:
            raise FetchError(exc.reason) from None
        except httpcore.TimeoutException:
            raise FetchError("timeout") from None
        except httpcore.UnsupportedProtocol:
            raise FetchError("blocked_url") from None
        except httpcore.ConnectError as exc:
            raise FetchError("tls_error" if _from_tls(exc) else "network_error") from None
        except (httpcore.NetworkError, httpcore.ProtocolError, ssl.SSLError, OSError):
            raise FetchError("network_error") from None


async def _read(
    response: httpcore.Response, encoding: str | None, limit: int, status: int
) -> bytes:
    """Read and unpack the body; never hold more than ``limit`` unpacked bytes."""
    coding = (encoding or "identity").strip().lower()
    decoder: zlib._Decompress | _Deflate | None
    if coding in ("identity", ""):
        decoder = None
    elif coding in ("gzip", "x-gzip"):
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    elif coding == "deflate":
        decoder = _Deflate()
    else:  # br, zstd, compress, or a list of codings: none of them was asked for
        raise FetchError("bad_encoding", status)
    body = bytearray()
    received = 0
    async for chunk in response.aiter_stream():
        received += len(chunk)
        if received > limit:  # packed data larger than the limit cannot unpack to less
            raise FetchError("too_large", status)
        if decoder is None:
            body += chunk
        else:
            try:
                body += decoder.decompress(chunk, limit + 1 - len(body))
            except zlib.error:
                raise FetchError("bad_encoding", status) from None
            if decoder.unconsumed_tail:
                raise FetchError("too_large", status)
        if len(body) > limit:
            raise FetchError("too_large", status)
    if decoder is not None and not decoder.eof:
        raise FetchError("bad_encoding", status)  # cut off in the middle
    return bytes(body)


class _Deflate:
    """``Content-Encoding: deflate`` is zlib data by the standard and raw deflate in practice."""

    def __init__(self) -> None:
        self._inner: zlib._Decompress | None = None
        self._head = b""

    @property
    def unconsumed_tail(self) -> bytes:
        return self._inner.unconsumed_tail if self._inner is not None else b""

    @property
    def eof(self) -> bool:
        return self._inner is not None and self._inner.eof

    def decompress(self, data: bytes, max_length: int) -> bytes:
        if self._inner is None:
            self._head += data
            if len(self._head) < 2:
                return b""
            data, self._head = self._head, b""
            zlib_header = data[0] & 0x0F == 8 and (data[0] << 8 | data[1]) % 31 == 0
            self._inner = zlib.decompressobj(zlib.MAX_WBITS if zlib_header else -zlib.MAX_WBITS)
        return self._inner.decompress(data, max_length)


def _from_tls(exc: BaseException) -> bool:
    """True when an ``ssl.SSLError`` is behind ``exc``.

    httpcore's pool re-raises with ``from None``, so the TLS error is in ``__context__``.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, ssl.SSLError):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def _first(headers: tuple[tuple[str, str], ...], name: str) -> str | None:
    return next((value for key, value in headers if key == name), None)


def _content_type(headers: tuple[tuple[str, str], ...]) -> tuple[str, str | None]:
    """Media type (lower case, ``""`` when missing) and the ``charset`` parameter."""
    value = _first(headers, "content-type") or ""
    media_type, _, params = value.partition(";")
    charset = None
    for param in params.split(";"):
        key, _, val = param.partition("=")
        if key.strip().lower() == "charset" and val.strip():
            charset = val.strip().strip("\"'")
    return media_type.strip().lower(), charset
