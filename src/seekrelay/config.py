"""Build providers and a relay from environment variables.

Variables (all optional except at least one provider's credentials):

=============================== ===================================================
``SEEKRELAY_PROVIDERS``         Priority order, comma-separated.
                                Default ``local,tavily,brave,exa,searxng``.
``local``                       Extracts pages itself, no key: enabled when
                                ``seekrelay[extract]`` is installed. It cannot search.
``SEEKRELAY_FETCH_MAX_MB``      ``local``: largest page in MiB after unpacking (more than
                                ``0``). Default ``4``.
``SEEKRELAY_FETCH_PORTS``       ``local``: ports it may connect to, comma-separated.
                                Default ``80,443``.
``SEEKRELAY_FETCH_RETRY_429``   ``local``: longest ``Retry-After`` in seconds (at most
                                ``60``) waited out for one more try after a 429 answer;
                                ``0`` turns it off. Default ``5``.
``SEEKRELAY_EXTRACT_LINKS``     ``local``: ``true`` keeps links as ``[text](url)`` in
                                markdown; otherwise a link keeps its text only. Default
                                ``false``.
``SEEKRELAY_EXTRACT_IMAGES``    ``local``: ``true`` keeps images as ``![alt](src)`` in
                                markdown; otherwise they are left out. Default ``false``.
``SEEKRELAY_EXTRACT_UNSAFE_URLS`` ``local``: ``true`` keeps links and images with
                                ``javascript:``, ``data:``, ``file:`` and other non-web
                                addresses (dangerous to render). Default ``false``.
``SEEKRELAY_EXTRACT_OUTLINE``   ``local``: start the markdown with the title, the description
                                and a table of contents; ``false`` turns it off. Default
                                ``true``.
``SEEKRELAY_EXTRACT_OUTLINE_DEPTH`` ``local``: deepest heading level in that table of contents,
                                ``1`` to ``6``, or ``auto`` for every level the page has.
                                Default ``auto``.
``SEEKRELAY_RESPECT_ROBOTS``    ``local``: obey each site's robots.txt (RFC 9309); ``false``
                                skips it. Default ``true``.
``SEEKRELAY_EXTRACT_FALLBACK``  ``local``: failure codes for which a URL goes on to the next
                                provider that can extract, comma-separated; ``default``
                                adds the default list, ``none`` turns it off. Default:
                                ``http_401,http_403,http_429,http_5xx,timeout,not_html,
                                too_large,bad_encoding,bad_redirect,empty,interstitial,
                                extract_timeout,extract_error``. ``blocked_*`` and
                                ``robots_*`` are refused: never forwarded.
``TAVILY_API_KEY``              Enables Tavily.
``TAVILY_INCLUDE_ANSWER``       ``true`` to request Tavily's short answer.
``BRAVE_API_KEY``               Enables Brave (``BRAVE_SEARCH_API_KEY`` also works).
``EXA_API_KEY``                 Enables Exa.
``SEARXNG_BASE_URL``            Enables SearXNG, e.g. ``http://127.0.0.1:8888``.
``SEARXNG_ENGINES``             Comma-separated engine list (instance default if empty).
``SEARXNG_AUTH_HEADER``         Value for an ``Authorization`` header (reverse proxy).
``SEEKRELAY_TIMEOUT``           Limit for one request, to the last byte, in seconds. Default ``20``.
``SEEKRELAY_MAX_ATTEMPTS``      Attempts per provider. Default ``2``.
``SEEKRELAY_CACHE_TTL``         Cache TTL in seconds, ``0`` disables. Default ``600``.
``SEEKRELAY_COOLDOWN``          Cooldown after auth/quota errors. Default ``300``.
``SEEKRELAY_TIME_BUDGET``       Max seconds per call across all providers; ``0`` means
                                no limit. Default ``30``.
``SEEKRELAY_MAX_CONCURRENCY``   Requests in flight to each provider; ``0`` means no cap.
                                Default ``8``.
``SEEKRELAY_MAX_REQUESTS_PER_MINUTE`` Calls per minute that reach the providers; ``0`` or
                                empty means no limit. Default: no limit.
``SEEKRELAY_CACHE_MAX_MB``      Cache size limit in MiB; ``0`` limits entries only.
                                Default ``64``.
``SEEKRELAY_PII_GUARD``         ``false`` disables the PII guard. Default ``true``.
``SEEKRELAY_FALLBACK_ON_EMPTY`` ``true`` tries the next provider after an empty answer.
                                Default ``false``.
``SEEKRELAY_CACHE_PATH``        SQLite file for the cache and quota counts. Default:
                                none (both in memory).
``SEEKRELAY_QUOTA_<NAME>``      Credits per month for a provider, e.g.
                                ``SEEKRELAY_QUOTA_TAVILY=1000``. Default: no quota.
``SEEKRELAY_QUOTA_RESET_DAY``   Day of the month (1-28, UTC) the quotas start over.
                                Default ``1``.
``SEEKRELAY_QUOTA_STOP``        ``false`` only warns when a quota is used up instead
                                of skipping the provider. Default ``true``.
``SEEKRELAY_LLM_IMAGES``        ``true`` keeps markdown images in ``to_llm_context()``.
                                Default ``false``: they become ``[image: alt]``.
``SEEKRELAY_LLM_LINKS``         ``rewrite`` (``text (url)``), ``text`` or ``keep``.
                                Default ``rewrite``.
``SEEKRELAY_ALLOW_PII``         ``true`` returns pages and results without masking
                                personal data. Default ``false`` (masked).
=============================== ===================================================

Providers missing credentials are skipped, so one ``.env`` works on machines with different
keys: with a WARNING log when named in ``SEEKRELAY_PROVIDERS`` or ``order``, with an INFO log
when they come from the default order. If none is left, the error names each skipped provider
and the variable it needs.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ._fallback import DEFAULT_FALLBACK_REASONS, check_fallback_reasons
from .errors import ConfigurationError, NoProviderConfiguredError
from .models import LLM_LINK_MODES
from .pii import PIIGuard
from .providers import (
    EXTRACT_EXTRA_HINT,
    BraveProvider,
    ExaProvider,
    SearchProvider,
    SearXNGProvider,
    TavilyProvider,
    load_local_provider,
)
from .quota import MAX_QUOTA
from .relay import RetryPolicy, SeekRelay

__all__ = [
    "DEFAULT_PROVIDER_ORDER",
    "build_providers_from_env",
    "build_relay_from_env",
    "parse_csv",
    "read_env_file",
]

logger = logging.getLogger("seekrelay")

DEFAULT_PROVIDER_ORDER = ("local", "tavily", "brave", "exa", "searxng")

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}
_BRAVE_KEY_NAMES = ("BRAVE_API_KEY", "BRAVE_SEARCH_API_KEY")
_CREDENTIALS: dict[str, tuple[str, ...]] = {
    "tavily": ("TAVILY_API_KEY",),
    "brave": _BRAVE_KEY_NAMES,
    "exa": ("EXA_API_KEY",),
    "searxng": ("SEARXNG_BASE_URL",),
}
_PORT_RE = re.compile(r"[0-9]{1,5}")
DEFAULT_LOCAL_PARALLEL = 8  # downloads at once when SEEKRELAY_MAX_CONCURRENCY is 0 (no cap)
MAX_RETRY_429_WAIT = 60.0  # seconds: SEEKRELAY_FETCH_RETRY_429 above this is refused
_SKIPPED_LOG_ATTR = "seekrelay_skipped"
"""Set on the log record of a skipped provider, so that ``seekrelay providers`` can leave it out
(it prints the same as a ``skipped:`` line)."""
_MAX_ENV_FILE_BYTES = 1_048_576
_ENV_BLANKS = " \t"
_ENV_EXPORT_RE = re.compile(r"^export[ \t]+")
_ENV_COMMENT_RE = re.compile(r"[ \t]#")


def _get(env: Mapping[str, str], *names: str) -> str | None:
    for name in names:
        value = env.get(name)
        if value is not None and value.strip():
            return value.strip()
    return None


def _bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    value = env.get(name)
    if value is None or not value.strip():  # unset or empty: keep the safe default
        return default
    lowered = value.strip().lower()
    if lowered in _TRUE:
        return True
    if lowered in _FALSE:
        return False
    # The value is not repeated: a setting typed into the wrong variable may be a secret.
    raise ConfigurationError(f"{name} must be true or false (also 1/0, yes/no, on/off)")


def _number(
    env: Mapping[str, str], name: str, default: float, cast: Callable[[str], Any] = float
) -> Any:
    value = env.get(name)
    if value is None or not value.strip():
        return default
    # Neither the message nor __context__ repeats the value (Python's own error quotes it): a
    # setting typed into the wrong variable may be a secret, and the message reaches logs.
    kind = "a whole number" if cast is int else "a number"
    number: Any = None
    with contextlib.suppress(ValueError, OverflowError):
        number = cast(value.strip())
    if number is None:
        raise ConfigurationError(f"{name} must be {kind}")
    finite: bool | None = None
    with contextlib.suppress(OverflowError):  # an int with hundreds of digits
        finite = math.isfinite(number)
    if finite is None:
        raise ConfigurationError(f"{name} is too large")
    if not finite:
        raise ConfigurationError(f"{name} must be a finite number")
    if number < 0:
        raise ConfigurationError(f"{name} must not be negative")
    return number


def parse_csv(value: str | None) -> list[str]:
    """Split a comma-separated setting into lower-case, non-empty items."""
    return [part.strip().lower() for part in (value or "").split(",") if part.strip()]


def read_env_file(path: str | os.PathLike[str]) -> dict[str, str]:
    """Parse a minimal ``.env`` file: ``KEY=VALUE`` lines, ``#`` comments, optional quotes.

    Kept dependency-free on purpose; use python-dotenv if you need interpolation.
    """
    # A size cap, not a check for regular files: a symlink to /dev/zero has to stop here, but
    # --env-file <(sops -d file) is a pipe and a legitimate use.
    with open(path, "rb") as file:
        data = file.read(_MAX_ENV_FILE_BYTES + 1)
    if len(data) > _MAX_ENV_FILE_BYTES:
        raise ConfigurationError(f"{path}: larger than 1 MiB")

    values: dict[str, str] = {}
    # LF only: str.splitlines() also breaks on VT, FF, FS, GS, RS, NEL, LS, PS and a lone CR, so
    # a line that grep and the shell see as one comment could carry live settings. Spaces and
    # tabs only, for the same reason: str.strip() also takes NBSP and those separators, and a
    # name that grep cannot find would still take effect. A CR inside a line can hide the rest
    # of it on a terminal. utf-8-sig: a BOM must not silently lose the first setting.
    for number, line in enumerate(data.decode("utf-8-sig").split("\n"), start=1):
        stripped = line.removesuffix("\r").strip(_ENV_BLANKS)
        if not stripped or stripped.startswith("#"):
            continue
        if "\r" in stripped:
            raise ConfigurationError(f"{path}:{number}: carriage return inside a line")
        stripped = _ENV_EXPORT_RE.sub("", stripped)
        if "=" not in stripped:
            raise ConfigurationError(f"{path}:{number}: expected KEY=VALUE")
        key, raw_value = stripped.split("=", 1)
        key, value = key.strip(_ENV_BLANKS), raw_value.strip(_ENV_BLANKS)
        if value[:1] in ("'", '"'):
            closing = value.find(value[0], 1)
            if closing == -1:
                raise ConfigurationError(f"{path}:{number}: unterminated quote")
            value = value[1:closing]  # anything after the closing quote is a comment
        elif value.startswith("#") and raw_value[:1] in (" ", "\t"):
            value = ""  # as in the shell, "KEY= # note" is empty and "KEY=#abc" is a value
        else:
            value = _ENV_COMMENT_RE.split(value, maxsplit=1)[0].rstrip(_ENV_BLANKS)
        values[key] = value
    return values


def build_providers_from_env(
    env: Mapping[str, str] | None = None,
    *,
    order: list[str] | None = None,
) -> list[SearchProvider]:
    """Create the providers that have credentials, in the configured order.

    Raises:
        NoProviderConfiguredError: no provider has credentials.
        ConfigurationError: unknown provider name or an invalid setting.
    """
    env = os.environ if env is None else env
    names, named = _provider_names(env, order)
    unknown = sorted(set(names) - set(DEFAULT_PROVIDER_ORDER))
    if unknown:
        raise ConfigurationError(
            f"Unknown provider(s): {', '.join(unknown)}. Known: {', '.join(DEFAULT_PROVIDER_ORDER)}"
        )
    timeout = _number(env, "SEEKRELAY_TIMEOUT", 20.0)
    common: dict[str, Any] = {
        "timeout": timeout,
        "max_concurrency": _number(env, "SEEKRELAY_MAX_CONCURRENCY", 8, int) or None,
    }

    # Settings first: a bad value must fail before any provider opens a connection pool.
    fetch = _fetch_settings(env, common) if "local" in names else {}
    providers: list[SearchProvider] = []
    try:
        _build_into(providers, env, names, common, fetch)
    except BaseException:
        _discard(providers)  # the ones built before the failing setting
        raise
    skipped = _skipped(env, names)
    if not providers:
        if not skipped:
            raise NoProviderConfiguredError(
                "No search provider is configured. Set at least one of "
                "TAVILY_API_KEY, BRAVE_API_KEY, EXA_API_KEY or SEARXNG_BASE_URL."
            )
        detail = ", ".join(f"{name} ({reason})" for name, reason in skipped)
        raise NoProviderConfiguredError(f"No search provider is configured: {detail}.")
    # A provider named on purpose and then left out is worth a warning; one from the default
    # order is not (a machine without a Brave key is normal).
    level = logging.WARNING if named else logging.INFO
    for name, reason in skipped:
        logger.log(level, "provider %s skipped: %s", name, reason, extra={_SKIPPED_LOG_ATTR: True})
    return providers


def _provider_names(env: Mapping[str, str], order: list[str] | None) -> tuple[list[str], bool]:
    """The providers to build, in order, and whether they were named rather than defaulted."""
    if order:
        return [name.strip().lower() for name in order if name.strip()], True
    named = parse_csv(env.get("SEEKRELAY_PROVIDERS"))
    return (named, True) if named else (list(DEFAULT_PROVIDER_ORDER), False)


def _skipped(env: Mapping[str, str], names: list[str]) -> list[tuple[str, str]]:
    """Providers among ``names`` that cannot be built, with what each one needs."""
    skipped = []
    for name in dict.fromkeys(names):
        if name == "local":
            if not _extract_extra_installed():
                skipped.append((name, "the extract extra is not installed"))
        elif name in _CREDENTIALS and _get(env, *_CREDENTIALS[name]) is None:
            skipped.append((name, " or ".join(_CREDENTIALS[name]) + " is not set"))
    return skipped


def _extract_extra_installed() -> bool:
    try:
        load_local_provider()
    except ImportError as exc:
        if str(exc) != EXTRACT_EXTRA_HINT:
            raise  # a broken install of the extra, not a missing one: say so
        return False
    return True


def _fetch_settings(env: Mapping[str, str], common: Mapping[str, Any]) -> dict[str, Any]:
    """Settings of provider ``local``; the names of bad variables, never their values."""
    max_mb = _number(env, "SEEKRELAY_FETCH_MAX_MB", 4.0)
    if max_mb == 0:
        raise ConfigurationError("SEEKRELAY_FETCH_MAX_MB must be more than 0")
    ports: list[int] = []
    for item in parse_csv(env.get("SEEKRELAY_FETCH_PORTS")) or ["80", "443"]:
        port = int(item) if _PORT_RE.fullmatch(item) else 0
        if not 1 <= port <= 65535:
            raise ConfigurationError(
                "SEEKRELAY_FETCH_PORTS must be port numbers from 1 to 65535, comma-separated"
            )
        ports.append(port)
    retry_429 = _number(env, "SEEKRELAY_FETCH_RETRY_429", 5.0)
    if retry_429 > MAX_RETRY_429_WAIT:
        raise ConfigurationError(
            f"SEEKRELAY_FETCH_RETRY_429 must be at most {MAX_RETRY_429_WAIT:g} seconds"
        )
    return {
        "max_bytes": max(1, int(max_mb * 1024 * 1024)),
        "ports": tuple(dict.fromkeys(ports)),
        "fetch_timeout": common["timeout"],
        "max_parallel": common["max_concurrency"] or DEFAULT_LOCAL_PARALLEL,
        "retry_429_wait": float(retry_429),
        "respect_robots": _bool(env, "SEEKRELAY_RESPECT_ROBOTS", True),
        "links": _bool(env, "SEEKRELAY_EXTRACT_LINKS", False),
        "images": _bool(env, "SEEKRELAY_EXTRACT_IMAGES", False),
        "unsafe_urls": _bool(env, "SEEKRELAY_EXTRACT_UNSAFE_URLS", False),
        "outline": _bool(env, "SEEKRELAY_EXTRACT_OUTLINE", True),
        "outline_depth": _outline_depth(env),
        "fallback_on": _fallback_reasons(env),
    }


def _outline_depth(env: Mapping[str, str]) -> int | None:
    """``SEEKRELAY_EXTRACT_OUTLINE_DEPTH``: ``None`` for ``auto``; the value is never quoted."""
    name = "SEEKRELAY_EXTRACT_OUTLINE_DEPTH"
    value = (env.get(name) or "").strip().lower()
    if value in ("", "auto"):
        return None
    if value not in ("1", "2", "3", "4", "5", "6"):
        raise ConfigurationError(f"{name} must be auto or a heading level from 1 to 6")
    return int(value)


def _llm_links(env: Mapping[str, str]) -> str:
    """``SEEKRELAY_LLM_LINKS``: rewrite, text or keep; the value is never quoted."""
    name = "SEEKRELAY_LLM_LINKS"
    value = (env.get(name) or "").strip().lower()
    if not value:
        return "rewrite"
    if value not in LLM_LINK_MODES:
        raise ConfigurationError(f"{name} must be rewrite, text or keep")
    return value


def _fallback_reasons(env: Mapping[str, str]) -> frozenset[str]:
    """``SEEKRELAY_EXTRACT_FALLBACK`` as a set of failure codes; the value is never quoted."""
    name = "SEEKRELAY_EXTRACT_FALLBACK"
    items = parse_csv(env.get(name))
    if not items:
        return DEFAULT_FALLBACK_REASONS
    if any(item == "none" or item in _FALSE for item in items):
        if len(items) > 1:
            raise ConfigurationError(f"{name}: none cannot be combined with reason codes")
        return frozenset()
    reasons = set(DEFAULT_FALLBACK_REASONS) if "default" in items else set()
    problem: str | None = None
    try:
        reasons |= check_fallback_reasons(item for item in items if item != "default")
    except ValueError as exc:
        problem = str(exc)
    if problem is not None:  # raised here, so the ValueError is not kept as __context__
        raise ConfigurationError(f"{name}: {problem}")
    return frozenset(reasons)


def _skipped_providers(
    env: Mapping[str, str] | None = None, *, order: list[str] | None = None
) -> list[tuple[str, str]]:
    """Providers that :func:`build_providers_from_env` would skip for missing credentials.

    Returns ``(name, reason)`` pairs, e.g. ``("searxng", "SEARXNG_BASE_URL is not set")``. Only
    variable names are given, never values.
    """
    env = os.environ if env is None else env
    names, _ = _provider_names(env, order)
    return _skipped(env, names)


def _build_into(
    providers: list[SearchProvider],
    env: Mapping[str, str],
    names: list[str],
    common: dict[str, Any],
    fetch: dict[str, Any],
) -> None:
    for name in dict.fromkeys(names):
        if name == "local":
            if _extract_extra_installed():
                providers.append(load_local_provider()(**fetch))
                continue
        elif name == "tavily":
            key = _get(env, "TAVILY_API_KEY")
            if key:
                providers.append(
                    TavilyProvider(
                        key,
                        include_answer=_bool(env, "TAVILY_INCLUDE_ANSWER", False),
                        **common,
                    )
                )
                continue
        elif name == "brave":
            key = _get(env, *_BRAVE_KEY_NAMES)
            if key:
                providers.append(BraveProvider(key, **common))
                continue
        elif name == "exa":
            key = _get(env, "EXA_API_KEY")
            if key:
                providers.append(ExaProvider(key, **common))
                continue
        elif name == "searxng":
            base_url = _get(env, "SEARXNG_BASE_URL")
            if base_url:
                auth = _get(env, "SEARXNG_AUTH_HEADER")
                providers.append(
                    SearXNGProvider(
                        base_url,
                        engines=parse_csv(env.get("SEARXNG_ENGINES")),
                        headers={"Authorization": auth} if auth else None,
                        **common,
                    )
                )
                continue
        # Without credentials: reported by the caller (see _skipped).


def _merge_env_file(env: Mapping[str, str], path: str | os.PathLike[str]) -> dict[str, str]:
    """Put a file's values under ``env``. The Brave key has two names, so either one hides both."""
    values = read_env_file(path)
    if any(name in env for name in _BRAVE_KEY_NAMES):
        for name in _BRAVE_KEY_NAMES:
            values.pop(name, None)
    return {**values, **env}


