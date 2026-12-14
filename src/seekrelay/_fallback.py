"""Which failures of provider ``local`` may go on to the next provider that can extract.

A URL that ``local`` could not deliver is handed to the next provider (Tavily today) only for a
reason listed here. The default list holds failures another fetcher may get past: the site
refused us (401, 403, 429 after one wait), was down (5xx), slow, showed a challenge page, sent no
text, sent a body we do not read (PDF, ``br``), or was larger than our limit.

Failures that mean "this address must not be fetched" never go anywhere, whatever the setting:
``blocked_*`` (a private address, a port or a URL our checks refused) and ``robots_*`` (the
site's robots.txt). Sending those URLs to a third party would leak internal host names or ignore
the site's wish.

This module has no dependency on the ``extract`` extra, so the configuration can be checked
without it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

__all__ = [
    "DEFAULT_FALLBACK_REASONS",
    "FALLBACK_REASONS",
    "NEVER_FORWARDED_PREFIXES",
    "check_fallback_reasons",
    "may_forward",
]

NEVER_FORWARDED_PREFIXES = ("blocked_", "robots_")

FALLBACK_REASONS: frozenset[str] = frozenset(
    {
        "timeout",
        "network_error",
        "tls_error",
        "not_html",
        "too_large",
        "bad_encoding",
        "bad_redirect",
        "too_many_redirects",
        "empty",
        "interstitial",
        "extract_timeout",
        "extract_error",
        "http_4xx",
        "http_5xx",
    }
)
"""Named codes a setting may list; ``http_<status>`` (400-599) is accepted as well."""

DEFAULT_FALLBACK_REASONS: frozenset[str] = frozenset(
    {
        "http_401",
        "http_403",
        "http_429",
        "http_5xx",
        "timeout",
        "not_html",
        "too_large",
        "bad_encoding",
        "bad_redirect",
        "empty",
        "interstitial",
        "extract_timeout",
        "extract_error",
    }
)

_HTTP_RE = re.compile(r"http_([45][0-9][0-9])")


def check_fallback_reasons(reasons: Iterable[str]) -> frozenset[str]:
    """The reasons as a set; ``ValueError`` for an unknown code or a never-forwarded one.

    Messages never repeat the value: a setting typed into the wrong variable may be a secret.
    """
    checked: set[str] = set()
    for reason in reasons:
        if not isinstance(reason, str):
            raise ValueError("fallback reasons must be strings")
        if reason.startswith(NEVER_FORWARDED_PREFIXES):
            raise ValueError("blocked_* and robots_* failures are never sent to another provider")
        if reason not in FALLBACK_REASONS and not _HTTP_RE.fullmatch(reason):
            raise ValueError(
                "unknown fallback reason; use the codes of FailedExtraction.error, http_4xx "
                "or http_5xx"
            )
        checked.add(reason)
    return frozenset(checked)


def may_forward(reason: str, allowed: frozenset[str]) -> bool:
    """True when a URL that failed for ``reason`` may be tried by the next provider."""
    if reason.startswith(NEVER_FORWARDED_PREFIXES):
        return False
    if reason in allowed:
        return True
    match = _HTTP_RE.fullmatch(reason)
    return match is not None and f"http_{match.group(1)[0]}xx" in allowed
