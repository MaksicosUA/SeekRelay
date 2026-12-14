"""Per-URL fallback in ``extract``: which failures go on, and how the answers are merged."""

from __future__ import annotations

from collections.abc import Collection, Sequence

import pytest

from seekrelay import SeekRelay
from seekrelay._fallback import (
    DEFAULT_FALLBACK_REASONS,
    check_fallback_reasons,
    may_forward,
)
from seekrelay.config import _fallback_reasons
from seekrelay.errors import (
    AllProvidersFailedError,
    ConfigurationError,
    InvalidRequestError,
    ProviderUnavailableError,
    QuotaExceededError,
)
from seekrelay.events import RelayEvent
from seekrelay.models import ExtractedPage, ExtractResponse, FailedExtraction
from seekrelay.providers import TavilyProvider

from .conftest import FakeProvider

# --- which reasons --------------------------------------------------------------------------


def test_the_default_list_is_the_one_the_owner_chose() -> None:
    assert {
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
    } == DEFAULT_FALLBACK_REASONS


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("http_401", True),
        ("http_403", True),
        ("http_429", True),
        ("http_500", True),
        ("http_503", True),
        ("http_599", True),
        ("timeout", True),
        ("interstitial", True),
        ("too_large", True),
        ("http_404", False),
        ("http_410", False),
        ("http_451", False),
        ("tls_error", False),
        ("network_error", False),
        ("too_many_redirects", False),
        ("blocked_address", False),
        ("blocked_url", False),
        ("blocked_port", False),
        ("robots_disallowed", False),
        ("robots_unreachable", False),
        ("Validation Error", False),  # Tavily's own text
        ("", False),
    ],
)
def test_default_decisions(reason: str, expected: bool) -> None:
    assert may_forward(reason, DEFAULT_FALLBACK_REASONS) is expected


def test_blocked_and_robots_are_never_forwarded_even_when_listed() -> None:
    allowed = frozenset({"blocked_address", "robots_disallowed", "http_4xx"})
    assert not may_forward("blocked_address", allowed)
    assert not may_forward("robots_disallowed", allowed)
    assert may_forward("http_404", allowed)


def test_groups_cover_their_statuses_only() -> None:
    assert may_forward("http_418", frozenset({"http_4xx"}))
    assert not may_forward("http_502", frozenset({"http_4xx"}))
    assert not may_forward("http_302", frozenset({"http_5xx"}))


def test_check_accepts_known_codes_and_statuses() -> None:
    reasons = ["tls_error", "network_error", "http_451", "http_4xx", "http_5xx", "empty"]
    assert check_fallback_reasons(reasons) == frozenset(reasons)


@pytest.mark.parametrize(
    "reason",
    ["blocked_address", "blocked_url", "blocked_port", "robots_disallowed", "robots_whatever"],
)
def test_check_refuses_never_forwarded_codes(reason: str) -> None:
    with pytest.raises(ValueError, match="never sent"):
        check_fallback_reasons([reason])


@pytest.mark.parametrize("reason", ["timeouts", "http_200", "http_600", "http_40", "HTTP_403", ""])
def test_check_refuses_unknown_codes_without_quoting_them(reason: str) -> None:
    with pytest.raises(ValueError, match="unknown fallback reason") as info:
        check_fallback_reasons([reason])
    if reason:
        assert reason not in str(info.value)


def test_check_refuses_what_is_not_a_string() -> None:
    with pytest.raises(ValueError, match="strings"):
        check_fallback_reasons([403])  # type: ignore[list-item]


def test_tavily_never_hands_a_url_on() -> None:
    tavily = TavilyProvider(api_key="tvly-x")
    assert not tavily.forwards(FailedExtraction("https://a.com/", "http_403"))


# --- configuration --------------------------------------------------------------------------


@pytest.mark.parametrize("value", [None, "", " , "])
def test_unset_setting_means_the_default_list(value: str | None) -> None:
    env = {} if value is None else {"SEEKRELAY_EXTRACT_FALLBACK": value}
    assert _fallback_reasons(env) == DEFAULT_FALLBACK_REASONS


@pytest.mark.parametrize("value", ["none", "NONE", "off", "false", "0", "no"])
def test_the_setting_turns_fallback_off(value: str) -> None:
    assert _fallback_reasons({"SEEKRELAY_EXTRACT_FALLBACK": value}) == frozenset()


def test_the_setting_replaces_the_list() -> None:
    env = {"SEEKRELAY_EXTRACT_FALLBACK": " http_403 , timeout,HTTP_5XX"}
    assert _fallback_reasons(env) == {"http_403", "timeout", "http_5xx"}


