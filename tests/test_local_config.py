"""Provider ``local`` in the package: lazy import, configuration, and the relay around it."""

from __future__ import annotations

import logging
import sys
from collections.abc import Iterator

import pytest

import seekrelay
from seekrelay import ConfigurationError, NoProviderConfiguredError, SeekRelay, config
from seekrelay.config import build_providers_from_env, build_relay_from_env

from .conftest import FakeProvider

_REAL_CHECK = config._extract_extra_installed


@pytest.fixture
def with_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("trafilatura")
    monkeypatch.setattr(config, "_extract_extra_installed", _REAL_CHECK)


@pytest.fixture
def without_extra(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Imports as if trafilatura were not installed."""
    for name in [n for n in sys.modules if n == "trafilatura" or n.startswith("trafilatura.")]:
        monkeypatch.delitem(sys.modules, name)
    for name in ("seekrelay.providers.local", "seekrelay._extract"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setitem(sys.modules, "trafilatura", None)  # type: ignore[arg-type]
    monkeypatch.setattr(config, "_extract_extra_installed", _REAL_CHECK)
    yield


# --- import -----------------------------------------------------------------------------------


def test_without_the_extra_the_import_says_what_to_install(without_extra: None) -> None:
    with pytest.raises(ImportError, match=r"pip install 'seekrelay\[extract\]'"):
        _ = seekrelay.LocalProvider
    with pytest.raises(ImportError, match="extract extra"):
        from seekrelay.providers import LocalProvider  # noqa: F401
    assert "LocalProvider" not in seekrelay.__all__
    assert not config._extract_extra_installed()


def test_star_import_works_without_the_extra(without_extra: None) -> None:
    namespace: dict[str, object] = {}
    exec("from seekrelay import *", namespace)
    exec("from seekrelay.providers import *", namespace)
    assert "SeekRelay" in namespace


def test_with_the_extra_the_class_is_there(with_extra: None) -> None:
    from seekrelay.providers.local import LocalProvider

    assert seekrelay.LocalProvider is LocalProvider
    assert LocalProvider.supports_extract
    assert not LocalProvider.supports_search


def test_unknown_attribute_is_still_an_attribute_error() -> None:
    with pytest.raises(AttributeError):
        _ = seekrelay.NoSuchThing  # type: ignore[attr-defined]


# --- configuration ----------------------------------------------------------------------------


async def test_local_comes_first_by_default(with_extra: None) -> None:
    providers = build_providers_from_env({"TAVILY_API_KEY": "tvly-x"})
    assert [p.name for p in providers] == ["local", "tavily"]
    for provider in providers:
        await provider.aclose()


async def test_fetch_settings_reach_the_provider(with_extra: None) -> None:
    env = {
        "SEEKRELAY_FETCH_MAX_MB": "0.5",
        "SEEKRELAY_FETCH_PORTS": " 8080, 443,8080 ",
        "SEEKRELAY_TIMEOUT": "7",
        "SEEKRELAY_MAX_CONCURRENCY": "0",
    }
    (local,) = build_providers_from_env(env)
    assert local._fetcher._max_bytes == 512 * 1024  # type: ignore[attr-defined]
    assert local._fetcher._ports == frozenset({8080, 443})  # type: ignore[attr-defined]
    assert local._fetcher._timeout == 7.0  # type: ignore[attr-defined]
    assert local._fetch_slots._value == config.DEFAULT_LOCAL_PARALLEL  # type: ignore[attr-defined]
    await local.aclose()


async def test_defaults_without_fetch_settings(with_extra: None) -> None:
    (local,) = build_providers_from_env({})
    assert local._fetcher._max_bytes == 4 * 1024 * 1024  # type: ignore[attr-defined]
    assert local._fetcher._ports == frozenset({80, 443})  # type: ignore[attr-defined]
    await local.aclose()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("SEEKRELAY_FETCH_MAX_MB", "0"),
        ("SEEKRELAY_FETCH_MAX_MB", "-1"),
        ("SEEKRELAY_FETCH_MAX_MB", "lots"),
        ("SEEKRELAY_FETCH_MAX_MB", "inf"),
        ("SEEKRELAY_FETCH_PORTS", "0"),
        ("SEEKRELAY_FETCH_PORTS", "65536"),
        ("SEEKRELAY_FETCH_PORTS", "443,https"),
        ("SEEKRELAY_FETCH_PORTS", "+443"),
        ("SEEKRELAY_FETCH_PORTS", "٤٤٣"),  # Arabic-Indic digits
        ("SEEKRELAY_FETCH_PORTS", "123456"),
    ],
)
def test_bad_fetch_settings_name_the_variable_not_the_value(
    with_extra: None, name: str, value: str
) -> None:
    with pytest.raises(ConfigurationError) as info:
        build_providers_from_env({name: value, "TAVILY_API_KEY": "tvly-x"})
    assert name in str(info.value)
    if value != "0":  # "must be more than 0" is the rule, not the value
        assert value not in str(info.value)
    assert info.value.__context__ is None


def test_fetch_settings_are_not_read_when_local_is_not_used(with_extra: None) -> None:
    env = {"SEEKRELAY_FETCH_PORTS": "nonsense", "SEEKRELAY_PROVIDERS": "searxng"}
    env["SEARXNG_BASE_URL"] = "http://127.0.0.1:8888"
    (searxng,) = build_providers_from_env(env)
    assert searxng.name == "searxng"


def test_without_the_extra_local_is_skipped_quietly(
    without_extra: None, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="seekrelay"):
        providers = build_providers_from_env({"TAVILY_API_KEY": "tvly-x"})
    assert [p.name for p in providers] == ["tavily"]
    assert (logging.INFO, "provider local skipped: the extract extra is not installed") in [
        (r.levelno, r.getMessage()) for r in caplog.records
    ]


def test_named_local_without_the_extra_warns(
    without_extra: None, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="seekrelay"):
        build_providers_from_env(
            {"TAVILY_API_KEY": "tvly-x", "SEEKRELAY_PROVIDERS": "local,tavily"}
        )
    assert [r.levelno for r in caplog.records if "local" in r.getMessage()] == [logging.WARNING]


def test_only_local_named_without_the_extra_is_no_provider(without_extra: None) -> None:
    with pytest.raises(NoProviderConfiguredError, match="local \\(the extract extra"):
        build_providers_from_env({"SEEKRELAY_PROVIDERS": "local"})


async def test_with_the_extra_no_key_is_needed_but_search_is_refused(with_extra: None) -> None:
    relay = build_relay_from_env({})
    assert relay.provider_names == ["local"]
    with pytest.raises(ConfigurationError, match="supports search"):
        await relay.search("anything")
    await relay.aclose()


# --- relay ------------------------------------------------------------------------------------


async def test_search_passes_over_providers_that_cannot_search() -> None:
    extract_only = FakeProvider("x", extract=True, search=False)
    searcher = FakeProvider("s")
    relay = SeekRelay([extract_only, searcher], cache_ttl=None)
    response = await relay.search("query")
    assert response.provider == "s"
    assert response.attempts == ()
    assert extract_only.calls == 0
    assert relay.stats().providers.get("x") is None or relay.stats().providers["x"].calls == 0
    await relay.aclose()


async def test_search_without_a_search_provider_is_a_configuration_error() -> None:
    relay = SeekRelay([FakeProvider("x", extract=True, search=False)], cache_ttl=None)
    with pytest.raises(ConfigurationError, match="supports search"):
        await relay.search("query")
    await relay.aclose()


async def test_extract_passes_the_format() -> None:
    provider = FakeProvider("x", extract=True)
    relay = SeekRelay([provider], cache_ttl=None)
    await relay.extract("https://example.com/")
    await relay.extract("https://example.com/", format="text")
    assert provider.formats == ["markdown", "text"]
    await relay.aclose()


def test_extract_sync_passes_the_format() -> None:
    provider = FakeProvider("x", extract=True)
    relay = SeekRelay([provider], cache_ttl=None)
    relay.extract_sync("https://example.com/", format="text")
    assert provider.formats == ["text"]
    relay.close()


async def test_extract_refuses_an_unknown_format_before_any_provider() -> None:
    provider = FakeProvider("x", extract=True)
    relay = SeekRelay([provider], cache_ttl=None)
    with pytest.raises(ValueError, match="markdown") as info:
        await relay.extract("https://example.com/", format="html")
    assert "html" not in str(info.value)
    assert provider.calls == 0
    await relay.aclose()


async def test_fallback_settings_reach_the_provider(with_extra: None) -> None:
    env = {"SEEKRELAY_EXTRACT_FALLBACK": "default,tls_error", "SEEKRELAY_FETCH_RETRY_429": "0"}
    (local,) = build_providers_from_env(env)
    assert "tls_error" in local.fallback_on  # type: ignore[attr-defined]
    assert "http_403" in local.fallback_on  # type: ignore[attr-defined]
    assert local._retry_429_wait == 0  # type: ignore[attr-defined]
    await local.aclose()

    (local,) = build_providers_from_env({"SEEKRELAY_EXTRACT_FALLBACK": "none"})
    assert local.fallback_on == frozenset()  # type: ignore[attr-defined]
    assert local._retry_429_wait == 5  # type: ignore[attr-defined]
    await local.aclose()


@pytest.mark.parametrize("value", ["61", "-1", "soon", "inf"])
def test_bad_retry_429_settings_name_the_variable_not_the_value(
    with_extra: None, value: str
) -> None:
    with pytest.raises(ConfigurationError) as info:
        build_providers_from_env({"SEEKRELAY_FETCH_RETRY_429": value})
    assert "SEEKRELAY_FETCH_RETRY_429" in str(info.value)
    assert value not in str(info.value)
    assert info.value.__context__ is None


def test_a_never_forwarded_reason_stops_the_configuration(with_extra: None) -> None:
    with pytest.raises(ConfigurationError, match="never sent"):
        build_providers_from_env({"SEEKRELAY_EXTRACT_FALLBACK": "blocked_address"})


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        (
            {},
            {
                "links": False,
                "images": False,
                "unsafe_urls": False,
                "outline": True,
                "outline_depth": None,
            },
        ),
        (
            {"SEEKRELAY_EXTRACT_LINKS": "true", "SEEKRELAY_EXTRACT_IMAGES": "yes"},
            {
                "links": True,
                "images": True,
                "unsafe_urls": False,
                "outline": True,
                "outline_depth": None,
            },
        ),
        (
            {
                "SEEKRELAY_EXTRACT_LINKS": "false",
                "SEEKRELAY_EXTRACT_IMAGES": "no",
                "SEEKRELAY_EXTRACT_UNSAFE_URLS": "true",
                "SEEKRELAY_EXTRACT_OUTLINE": "off",
                "SEEKRELAY_EXTRACT_OUTLINE_DEPTH": " 2 ",
            },
            {
                "links": False,
                "images": False,
                "unsafe_urls": True,
                "outline": False,
                "outline_depth": 2,
            },
        ),
    ],
)
async def test_markdown_settings_reach_the_extractor(
    with_extra: None, env: dict[str, str], expected: dict[str, bool]
) -> None:
    (local,) = build_providers_from_env(env)
    assert local._extractor._options == expected  # type: ignore[attr-defined]
    await local.aclose()


@pytest.mark.parametrize(
    "name", ["SEEKRELAY_EXTRACT_LINKS", "SEEKRELAY_EXTRACT_IMAGES", "SEEKRELAY_EXTRACT_UNSAFE_URLS"]
)
def test_bad_markdown_settings_name_the_variable_not_the_value(with_extra: None, name: str) -> None:
    with pytest.raises(ConfigurationError) as info:
        build_providers_from_env({name: "maybe-secret"})
    assert name in str(info.value)
    assert "maybe-secret" not in str(info.value)


@pytest.mark.parametrize("value", ["AUTO", "auto", "", "1", "6"])
async def test_outline_depth_values(with_extra: None, value: str) -> None:
    (local,) = build_providers_from_env({"SEEKRELAY_EXTRACT_OUTLINE_DEPTH": value})
    expected = int(value) if value.isdigit() else None
    assert local._extractor._options["outline_depth"] == expected  # type: ignore[attr-defined]
    await local.aclose()


@pytest.mark.parametrize("value", ["0", "7", "-1", "deep", "2.5", "\u0663"])
def test_a_bad_outline_depth_names_the_variable_not_the_value(with_extra: None, value: str) -> None:
    with pytest.raises(ConfigurationError) as info:
        build_providers_from_env({"SEEKRELAY_EXTRACT_OUTLINE_DEPTH": value})
    assert "SEEKRELAY_EXTRACT_OUTLINE_DEPTH" in str(info.value)
    assert f" {value}" not in str(info.value)
