from __future__ import annotations

import argparse

import pytest

from seekrelay.cli import _link_mode, main


@pytest.mark.parametrize("value", ["rewrite", "text", "keep"])
def test_link_mode_accepts(value: str) -> None:
    assert _link_mode(value) == value


def test_link_mode_refuses_without_quoting() -> None:
    with pytest.raises(argparse.ArgumentTypeError) as info:
        _link_mode("secretvalue")
    assert "secretvalue" not in str(info.value)


def test_bad_link_mode_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as info:
        main(["search", "q", "--format", "llm", "--llm-links", "secretvalue"])
    assert info.value.code == 2
    assert "secretvalue" not in capsys.readouterr().err


@pytest.mark.parametrize("command", ["search", "extract"])
def test_help_lists_the_flags(command: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main([command, "--help"])
    out = capsys.readouterr().out
    assert "--llm-images" in out and "--llm-links" in out
