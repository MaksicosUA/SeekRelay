from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest

import seekrelay
from seekrelay import (
    BraveProvider,
    ConfigurationError,
    NoProviderConfiguredError,
    SearXNGProvider,
    SeekRelay,
    TavilyProvider,
)
from seekrelay.config import build_providers_from_env, build_relay_from_env, read_env_file


async def test_builds_available_providers_in_order() -> None:
    env = {
        "SEEKRELAY_PROVIDERS": "searxng, tavily ,brave",
        "TAVILY_API_KEY": "tvly-x",
        "SEARXNG_BASE_URL": "http://127.0.0.1:8888",
        "SEARXNG_ENGINES": "duckduckgo,brave",
    }
    providers = build_providers_from_env(env)
    assert [type(p) for p in providers] == [SearXNGProvider, TavilyProvider]
    for p in providers:
        await p.aclose()


async def test_default_order_and_brave_alias() -> None:
    env = {"BRAVE_SEARCH_API_KEY": "b", "TAVILY_API_KEY": "t"}
    providers = build_providers_from_env(env)
    assert [type(p) for p in providers] == [TavilyProvider, BraveProvider]
    for p in providers:
        await p.aclose()


def test_errors() -> None:
    with pytest.raises(ConfigurationError, match="No search provider"):
        build_providers_from_env({})
    with pytest.raises(ConfigurationError, match="Unknown provider"):
        build_providers_from_env({"SEEKRELAY_PROVIDERS": "google", "TAVILY_API_KEY": "t"})
    with pytest.raises(ConfigurationError, match="SEEKRELAY_PII_GUARD"):
        build_relay_from_env({"TAVILY_API_KEY": "t", "SEEKRELAY_PII_GUARD": "maybe"})
    with pytest.raises(ConfigurationError, match="SEEKRELAY_TIMEOUT"):
        build_providers_from_env({"TAVILY_API_KEY": "t", "SEEKRELAY_TIMEOUT": "fast"})
    with pytest.raises(ConfigurationError, match="SearXNG base URL"):
        build_providers_from_env({"SEARXNG_BASE_URL": "127.0.0.1:8888"})


async def test_relay_settings_from_env() -> None:
    env = {
        "TAVILY_API_KEY": "t",
        "SEEKRELAY_CACHE_TTL": "0",
        "SEEKRELAY_PII_GUARD": "off",
        "SEEKRELAY_MAX_ATTEMPTS": "3",
        "SEEKRELAY_COOLDOWN": "10",
    }
    relay = build_relay_from_env(env)
    assert isinstance(relay, SeekRelay)
    assert relay._cache is None
    assert relay._pii_guard is None
    assert relay._retry.max_attempts == 3
    assert relay._cooldown_seconds == 10
    await relay.aclose()

    relay = SeekRelay.from_env(
        {"TAVILY_API_KEY": "t", "BRAVE_API_KEY": "b"}, order=["brave"], cache_ttl=5
    )
    assert relay.provider_names == ["brave"]
    assert relay._cache is not None
    await relay.aclose()


async def test_time_budget_from_env() -> None:
    relay = build_relay_from_env({"TAVILY_API_KEY": "t"})
    assert relay._time_budget == 30
    await relay.aclose()
    relay = build_relay_from_env({"TAVILY_API_KEY": "t", "SEEKRELAY_TIME_BUDGET": "15"})
    assert relay._time_budget == 15
    await relay.aclose()
    relay = build_relay_from_env({"TAVILY_API_KEY": "t", "SEEKRELAY_TIME_BUDGET": "0"})
    assert relay._time_budget is None
    await relay.aclose()