def test_default_in_the_setting_extends_the_list() -> None:
    env = {"SEEKRELAY_EXTRACT_FALLBACK": "default,tls_error,network_error"}
    assert _fallback_reasons(env) == DEFAULT_FALLBACK_REASONS | {"tls_error", "network_error"}


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("blocked_address", "never sent"),
        ("default,robots_disallowed", "never sent"),
        ("tvly-secret-key", "unknown fallback reason"),
        ("none,http_403", "cannot be combined"),
    ],
)
def test_a_bad_setting_names_the_variable_not_the_value(value: str, message: str) -> None:
    with pytest.raises(ConfigurationError, match=message) as info:
        _fallback_reasons({"SEEKRELAY_EXTRACT_FALLBACK": value})
    assert "SEEKRELAY_EXTRACT_FALLBACK" in str(info.value)
    assert "tvly-secret-key" not in str(info.value)
    assert info.value.__context__ is None


# --- the relay ------------------------------------------------------------------------------


class Scripted(FakeProvider):
    """An extract provider with a scripted outcome per URL: ``"ok"`` or a failure code."""

    def __init__(
        self,
        name: str,
        outcomes: dict[str, str],
        *errors: Exception,
        forward: Collection[str] = (),
        price: float = 0.0,
    ) -> None:
        super().__init__(name, *(errors or ([],)), extract=True)
        self._per_url = outcomes
        self._forward = frozenset(forward)
        self._price = price
        self.sent: list[list[str]] = []

    async def extract(
        self, urls: Sequence[str], *, advanced: bool = False, format: str = "markdown"
    ) -> ExtractResponse:
        self.sent.append(list(urls))
        outcome = self._next()
        if isinstance(outcome, Exception):
            raise outcome
        pages: list[ExtractedPage] = []
        failed: list[FailedExtraction] = []
        for url in urls:
            result = self._per_url.get(url, "ok")
            if result == "ok":
                pages.append(
                    ExtractedPage(url=url, content=f"{self.name}: {url}", provider=self.name)
                )
            else:
                failed.append(FailedExtraction(url=url, error=result))
        # Pages first, failures after, as a provider may answer: the relay restores the order.
        return ExtractResponse(provider=self.name, pages=pages[::-1], failed=failed)

    def forwards(self, failure: FailedExtraction) -> bool:
        return may_forward(failure.error, self._forward)

    def extract_credits(self, response: ExtractResponse, *, advanced: bool = False) -> float:
        return self._price * len(response.pages)


A, B, C, D, E = (f"https://site{i}.example/page" for i in range(5))


def relay_of(*providers: FakeProvider, events: list[RelayEvent] | None = None) -> SeekRelay:
    handler = events.append if events is not None else None
    return SeekRelay(list(providers), cache_ttl=None, on_event=handler)


async def test_only_forwardable_failures_go_to_the_next_provider() -> None:
    local = Scripted(
        "local",
        {A: "http_403", B: "blocked_address", C: "http_404", E: "http_503"},
        forward=DEFAULT_FALLBACK_REASONS,
    )
    tavily = Scripted("tavily", {}, price=0.2)
    events: list[RelayEvent] = []
    relay = relay_of(local, tavily, events=events)

    response = await relay.extract([A, B, C, D, E])

    assert tavily.sent == [[A, E]]
    assert [(p.url, p.provider) for p in response.pages] == [
        (A, "tavily"),
        (D, "local"),
        (E, "tavily"),
    ]
    assert [(f.url, f.error) for f in response.failed] == [(B, "blocked_address"), (C, "http_404")]
    assert response.provider == "local"
    assert response.providers == ("local", "tavily")
    assert response.attempts == ()
    stats = relay.stats()
    assert stats.providers["tavily"].credits_used == pytest.approx(0.4)  # two pages, not five
    assert stats.providers["local"].credits_used == 0
    served = [(e.provider, e.results, e.failed) for e in events if e.kind == "served"]
    assert served == [("local", 1, 4), ("tavily", 2, 0)]
    assert [e.provider for e in events if e.kind == "fallback"] == ["tavily"]
    assert "backup provider" in response.to_llm_context()
    await relay.aclose()


async def test_nothing_goes_on_when_nothing_may() -> None:
    local = Scripted("local", {A: "http_404", B: "blocked_port"}, forward=DEFAULT_FALLBACK_REASONS)
    tavily = Scripted("tavily", {})
    relay = relay_of(local, tavily)
    response = await relay.extract([A, B, C])
    assert tavily.sent == []
    assert response.providers == ("local",)
    assert [f.error for f in response.failed] == ["http_404", "blocked_port"]
    assert "backup provider" not in response.to_llm_context()
    await relay.aclose()


async def test_a_provider_that_forwards_nothing_keeps_its_failures() -> None:
    local = Scripted("local", {A: "http_403"}, forward=())
    tavily = Scripted("tavily", {})
    response = await relay_of(local, tavily).extract([A, B])
    assert tavily.sent == []
    assert [(f.url, f.error) for f in response.failed] == [(A, "http_403")]


async def test_when_only_the_backup_returns_pages_it_is_the_provider() -> None:
    local = Scripted("local", {A: "http_403", B: "timeout"}, forward=DEFAULT_FALLBACK_REASONS)
    tavily = Scripted("tavily", {})
    response = await relay_of(local, tavily).extract([A, B])
    assert response.provider == "tavily"
    assert response.providers == ("tavily",)
    assert response.failed == []


