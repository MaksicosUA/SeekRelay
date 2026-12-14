"""Abstract provider and the shared HTTP / error-mapping plumbing."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import math
import time
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from types import TracebackType
from typing import Any, ClassVar, NoReturn
from urllib.parse import urlsplit

import httpx

from .._version import __version__
from ..errors import (
    AuthenticationError,
    ConfigurationError,
    InvalidRequestError,
    ProviderError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    QuotaExceededError,
    RateLimitError,
    ResponseFormatError,
    UnsupportedOperationError,
)
from ..models import (
    ExtractResponse,
    FailedExtraction,
    SearchQuery,
    SearchResponse,
    is_http_url,
)

__all__ = [
    "DEFAULT_MAX_CONCURRENCY",
    "DEFAULT_TIMEOUT",
    "DEFAULT_USER_AGENT",
    "EXTRACT_FORMATS",
    "MAX_RESPONSE_BYTES",
    "ProviderUsage",
    "SearchProvider",
    "is_loopback_url",
    "parse_retry_after",
    "require_https",
]

logger = logging.getLogger("seekrelay")

DEFAULT_TIMEOUT = 20.0
DEFAULT_MAX_CONCURRENCY = 8
DEFAULT_USER_AGENT = f"seekrelay/{__version__}"
EXTRACT_FORMATS: tuple[str, ...] = ("markdown", "text")
MAX_RESPONSE_BYTES = 32 * 1024 * 1024  # after decompression: 145 KB of gzip can unpack to 481 MB

_ERROR_KEYS = ("error", "detail", "message", "msg", "description")

# Event-loop time by which the relay call running in this context must end (None: no budget).
CALL_DEADLINE: ContextVar[float | None] = ContextVar("seekrelay_call_deadline", default=None)


def parse_retry_after(value: str | None) -> float | None:
    """Parse a ``Retry-After`` header (seconds or HTTP-date) into seconds."""
    if not value:
        return None
    value = value.strip()
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = parsedate_to_datetime(value).timestamp() - time.time()
        except (TypeError, ValueError, IndexError, OverflowError, OSError):
            return None
    if not math.isfinite(seconds):
        return None
    return max(seconds, 0.0)


def is_loopback_url(url: str) -> bool:
    """True when ``url`` points at this machine (``localhost``, ``127.x.x.x``, ``::1``).

    Addresses are parsed, not matched as text: ``127.evil.example`` is a remote name.
    """
    try:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def require_https(base_url: str, provider: str) -> str:
    """Check a base URL that an API key is sent to and return it without a trailing slash.

    Plain ``http`` would send the key unencrypted, so it is only accepted for this machine
    (a local proxy or a test server).

    Raises:
        ConfigurationError: not an absolute http(s) URL, or ``http`` to another host.
    """
    if not isinstance(base_url, str) or not is_http_url(base_url):
        # Without the value: a base URL can hold a password.
        raise ConfigurationError(f"{provider} base URL is not an absolute http(s) URL")
    url = base_url.strip().rstrip("/")
    if urlsplit(url).scheme.lower() != "https" and not is_loopback_url(url):
        raise ConfigurationError(
            f"{provider} base URL must use https: the API key would travel unencrypted "
            "(plain http is accepted only for localhost)"
        )
    return url


@dataclass(frozen=True, slots=True)
class ProviderUsage:
    """What a provider reports about the current billing period of its key.

    ``used`` and ``limit`` are in the provider's own units; ``limit`` is ``None`` when the
    provider reports no limit.
    """

    used: float
    limit: float | None = None


def _find_message(data: Any, depth: int = 0) -> str | None:
    """Dig a human-readable message out of the many error shapes APIs use."""
    if depth > 3:
        return None
    if isinstance(data, str):
        return data
    if isinstance(data, dict):
        for key in _ERROR_KEYS:
            if key in data:
                found = _find_message(data[key], depth + 1)
                if found:
                    return found
    if isinstance(data, list) and data:
        return _find_message(data[0], depth + 1)
    return None


class _ProxyConfigurationError(ConfigurationError, ValueError):
    """A proxy variable httpx cannot use. Also a ValueError, which httpx raised for some."""


def _new_client(timeout: float, user_agent: str) -> httpx.AsyncClient:
    try:
        return httpx.AsyncClient(
            timeout=timeout,
            headers={"User-Agent": user_agent},
            follow_redirects=False,
        )
    except (httpx.InvalidURL, ValueError) as exc:
        error = type(exc).__name__
    # httpx reads HTTP_PROXY, HTTPS_PROXY and ALL_PROXY (in either case) above. Its message is
    # left out on purpose: it quotes the proxy URL with the user name and the host. Raised
    # here and not in the except block, so that httpx's error is not kept as __context__.
    raise _ProxyConfigurationError(
        f"cannot create the HTTP client ({error}): check the proxy "
        "variables HTTP_PROXY, HTTPS_PROXY and ALL_PROXY"
    )


class SearchProvider(ABC):
    """Base class for all providers.

    Subclasses implement :meth:`search` (and optionally :meth:`extract`) and may refine
    :meth:`_raise_for_status` for provider-specific status codes.

    A provider owns its ``httpx.AsyncClient`` unless one is injected (handy for tests,
    proxies or connection sharing); an injected client is never closed by the provider.

    ``max_concurrency`` caps the requests in flight to this provider (``None``: no cap).
    Requests over the cap wait for a free slot; ``timeout`` starts once a request is sent.
    """

    name: ClassVar[str] = "base"
    supports_search: ClassVar[bool] = True
    supports_extract: ClassVar[bool] = False

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        client: httpx.AsyncClient | None = None,
        user_agent: str = DEFAULT_USER_AGENT,
        max_concurrency: int | None = DEFAULT_MAX_CONCURRENCY,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        if max_concurrency is not None and max_concurrency < 1:
            raise ValueError("max_concurrency must be at least 1 (or None for no cap)")
        self._timeout = timeout
        self._slots = asyncio.Semaphore(max_concurrency) if max_concurrency else None
        self._owns_client = client is None
        self._client = client or _new_client(timeout, user_agent)

    # ------------------------------------------------------------------ public API

    @abstractmethod
    async def search(self, query: SearchQuery) -> SearchResponse:
        """Run a search and return normalised results."""

    async def extract(
        self, urls: Sequence[str], *, advanced: bool = False, format: str = "markdown"
    ) -> ExtractResponse:
        """Fetch clean page content. Not every provider supports it.

        ``format`` is one of :data:`EXTRACT_FORMATS`.
        """
        raise UnsupportedOperationError(self.name, "extract is not supported by this provider")

    def search_credits(self, query: SearchQuery) -> float:
        """What one successful search costs, in the provider's own units (an estimate).

        The relay adds it up for ``stats()`` and for a monthly quota. The default is one
        unit per request; a provider with another price list overrides it.
        """
        return 1.0

    def extract_credits(self, response: ExtractResponse, *, advanced: bool = False) -> float:
        """What one successful ``extract`` call cost, in the provider's own units."""
        return 1.0

    def forwards(self, failure: FailedExtraction) -> bool:
        """True when the next provider that can extract may try a URL this one failed on.

        ``False`` by default: a URL another provider refused stays where it is.
        """
        return False

    async def fetch_usage(self) -> ProviderUsage | None:
        """Ask the provider how much of its key's period is used. ``None``: it cannot say."""
        return None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> SearchProvider:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    def __repr__(self) -> str:  # never include secrets
        return f"{type(self).__name__}(name={self.name!r})"

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _time_left() -> float | None:
        """Seconds left in the relay call's time budget, ``None`` without a budget."""
        deadline = CALL_DEADLINE.get()
        if deadline is None:
            return None
        return deadline - asyncio.get_running_loop().time()

    async def _send(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
        json: Any = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        """Send a request and translate transport errors and HTTP errors into our hierarchy."""
        try:
            request = self._client.build_request(
                method, url, params=params, json=json, headers=headers, timeout=self._timeout
            )
            if self._slots is None:
                response = await self._fetch_within_timeout(request)
            else:
                async with self._slots:
                    response = await self._fetch_within_timeout(request)
        except (asyncio.TimeoutError, httpx.TimeoutException) as exc:
            raise ProviderTimeoutError(
                self.name, f"request timed out after {self._timeout:g}s"
            ) from exc
        except httpx.TransportError as exc:
            raise ProviderUnavailableError(
                self.name, f"network error ({type(exc).__name__})"
            ) from exc
        except httpx.DecodingError as exc:
            raise ResponseFormatError(self.name, "response body could not be decoded") from exc
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError(
                self.name, f"HTTP client error ({type(exc).__name__})"
            ) from exc

        if response.status_code >= 400:
            self._raise_for_status(response)
        if response.is_redirect:
            raise ProviderError(
                self.name,
                f"unexpected redirect ({response.status_code}) to "
                f"{response.headers.get('Location', '?')}; check the base URL",
                status_code=response.status_code,
            )
        return response

    async def _fetch_within_timeout(self, request: httpx.Request) -> httpx.Response:
        # httpx applies its timeouts to each read, so a body sent a byte at a time would never
        # trip them: this limit covers the whole exchange.
        return await asyncio.wait_for(self._fetch(request), self._timeout)

    async def _fetch(self, request: httpx.Request) -> httpx.Response:
        """Read a response into memory, up to :data:`MAX_RESPONSE_BYTES` of unpacked data."""
        # Also for injected clients: a redirect could carry the API key header
        # (e.g. X-Subscription-Token) to another host.
        response = await self._client.send(request, stream=True, follow_redirects=False)
        body = bytearray()
        try:
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > MAX_RESPONSE_BYTES:
                    raise ResponseFormatError(
                        self.name,
                        f"response is larger than {MAX_RESPONSE_BYTES} bytes",
                        status_code=response.status_code,
                    )
        finally:
            await response.aclose()
        # The body is unpacked already: the header would make httpx unpack it again.
        headers = [
            (name, value)
            for name, value in response.headers.multi_items()
            if name.lower() != "content-encoding"
        ]
        return httpx.Response(
            response.status_code,
            headers=headers,
            content=bytes(body),
            request=request,
            extensions=response.extensions,
        )

    def _error_message(self, response: httpx.Response) -> str:
        try:
            message = _find_message(response.json())
        except ValueError:
            message = response.text.strip() or None
        message = message or response.reason_phrase or "error"
        return " ".join(message.split())[:300]

    def _raise_for_status(self, response: httpx.Response) -> NoReturn:
        """Map an HTTP error onto the exception hierarchy. Subclasses extend this."""
        status = response.status_code
        message = f"HTTP {status}: {self._error_message(response)}"
        request_id = response.headers.get("x-request-id")
        kwargs: dict[str, Any] = {"status_code": status, "request_id": request_id}
        if status in (401, 403):
            raise AuthenticationError(self.name, message, **kwargs)
        if status == 402:
            raise QuotaExceededError(self.name, message, **kwargs)
        if status == 429:
            raise RateLimitError(
                self.name,
                message,
                retry_after=parse_retry_after(response.headers.get("Retry-After")),
                **kwargs,
            )
        if status in (400, 413, 414, 422):
            raise InvalidRequestError(self.name, message, **kwargs)
        if status == 408 or status >= 500:
            raise ProviderUnavailableError(self.name, message, **kwargs)
        raise ProviderError(self.name, message, **kwargs)

    def _json(self, response: httpx.Response) -> Any:
        try:
            return response.json()
        except ValueError as exc:
            raise ResponseFormatError(
                self.name, "response is not valid JSON", status_code=response.status_code
            ) from exc

    @staticmethod
    def _elapsed_ms(started: float) -> float:
        return (time.perf_counter() - started) * 1000.0