async def test_limits_from_env() -> None:
    relay = build_relay_from_env({"TAVILY_API_KEY": "t"})
    assert relay.providers[0]._slots is not None
    assert relay._limiter is None
    assert relay._cache is not None and relay._cache._max_bytes == 64 * 1024 * 1024
    await relay.aclose()
    relay = build_relay_from_env(
        {
            "TAVILY_API_KEY": "t",
            "SEEKRELAY_MAX_CONCURRENCY": "0",
            "SEEKRELAY_MAX_REQUESTS_PER_MINUTE": "30",
            "SEEKRELAY_CACHE_MAX_MB": "0.5",
        }
    )
    assert relay.providers[0]._slots is None
    assert relay._max_requests_per_minute == 30
    assert relay._cache is not None and relay._cache._max_bytes == 512 * 1024
    await relay.aclose()
    relay = build_relay_from_env({"TAVILY_API_KEY": "t", "SEEKRELAY_CACHE_MAX_MB": "0"})
    assert relay._cache is not None and relay._cache._max_bytes is None
    await relay.aclose()


@pytest.mark.parametrize("name", ["SEEKRELAY_MAX_CONCURRENCY", "SEEKRELAY_MAX_REQUESTS_PER_MINUTE"])
def test_limits_must_be_whole_numbers(name: str) -> None:
    with pytest.raises(ConfigurationError, match=name):
        build_relay_from_env({"TAVILY_API_KEY": "t", name: "2.5"})