async def test_a_failure_of_the_backup_replaces_the_first_one() -> None:
    local = Scripted("local", {A: "http_403", B: "http_403"}, forward=DEFAULT_FALLBACK_REASONS)
    tavily = Scripted("tavily", {A: "Validation Error"})
    response = await relay_of(local, tavily).extract([A, B])
    assert [(f.url, f.error) for f in response.failed] == [(A, "Validation Error")]
    assert [p.url for p in response.pages] == [B]


async def test_a_url_the_backup_leaves_out_keeps_its_first_failure() -> None:
    local = Scripted("local", {A: "http_403", B: "http_403"}, forward=DEFAULT_FALLBACK_REASONS)
    tavily = Scripted("tavily", {})

    async def drop_a(urls: Sequence[str], **options: object) -> ExtractResponse:
        page = ExtractedPage(url=B, content="b", provider="tavily")
        return ExtractResponse(provider="tavily", pages=[page])

    tavily.extract = drop_a  # type: ignore[method-assign]
    response = await relay_of(local, tavily).extract([A, B])
    assert [(f.url, f.error) for f in response.failed] == [(A, "http_403")]


async def test_when_the_backup_fails_as_a_whole_the_first_pages_still_come_back() -> None:
    local = Scripted("local", {A: "http_403"}, forward=DEFAULT_FALLBACK_REASONS)
    tavily = Scripted("tavily", {}, ProviderUnavailableError("tavily", "down"))
    response = await relay_of(local, tavily).extract([A, B])
    assert [p.url for p in response.pages] == [B]
    assert [(f.url, f.error) for f in response.failed] == [(A, "http_403")]
    assert [a.provider for a in response.attempts] == ["tavily"]
    assert response.providers == ("local",)


async def test_when_the_backup_refuses_the_urls_the_first_pages_still_come_back() -> None:
    # InvalidRequestError does not fall back on its own; after pages came back it must not
    # throw them away either.
    local = Scripted("local", {A: "http_403"}, forward=DEFAULT_FALLBACK_REASONS)
    third = Scripted("third", {})
    tavily = Scripted("tavily", {}, InvalidRequestError("tavily", "refused"))
    response = await relay_of(local, tavily, third).extract([A, B])
    assert [p.url for p in response.pages] == [B]
    assert [a.error for a in response.attempts] == ["InvalidRequestError"]
    assert third.sent == []  # a refusal is not handed on to yet another provider


async def test_a_refusal_before_any_answer_still_raises() -> None:
    first = Scripted("first", {}, InvalidRequestError("first", "refused"))
    second = Scripted("second", {})
    with pytest.raises(InvalidRequestError):
        await relay_of(first, second).extract([A])
    assert second.sent == []


async def test_a_backup_in_cooldown_leaves_the_failures_as_they_were() -> None:
    local = Scripted("local", {A: "http_403"}, forward=DEFAULT_FALLBACK_REASONS)
    tavily = Scripted("tavily", {}, QuotaExceededError("tavily", "used up"), [])  # type: ignore[arg-type]
    relay = relay_of(local, tavily)
    first = await relay.extract([A])  # tavily: quota error, goes into cooldown
    assert [a.error for a in first.attempts] == ["QuotaExceededError"]
    second = await relay.extract([A])
    assert [a.error for a in second.attempts] == ["Cooldown"]
    assert [(f.url, f.error) for f in second.failed] == [(A, "http_403")]
    assert len(tavily.sent) == 1


async def test_when_the_first_provider_fails_as_a_whole_the_next_gets_every_url() -> None:
    local = Scripted("local", {}, ProviderUnavailableError("local", "bug"))
    tavily = Scripted("tavily", {})
    response = await relay_of(local, tavily).extract([A, B])
    assert tavily.sent == [[A, B]]
    assert response.provider == "tavily"
    assert [a.provider for a in response.attempts] == ["local"]


async def test_every_provider_failing_as_a_whole_still_raises() -> None:
    local = Scripted("local", {}, ProviderUnavailableError("local", "bug"))
    tavily = Scripted("tavily", {}, ProviderUnavailableError("tavily", "down"))
    with pytest.raises(AllProvidersFailedError):
        await relay_of(local, tavily).extract([A])


async def test_a_url_goes_on_through_a_chain_of_providers() -> None:
    first = Scripted("first", {A: "http_403", B: "http_403"}, forward={"http_403"})
    second = Scripted("second", {A: "http_403"}, forward={"http_403"})
    third = Scripted("third", {})
    response = await relay_of(first, second, third).extract([A, B, C])
    assert (second.sent, third.sent) == ([[A, B]], [[A]])
    assert [(p.url, p.provider) for p in response.pages] == [
        (A, "third"),
        (B, "second"),
        (C, "first"),
    ]
    assert response.providers == ("first", "second", "third")
