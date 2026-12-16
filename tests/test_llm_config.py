from __future__ import annotations

import pytest

from seekrelay import ConfigurationError
from seekrelay.config import build_relay_from_env


async def test_llm_options_default() -> None:
    relay = build_relay_from_env({"TAVILY_API_KEY": "t"})
    assert relay._llm_options.images is False
    assert relay._llm_options.links == "rewrite"
    await relay.aclose()


async def test_llm_options_from_env() -> None:
    env = {"TAVILY_API_KEY": "t", "SEEKRELAY_LLM_IMAGES": "true", "SEEKRELAY_LLM_LINKS": " Text "}
    relay = build_relay_from_env(env)
    assert relay._llm_options.images is True
    assert relay._llm_options.links == "text"
    await relay.aclose()


@pytest.mark.parametrize("value", ["bogus", "none", "17", "linkz"])
def test_bad_llm_links(value: str) -> None:
    with pytest.raises(ConfigurationError) as info:
        build_relay_from_env({"TAVILY_API_KEY": "t", "SEEKRELAY_LLM_LINKS": value})
    assert "SEEKRELAY_LLM_LINKS" in str(info.value)
    assert value not in str(info.value)