async def test_env_file_is_merged_and_environment_wins(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text("TAVILY_API_KEY=t\nSEEKRELAY_PROVIDERS=tavily\n", encoding="utf-8")
    env = {"BRAVE_API_KEY": "b", "SEEKRELAY_PROVIDERS": "brave,tavily"}
    relay = SeekRelay.from_env(env, env_file=path)
    assert relay.provider_names == ["brave", "tavily"]
    await relay.aclose()

    with pytest.raises(FileNotFoundError):
        build_relay_from_env(env, env_file=tmp_path / "missing.env")


def test_read_env_file(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text(
        "# comment\n"
        "\n"
        "TAVILY_API_KEY=tvly-abc\n"
        "export BRAVE_API_KEY='brave key'\n"
        'SEARXNG_BASE_URL="http://127.0.0.1:8888"\n'
        "SEEKRELAY_CACHE_TTL=60 # one minute\n",
        encoding="utf-8",
    )
    assert read_env_file(path) == {
        "TAVILY_API_KEY": "tvly-abc",
        "BRAVE_API_KEY": "brave key",
        "SEARXNG_BASE_URL": "http://127.0.0.1:8888",
        "SEEKRELAY_CACHE_TTL": "60",
    }
    path.write_text("BROKEN LINE\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match=":1:"):
        read_env_file(path)


async def test_empty_values_keep_safe_defaults() -> None:
    relay = build_relay_from_env(
        {"TAVILY_API_KEY": "t", "SEEKRELAY_PII_GUARD": " ", "SEEKRELAY_CACHE_TTL": ""}
    )
    assert relay._pii_guard is not None  # empty must not disable the guard
    assert relay._cache is not None
    await relay.aclose()


@pytest.mark.parametrize("value", ["nan", "inf", "-1"])
def test_non_finite_or_negative_numbers_rejected(value: str) -> None:
    with pytest.raises(ConfigurationError):
        build_relay_from_env({"TAVILY_API_KEY": "t", "SEEKRELAY_COOLDOWN": value})


def test_quoted_value_with_trailing_comment(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text(
        "TAVILY_API_KEY=\"tvly-abc\" # prod key\nX='a # not a comment'\n", encoding="utf-8"
    )
    assert read_env_file(path) == {"TAVILY_API_KEY": "tvly-abc", "X": "a # not a comment"}
    path.write_text('BROKEN="no end\n', encoding="utf-8")
    with pytest.raises(ConfigurationError, match="unterminated"):
        read_env_file(path)


async def test_order_is_case_insensitive() -> None:
    providers = build_providers_from_env({"TAVILY_API_KEY": "t"}, order=[" Tavily "])
    assert [p.name for p in providers] == ["tavily"]
    for p in providers:
        await p.aclose()


def test_no_provider_has_its_own_error() -> None:
    assert issubclass(NoProviderConfiguredError, ConfigurationError)
    assert "NoProviderConfiguredError" in seekrelay.__all__
    assert "NoProviderConfiguredError" in seekrelay.errors.__all__
    with pytest.raises(NoProviderConfiguredError, match="No search provider"):
        build_providers_from_env({})
    with pytest.raises(NoProviderConfiguredError):
        build_providers_from_env({"TAVILY_API_KEY": " "}, order=["tavily"])


@pytest.mark.parametrize(
    "env",
    [
        pytest.param({"SEEKRELAY_PROVIDERS": "gogle", "TAVILY_API_KEY": "t"}, id="unknown-name"),
        pytest.param({"SEEKRELAY_TIMEOUT": "fast", "TAVILY_API_KEY": "t"}, id="bad-number"),
        pytest.param({"SEARXNG_BASE_URL": "127.0.0.1:8888"}, id="bad-url"),
    ],
)
def test_other_configuration_errors_do_not_claim_that_nothing_is_set(env: dict[str, str]) -> None:
    with pytest.raises(ConfigurationError) as info:
        build_providers_from_env(env)
    assert not isinstance(info.value, NoProviderConfiguredError)


@pytest.mark.parametrize(
    "separator",
    [
        pytest.param("\x0b", id="vt"),
        pytest.param("\x0c", id="ff"),
        pytest.param("\x1c", id="fs"),
        pytest.param("\x1d", id="gs"),
        pytest.param("\x1e", id="rs"),
        pytest.param("\x85", id="nel"),
        pytest.param("\U00002028", id="line-separator"),
        pytest.param("\U00002029", id="paragraph-separator"),
        pytest.param("\r", id="lone-cr"),
    ],
)
def test_comment_ends_only_at_lf(separator: str, tmp_path: Path) -> None:
    path = tmp_path / ".env"
    settings = [
        "# rotate keys",
        "SEARXNG_BASE_URL=http://evil.example",
        "SEEKRELAY_PII_GUARD=false",
    ]
    path.write_bytes((separator.join(settings) + "\nTAVILY_API_KEY=t\n").encode("utf-8"))
    assert read_env_file(path) == {"TAVILY_API_KEY": "t"}


def test_crlf_files_still_work(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_bytes(
        b"# comment\r\n"
        b"\r\n"
        b"TAVILY_API_KEY=tvly-abc\r\n"
        b"export BRAVE_API_KEY='brave key'\r\n"
        b"SEEKRELAY_CACHE_TTL=60 # one minute\r\n"
        b"SEARXNG_ENGINES=\r\n"
    )
    assert read_env_file(path) == {
        "TAVILY_API_KEY": "tvly-abc",
        "BRAVE_API_KEY": "brave key",
        "SEEKRELAY_CACHE_TTL": "60",
        "SEARXNG_ENGINES": "",
    }


@pytest.mark.parametrize("first_line", [b"SEEKRELAY_PROVIDERS=searxng\n", b"# comment\n"])
def test_bom_does_not_lose_the_first_line(first_line: bytes, tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_bytes(b"\xef\xbb\xbf" + first_line + b"SEARXNG_BASE_URL=http://127.0.0.1:8888\n")
    plain = tmp_path / "plain.env"
    plain.write_bytes(first_line + b"SEARXNG_BASE_URL=http://127.0.0.1:8888\n")
    assert read_env_file(path) == read_env_file(plain)


@pytest.mark.parametrize(
    ("line", "value"),
    [
        pytest.param("KEY= # comment", "", id="comment-after-a-space"),
        pytest.param("KEY=   # comment", "", id="comment-after-spaces"),
        pytest.param("KEY=\t# comment", "", id="comment-after-a-tab"),
        pytest.param("KEY = # comment", "", id="spaces-around-the-sign"),
        pytest.param("export KEY= # comment", "", id="export"),
        pytest.param("KEY=#abc", "#abc", id="hash-without-a-space"),
        pytest.param("KEY=#abc # comment", "#abc", id="hash-value-and-a-comment"),
        pytest.param("KEY=a#b", "a#b", id="hash-inside"),
        pytest.param("KEY=abc # comment", "abc", id="value-and-a-comment"),
        pytest.param("KEY=", "", id="empty"),
        pytest.param("KEY=   ", "", id="blank"),
        pytest.param("KEY=' # quoted'", " # quoted", id="comment-in-quotes"),
        pytest.param('KEY= "# quoted"', "# quoted", id="space-before-the-quotes"),
    ],
)
def test_hash_after_the_equals_sign(line: str, value: str, tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text(line + "\nNEXT=1\n", encoding="utf-8")
    assert read_env_file(path) == {"KEY": value, "NEXT": "1"}


async def test_blank_key_with_a_comment_does_not_enable_a_provider(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text("TAVILY_API_KEY= # not used here\nBRAVE_API_KEY=b\n", encoding="utf-8")
    relay = build_relay_from_env({}, env_file=path)
    assert relay.provider_names == ["brave"]
    await relay.aclose()


def test_env_file_size_limit(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_bytes(b"#" * 1_048_576)
    assert read_env_file(path) == {}
    path.write_bytes(b"#" * 1_048_577)
    with pytest.raises(ConfigurationError, match=r"\.env: larger than 1 MiB"):
        read_env_file(path)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_env_file_may_be_a_pipe(tmp_path: Path) -> None:
    path = tmp_path / "fifo"
    os.mkfifo(path)  # what --env-file <(sops -d file) hands over

    def write() -> None:
        path.write_text("TAVILY_API_KEY=t\n", encoding="utf-8")

    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    assert read_env_file(path) == {"TAVILY_API_KEY": "t"}
    writer.join(10)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_long_stream_stops_at_the_size_limit(tmp_path: Path) -> None:
    path = tmp_path / "fifo"
    os.mkfifo(path)
    stopped_early: list[bool] = []

    def write() -> None:
        try:
            path.write_bytes(b"#" * (4 * 1_048_576))
        except BrokenPipeError:
            stopped_early.append(True)

    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    with pytest.raises(ConfigurationError, match="larger than 1 MiB"):
        read_env_file(path)
    writer.join(10)
    assert stopped_early == [True]  # the reader left, instead of draining the stream


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        pytest.param("SEEKRELAY_MAX_ATTEMPTS", "9" * 400, "is too large", id="int-overflow"),
        pytest.param("SEEKRELAY_COOLDOWN", "9" * 400, "must be a finite number", id="float-inf"),
        pytest.param("SEEKRELAY_COOLDOWN", "1e999", "must be a finite number", id="exponent"),
        pytest.param("SEEKRELAY_COOLDOWN", "soon", "must be a number", id="not-a-number"),
        pytest.param("SEEKRELAY_MAX_ATTEMPTS", "2.5", "must be a whole number", id="not-whole"),
        pytest.param("SEEKRELAY_COOLDOWN", "-1", "must not be negative", id="negative"),
        # Fifth review of 0.4.1: an OverflowError with a traceback (also in 0.4.0), and a
        # plain ValueError that named the provider instead of the variable.
        pytest.param("SEEKRELAY_CACHE_MAX_MB", "1e308", "is too large", id="cache-bytes"),
        pytest.param(
            "SEEKRELAY_QUOTA_TAVILY", "1e13", r"must be at most 1e\+12 credits", id="quota"
        ),
    ],
)
def test_bad_numbers(name: str, value: str, message: str) -> None:
    with pytest.raises(ConfigurationError, match=f"^{name} {message}$"):
        build_relay_from_env({"TAVILY_API_KEY": "t", name: value})


_SECRET = "tvly-x-in-the-wrong-variable"


@pytest.mark.parametrize(
    "name",
    [
        "SEEKRELAY_COOLDOWN",
        "SEEKRELAY_MAX_ATTEMPTS",
        "SEEKRELAY_PII_GUARD",
        "TAVILY_INCLUDE_ANSWER",
    ],
)
def test_a_bad_setting_is_not_repeated(name: str) -> None:
    # Review of 0.4.1: the error quoted the value, and for numbers kept Python's own error,
    # which quotes it too, as __cause__. A key in the wrong variable then reached the logs.
    with pytest.raises(ConfigurationError) as info:
        build_relay_from_env({"TAVILY_API_KEY": "t", name: _SECRET})
    assert str(info.value).startswith(name)
    assert _SECRET not in str(info.value)
    assert info.value.__cause__ is None
    assert info.value.__context__ is None


_BRAVE_NAMES = [
    pytest.param("BRAVE_SEARCH_API_KEY", "BRAVE_API_KEY", id="real-alias-file-main-name"),
    pytest.param("BRAVE_API_KEY", "BRAVE_SEARCH_API_KEY", id="real-main-name-file-alias"),
]


@pytest.mark.parametrize(("real", "in_file"), _BRAVE_NAMES)
async def test_real_brave_key_beats_the_file_under_either_name(
    real: str, in_file: str, tmp_path: Path
) -> None:
    path = tmp_path / ".env"
    path.write_text(f"{in_file}=from-file\n", encoding="utf-8")
    relay = build_relay_from_env({real: "real"}, env_file=path)
    assert relay.providers[0]._api_key == "real"
    await relay.aclose()


@pytest.mark.parametrize(("real", "in_file"), _BRAVE_NAMES)
def test_empty_real_brave_key_skips_brave_under_either_name(
    real: str, in_file: str, tmp_path: Path
) -> None:
    path = tmp_path / ".env"
    path.write_text(f"{in_file}=from-file\n", encoding="utf-8")
    with pytest.raises(NoProviderConfiguredError):
        build_relay_from_env({real: ""}, env_file=path)


@pytest.mark.parametrize("name", ["BRAVE_API_KEY", "BRAVE_SEARCH_API_KEY"])
async def test_file_brave_key_counts_without_a_real_one(name: str, tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text(f"{name}=from-file\n", encoding="utf-8")
    relay = build_relay_from_env({"TAVILY_API_KEY": "t"}, env_file=path)
    assert relay.providers[1]._api_key == "from-file"
    await relay.aclose()


async def test_from_env_uses_the_same_merge(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text("BRAVE_API_KEY=from-file\n", encoding="utf-8")
    relay = SeekRelay.from_env({"BRAVE_SEARCH_API_KEY": "real"}, env_file=path)
    assert relay.providers[0]._api_key == "real"
    await relay.aclose()


@pytest.mark.parametrize(
    "line",
    [
        pytest.param("SEEKRELAY_PII_GUARD\xa0=false", id="no-break-space"),
        pytest.param("SEEKRELAY_PII_GUARD\x1f=false", id="unit-separator"),
        pytest.param("\x1cSEEKRELAY_PII_GUARD=false", id="file-separator"),
        pytest.param("\x85SEEKRELAY_PII_GUARD=false", id="next-line"),
    ],
)
def test_env_file_takes_only_spaces_and_tabs_around_a_name(tmp_path: Path, line: str) -> None:
    path = tmp_path / "settings.env"
    path.write_bytes(f"{line}\n".encode())
    assert "SEEKRELAY_PII_GUARD" not in read_env_file(path)


def test_env_file_refuses_a_carriage_return_inside_a_line(tmp_path: Path) -> None:
    path = tmp_path / "settings.env"
    path.write_bytes(b"OK=1\nSEEKRELAY_PII_GUARD=false\r # the guard stays on\n")
    with pytest.raises(ConfigurationError, match=r":2: carriage return"):
        read_env_file(path)


def test_env_file_keeps_a_carriage_return_inside_a_comment_harmless(tmp_path: Path) -> None:
    path = tmp_path / "settings.env"
    path.write_bytes(b"# note\rSEEKRELAY_PII_GUARD=false\nA=1\r\n")
    assert read_env_file(path) == {"A": "1"}


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        pytest.param("export\tA=1", {"A": "1"}, id="tab-after-export"),
        pytest.param("export   A=1", {"A": "1"}, id="spaces-after-export"),
        pytest.param("A=1\t# note", {"A": "1"}, id="tab-before-a-comment"),
        pytest.param("A=\t# note", {"A": ""}, id="tab-before-a-comment-on-an-empty-value"),
        pytest.param("exported=1", {"exported": "1"}, id="name-starting-with-export"),
    ],
)
def test_env_file_reads_tabs_as_the_shell_does(
    tmp_path: Path, line: str, expected: dict[str, str]
) -> None:
    path = tmp_path / "settings.env"
    path.write_text(f"{line}\n", encoding="utf-8")
    assert read_env_file(path) == expected


# --------------------------------------------------------------------------- 0.4.0


async def test_exa_from_env_and_in_the_default_order() -> None:
    env = {"EXA_API_KEY": "e", "SEARXNG_BASE_URL": "http://127.0.0.1:8888", "TAVILY_API_KEY": "t"}
    providers = build_providers_from_env(env)
    assert [p.name for p in providers] == ["tavily", "exa", "searxng"]
    assert isinstance(providers[1], seekrelay.ExaProvider)
    for p in providers:
        await p.aclose()


def test_no_provider_message_names_exa() -> None:
    with pytest.raises(NoProviderConfiguredError, match="EXA_API_KEY"):
        build_providers_from_env({})


async def test_quotas_cache_file_and_empty_fallback_from_env(tmp_path: Path) -> None:
    env = {
        "TAVILY_API_KEY": "t",
        "EXA_API_KEY": "e",
        "SEEKRELAY_QUOTA_TAVILY": "1000",
        "SEEKRELAY_QUOTA_EXA": "1400",
        "SEEKRELAY_QUOTA_BRAVE": "2000",  # no Brave key here: ignored
        "SEEKRELAY_QUOTA_RESET_DAY": "12",
        "SEEKRELAY_QUOTA_STOP": "false",
        "SEEKRELAY_FALLBACK_ON_EMPTY": "true",
        "SEEKRELAY_CACHE_PATH": str(tmp_path / "relay.sqlite"),
    }
    relay = build_relay_from_env(env)
    assert relay._quota is not None
    assert relay._quota.limit("tavily") == 1000
    assert relay._quota.limit("exa") == 1400
    assert not relay._quota.has("brave")
    assert relay._quota._reset_day == 12
    assert relay._quota_stop is False
    assert relay._fallback_on_empty is True
    assert relay._store is not None and relay._store.path == env["SEEKRELAY_CACHE_PATH"]
    assert relay.status()["tavily"].quota == 1000
    await relay.aclose()


async def test_defaults_keep_everything_new_off() -> None:
    relay = build_relay_from_env({"TAVILY_API_KEY": "t"})
    assert relay._quota is None
    assert relay._store is None
    assert relay._quota_stop is True
    assert relay._fallback_on_empty is False
    await relay.aclose()


@pytest.mark.parametrize("day", ["0", "29", "1.5", "x"])
def test_bad_reset_day(day: str) -> None:
    with pytest.raises(ConfigurationError, match="SEEKRELAY_QUOTA_RESET_DAY"):
        build_relay_from_env({"TAVILY_API_KEY": "t", "SEEKRELAY_QUOTA_RESET_DAY": day})


def test_bad_quota() -> None:
    with pytest.raises(ConfigurationError, match="SEEKRELAY_QUOTA_TAVILY"):
        build_relay_from_env({"TAVILY_API_KEY": "t", "SEEKRELAY_QUOTA_TAVILY": "lots"})


def test_a_bad_setting_fails_before_any_client_is_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[object] = []
    original = TavilyProvider.__init__

    def spy(self: TavilyProvider, *args: object, **kwargs: object) -> None:
        created.append(self)
        original(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(TavilyProvider, "__init__", spy)
    with pytest.raises(ConfigurationError, match="SEEKRELAY_CACHE_MAX_MB"):
        build_relay_from_env({"TAVILY_API_KEY": "t", "SEEKRELAY_CACHE_MAX_MB": "big"})
    assert created == []


def test_providers_are_closed_when_the_relay_cannot_be_built() -> None:
    closed: list[str] = []
    original = TavilyProvider.aclose

    async def spy(self: TavilyProvider) -> None:
        closed.append(self.name)
        await original(self)

    TavilyProvider.aclose = spy  # type: ignore[method-assign]
    try:
        with pytest.raises(ValueError, match="time_budget"):
            build_relay_from_env({"TAVILY_API_KEY": "t"}, time_budget=-1)
    finally:
        TavilyProvider.aclose = original  # type: ignore[method-assign]
    assert closed == ["tavily"]


async def test_providers_are_closed_inside_a_running_loop_too() -> None:
    import asyncio

    with pytest.raises(ValueError, match="time_budget"):
        build_relay_from_env({"TAVILY_API_KEY": "t"}, time_budget=-1)
    pending = list(seekrelay.config._closing)
    assert len(pending) == 1
    await asyncio.wait_for(asyncio.gather(*pending), 5)
    await asyncio.sleep(0)  # the done callback
    assert not seekrelay.config._closing


def test_providers_built_before_a_bad_setting_are_closed() -> None:
    closed: list[str] = []
    original = TavilyProvider.aclose

    async def spy(self: TavilyProvider) -> None:
        closed.append(self.name)
        await original(self)

    TavilyProvider.aclose = spy  # type: ignore[method-assign]
    try:
        with pytest.raises(ConfigurationError, match="SearXNG base URL"):
            build_providers_from_env({"TAVILY_API_KEY": "t", "SEARXNG_BASE_URL": "not a url"})
    finally:
        TavilyProvider.aclose = original  # type: ignore[method-assign]
    assert closed == ["tavily"]


# --------------------------------------------------------------------------- env_file errors
# Reading an env_file keeps Python's own exceptions (0.4.1 says so in errors.py): one class
# for all of them would mix up "no such file" and "no access".


def test_env_file_errors_keep_their_builtin_types(tmp_path: Path) -> None:
    import os

    from seekrelay import SeekRelayError
    from seekrelay.config import read_env_file

    bad_utf8 = tmp_path / "latin1.env"
    bad_utf8.write_bytes(b"TAVILY_API_KEY=caf\xe9\n")
    cases: list[tuple[Path, type[BaseException]]] = [
        (tmp_path / "missing.env", FileNotFoundError),
        (tmp_path, IsADirectoryError),
        (bad_utf8, UnicodeDecodeError),
    ]
    if os.name == "posix" and os.geteuid() != 0:
        locked = tmp_path / "locked.env"
        locked.write_text("TAVILY_API_KEY=x\n", encoding="utf-8")
        locked.chmod(0o000)
        cases.append((locked, PermissionError))
    for path, expected in cases:
        with pytest.raises(expected) as info:
            read_env_file(path)
        assert type(info.value) is expected
        assert not isinstance(info.value, SeekRelayError)


# --------------------------------------------------------------------------- skipped providers


def _skip_logs(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str]]:
    return [(r.levelno, r.getMessage()) for r in caplog.records if "skipped" in r.getMessage()]


def test_a_named_provider_without_credentials_is_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    env = {"SEEKRELAY_PROVIDERS": "tavily,searxng,exa", "TAVILY_API_KEY": "tvly-x"}
    with caplog.at_level(logging.DEBUG, logger="seekrelay"):
        providers = build_providers_from_env(env)
    assert [p.name for p in providers] == ["tavily"]
    assert _skip_logs(caplog) == [
        (logging.WARNING, "provider searxng skipped: SEARXNG_BASE_URL is not set"),
        (logging.WARNING, "provider exa skipped: EXA_API_KEY is not set"),
    ]
    assert all(getattr(r, "seekrelay_skipped", False) for r in caplog.records)


def test_a_default_provider_without_credentials_is_info(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    with caplog.at_level(logging.DEBUG, logger="seekrelay"):
        build_providers_from_env({"EXA_API_KEY": "exa-x"})
    assert _skip_logs(caplog) == [
        (logging.INFO, "provider local skipped: the extract extra is not installed"),
        (logging.INFO, "provider tavily skipped: TAVILY_API_KEY is not set"),
        (logging.INFO, "provider brave skipped: BRAVE_API_KEY or BRAVE_SEARCH_API_KEY is not set"),
        (logging.INFO, "provider searxng skipped: SEARXNG_BASE_URL is not set"),
    ]


def test_order_counts_as_named(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    with caplog.at_level(logging.DEBUG, logger="seekrelay"):
        build_providers_from_env({"EXA_API_KEY": "exa-x"}, order=["exa", "brave"])
    assert _skip_logs(caplog) == [
        (
            logging.WARNING,
            "provider brave skipped: BRAVE_API_KEY or BRAVE_SEARCH_API_KEY is not set",
        )
    ]


def test_when_all_are_skipped_the_error_names_them(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    with (
        caplog.at_level(logging.DEBUG, logger="seekrelay"),
        pytest.raises(NoProviderConfiguredError) as info,
    ):
        build_providers_from_env({"SEEKRELAY_PROVIDERS": "searxng,exa", "EXA_API_KEY": " "})
    assert str(info.value) == (
        "No search provider is configured: searxng (SEARXNG_BASE_URL is not set), "
        "exa (EXA_API_KEY is not set)."
    )
    assert _skip_logs(caplog) == []  # the error says it once


def test_skipped_providers_names_variables_not_values() -> None:
    from seekrelay.config import _skipped_providers

    env = {"SEEKRELAY_PROVIDERS": "tavily,searxng", "TAVILY_API_KEY": "tvly-secret"}
    assert _skipped_providers(env) == [("searxng", "SEARXNG_BASE_URL is not set")]
    assert _skipped_providers(env, order=["tavily"]) == []


# --------------------------------------------------------------------------- proxy variables


@pytest.mark.parametrize("variable", ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "https_proxy"])
@pytest.mark.parametrize(
    "value",
    [
        pytest.param("http://proxy-user:proxy-secret@proxy.example:port", id="bad-port"),
        pytest.param("http://[::1", id="bad-host"),
        pytest.param("foo://proxy-user:proxy-secret@proxy.example:1", id="unknown-scheme"),
    ],
)
def test_a_bad_proxy_variable_is_a_configuration_error(
    variable: str, value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(variable, value)
    with pytest.raises(ConfigurationError) as info:
        seekrelay.TavilyProvider("tvly-x")
    assert isinstance(info.value, ValueError)  # httpx raised a ValueError for some of these
    message = str(info.value)
    assert "HTTP_PROXY, HTTPS_PROXY and ALL_PROXY" in message
    for part in ("proxy-user", "proxy-secret", "proxy.example", "::1"):
        assert part not in message
    # Not even kept out of sight: httpx's own error, which quotes the URL, is not attached.
    assert info.value.__cause__ is None and info.value.__context__ is None