def build_relay_from_env(
    env: Mapping[str, str] | None = None,
    *,
    env_file: str | os.PathLike[str] | None = None,
    **overrides: Any,
) -> SeekRelay:
    """Create a :class:`SeekRelay` from environment variables.

    ``env_file`` is a ``.env`` file read in addition to ``env`` (see
    :func:`read_env_file`); variables already present in ``env`` win. Keyword
    ``overrides`` are passed to :class:`SeekRelay` and win over the env.
    ``order=[...]`` overrides the provider order.
    """
    env = os.environ if env is None else env
    if env_file is not None:
        env = _merge_env_file(env, env_file)
    order = overrides.pop("order", None)
    # Settings first: a bad value must fail before any provider opens an HTTP client.
    cache_mb = _number(env, "SEEKRELAY_CACHE_MAX_MB", 64.0)
    cache_bytes = cache_mb * 1024 * 1024
    if not math.isfinite(cache_bytes):  # finite in megabytes, infinite in bytes
        raise ConfigurationError("SEEKRELAY_CACHE_MAX_MB is too large")
    reset_day = _number(env, "SEEKRELAY_QUOTA_RESET_DAY", 1, int)
    if not 1 <= reset_day <= 28:
        raise ConfigurationError("SEEKRELAY_QUOTA_RESET_DAY must be a day from 1 to 28")
    quotas: dict[str, float] = {}
    for name in DEFAULT_PROVIDER_ORDER:
        variable = f"SEEKRELAY_QUOTA_{name.upper()}"
        quotas[name] = float(_number(env, variable, 0.0))
        if quotas[name] > MAX_QUOTA:  # QuotaBook would name the provider, not the variable
            raise ConfigurationError(f"{variable} must be at most {MAX_QUOTA:.0e} credits")
    settings: dict[str, Any] = {
        "retry": RetryPolicy(max_attempts=_number(env, "SEEKRELAY_MAX_ATTEMPTS", 2, int) or 1),
        "cache_ttl": _number(env, "SEEKRELAY_CACHE_TTL", 600.0) or None,
        "cache_max_bytes": max(int(cache_bytes), 1) if cache_mb else None,
        "cooldown_seconds": _number(env, "SEEKRELAY_COOLDOWN", 300.0),
        "time_budget": _number(env, "SEEKRELAY_TIME_BUDGET", 30.0) or None,
        "max_requests_per_minute": (
            _number(env, "SEEKRELAY_MAX_REQUESTS_PER_MINUTE", 0, int) or None
        ),
        "pii_guard": PIIGuard() if _bool(env, "SEEKRELAY_PII_GUARD", True) else None,
        "fallback_on_empty": _bool(env, "SEEKRELAY_FALLBACK_ON_EMPTY", False),
        "cache_path": _get(env, "SEEKRELAY_CACHE_PATH"),
        "quota_reset_day": reset_day,
        "quota_stop": _bool(env, "SEEKRELAY_QUOTA_STOP", True),
        "llm_images": _bool(env, "SEEKRELAY_LLM_IMAGES", False),
        "llm_links": _llm_links(env),
        "allow_pii": _bool(env, "SEEKRELAY_ALLOW_PII", False),
    }
    providers = build_providers_from_env(env, order=order)
    built = {p.name for p in providers}
    # A quota for a provider without credentials on this machine is ignored, like its name
    # in SEEKRELAY_PROVIDERS.
    settings["quotas"] = {name: q for name, q in quotas.items() if q and name in built} or None
    settings.update(overrides)
    try:
        return SeekRelay(providers, **settings)
    except BaseException:
        _discard(providers)
        raise


_closing: set[asyncio.Task[Any]] = set()  # strong references until the tasks finish


def _discard(providers: Sequence[SearchProvider]) -> None:
    """Close the HTTP clients of providers that will never be used."""

    async def close_all() -> None:
        await asyncio.gather(*(p.aclose() for p in providers), return_exceptions=True)

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(close_all())
        return
    task = loop.create_task(close_all())
    _closing.add(task)
    task.add_done_callback(_closing.discard)
