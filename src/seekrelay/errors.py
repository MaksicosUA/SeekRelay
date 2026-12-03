"""Exception hierarchy.

Errors of searches, extraction and configuration derive from :class:`SeekRelayError`, so
callers can catch a single base class. A query that :class:`~seekrelay.models.SearchQuery`
refuses raises :class:`InvalidQueryError` (also a ``ValueError``) or :class:`QueryTypeError`
(also a ``TypeError``), so older ``except ValueError`` and ``except TypeError`` still work.
Reading an ``env_file`` is the exception: a file that is missing, unreadable, a directory or
not UTF-8 raises Python's own ``FileNotFoundError``, ``PermissionError``,
``IsADirectoryError`` or ``UnicodeDecodeError``; a file that parses badly raises
:class:`ConfigurationError`.

Provider errors carry two class-level flags that drive the relay's behaviour:

* ``retryable`` - the *same* provider may succeed if we try again shortly
  (timeouts, 5xx, rate limits).
* ``fallback``  - *another* provider may succeed with the same request
  (quota exhausted, bad key, provider down). Request-level problems such as
  HTTP 400/422 do not fall back by default: the same query would usually fail
  everywhere, and it could be a query that one provider refused on purpose
  (for example because it contained personal data).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import ProviderAttempt

__all__ = [
    "AllProvidersFailedError",
    "AuthenticationError",
    "ConfigurationError",
    "InvalidQueryError",
    "InvalidRequestError",
    "LimitExceededError",
    "NoProviderConfiguredError",
    "ProviderError",
    "ProviderTimeoutError",
    "ProviderUnavailableError",
    "QueryRejectedError",
    "QueryTypeError",
    "QuotaExceededError",
    "RateLimitError",
    "ResponseFormatError",
    "SeekRelayError",
    "TimeBudgetExceededError",
    "UnsupportedOperationError",
]


class SeekRelayError(Exception):
    """Base class for every error raised by SeekRelay."""


class ConfigurationError(SeekRelayError):
    """Missing or invalid configuration (no providers, empty API key, bad URL, ...)."""


class NoProviderConfiguredError(ConfigurationError):
    """No provider has credentials: the configuration is missing, not wrong."""


class InvalidQueryError(SeekRelayError, ValueError):
    """A query value that cannot be searched: empty text, ``max_results`` out of range, an
    invalid domain, language or country code, a ``topic``, ``depth`` or ``time_range`` that is
    not one of its choices (of any type: ``depth=0`` too). Also a ``ValueError``, as these
    errors were before 0.4.1."""


class QueryTypeError(SeekRelayError, TypeError):
    """A query argument of the wrong type: ``max_results=1.5``, a string where a list of
    domains is expected, ``None`` in a domain list, a language or country code that is not a
    string (``language=0`` too). Also a ``TypeError``, as most of these errors were before
    0.4.1."""


class QueryRejectedError(SeekRelayError):
    """The request was blocked locally, before any network call (e.g. by the PII guard).

    ``findings`` lists the *kinds* of data that were detected (``"email"``,
    ``"payment_card"``...). The matched values themselves are never stored, so the
    exception is safe to log.
    """

    def __init__(self, message: str, *, findings: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.findings: tuple[str, ...] = tuple(findings)


class LimitExceededError(SeekRelayError):
    """A local limit of this relay (``max_requests_per_minute``) stopped the call.

    Nothing was sent. ``retry_after`` is the number of seconds until the next call can pass.
    """

    def __init__(self, message: str, *, retry_after: float) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class ProviderError(SeekRelayError):
    """A provider failed to serve a request."""

    retryable: bool = False
    fallback: bool = True

    def __init__(
        self,
        provider: str,
        message: str,
        *,
        status_code: int | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(f"[{provider}] {message}")
        self.provider = provider
        self.message = message
        self.status_code = status_code
        self.request_id = request_id


class AuthenticationError(ProviderError):
    """HTTP 401/403: the API key is missing, wrong or revoked, or access is denied.

    The relay puts the provider into cooldown, because retrying will not help.
    """


class QuotaExceededError(ProviderError):
    """Plan, credit or pay-as-you-go limit reached (Tavily 432/433, HTTP 402).

    The relay puts the provider into cooldown and falls back to the next one.
    """


class RateLimitError(ProviderError):
    """HTTP 429: too many requests in a short window."""

    retryable = True

    def __init__(
        self,
        provider: str,
        message: str,
        *,
        status_code: int | None = 429,
        request_id: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(provider, message, status_code=status_code, request_id=request_id)
        self.retry_after = retry_after


class ProviderUnavailableError(ProviderError):
    """Timeouts, connection errors, HTTP 5xx or a temporarily degraded provider."""

    retryable = True


class ProviderTimeoutError(ProviderUnavailableError):
    """The provider did not finish one request within its ``timeout``.

    Not retried: a provider that hung once usually hangs again, and a second wait of the
    same length would use up the time the next provider needs.
    """

    retryable = False


class TimeBudgetExceededError(ProviderUnavailableError):
    """The relay call's ``time_budget`` ran out while this provider was working.

    Not the provider's fault, so it does not count against the provider's health.
    """

    retryable = False


class InvalidRequestError(ProviderError):
    """HTTP 400/422 or a request that cannot be expressed for this provider."""

    fallback = False


class ResponseFormatError(ProviderError):
    """The provider answered 2xx but the payload had an unexpected shape."""


class UnsupportedOperationError(ProviderError):
    """The provider cannot do this: an operation it lacks (``extract`` on Brave) or a
    request it cannot express (e.g. a query too long for Brave once domain operators
    are added). Other providers may still succeed, so the relay falls back.
    """


class AllProvidersFailedError(SeekRelayError):
    """Every configured provider failed or was skipped.

    ``attempts`` records what happened with each provider, in order.
    """

    def __init__(self, attempts: Sequence[ProviderAttempt]) -> None:
        self.attempts: tuple[ProviderAttempt, ...] = tuple(attempts)
        if self.attempts:
            summary = "; ".join(f"{a.provider}: {a.error}" for a in self.attempts)
        else:
            summary = "no providers available"
        super().__init__(f"All providers failed ({summary})")
