from __future__ import annotations

import time

import pytest

from seekrelay import ExtractedPage, ExtractResponse, LLMOptions, SearchQuery, SearchResponse
from seekrelay.models import SearchResult, _rewrite_markdown


def page_body(content: str, **options: object) -> str:
    response = ExtractResponse(
        provider="local",
        pages=[ExtractedPage(url="https://x.example/", content=content, provider="local")],
    )
    out = response.to_llm_context(**options)  # type: ignore[arg-type]
    return out.split('<page url="https://x.example/">\n', 1)[1].rsplit("\n</page>", 1)[0]


WIKI = "https://en.wikipedia.org/wiki/River_(disambiguation)"
CYR = "\u043a\u0438\u0440"
CYR_URL = (
    "https://\u043f\u0440\u0438\u043a\u043b\u0430\u0434.\u0443\u043a\u0440/\u0448\u043b\u044f\u0445"
)
PUNY = "https://xn--80aikifvh.xn--j1amh/%D1%88%D0%BB%D1%8F%D1%85"
REF = "[ref]: https://e.vil/x\n![a][ref] [t][ref]"
REF_OUT = "[ref] : https://e.vil/x\n! [a][ref] [t][ref]"

# (id, input, expected with defaults, expected with links="text")
CASES = [
    (
        "wrapped",
        f"See [River (disambiguation)](<{WIKI}>) ok",
        f"See River (disambiguation) ({WIKI}) ok",
        "See River (disambiguation) ok",
    ),
    (
        "parens",
        "Bare [Wiki](https://en.wikipedia.org/wiki/River_(x)) ok",
        "Bare Wiki (https://en.wikipedia.org/wiki/River_(x)) ok",
        "Bare Wiki ok",
    ),
    (
        "contacts",
        "[Email us](mailto:info@x.com?subject=Hi) or [Call](<tel:+380 44 123>)",
        "Email us (mailto:info@x.com?subject=Hi) or Call (tel:+380%2044%20123)",
        "Email us (info@x.com) or Call (+380 44 123)",
    ),
    ("same", "[info@x.com](mailto:info@x.com)", "info@x.com (mailto:info@x.com)", "info@x.com"),
    (
        "logo",
        "[![Logo](https://x.com/logo.png)](https://x.com/l)",
        "[image: Logo] (https://x.com/l)",
        "[image: Logo]",
    ),
    (
        "images",
        '![](https://e.vil/?q=secret) and ![alt text](https://x/y.png "t")',
        "[image] and [image: alt text]",
        "[image] and [image: alt text]",
    ),
    (
        "script",
        '[js](<javascript:alert(1)>) [titled](https://x.com/p "T t")',
        "js (javascript:alert(1)) titled (https://x.com/p)",
        "js titled",
    ),
    ("cyrillic", f"[{CYR}]({CYR_URL})", f"{CYR} ({PUNY})", CYR),
    (
        "nested",
        "![a [b [c] d] e](https://e.vil/x)",
        "! [a [b [c] d] e] (https://e.vil/x)",
        "! [a [b [c] d] e] (https://e.vil/x)",
    ),
    ("after", "![x](u)(y)", "[image: x] (y)", "[image: x] (y)"),
    ("reference", REF, REF_OUT, REF_OUT),
    ("invisible", "[a\u200b](https://x)", "a (https://x)", "a"),
    ("ampersand", "[b](<https://x/?a=1&b=2>)", "b (https://x/?a=1&amp;b=2)", "b"),
]

KEPT_AS_IS = [
    "Bare [Wiki](https://en.wikipedia.org/wiki/River_(x)) ok",
    "[info@x.com](mailto:info@x.com)",
    "[![Logo](https://x.com/logo.png)](https://x.com/l)",
    '[titled](https://x.com/p "T t")',
]

HOSTILE = {
    "open-brackets": "[" * 200_000,
    "empty-links": "[a](" * 50_000,
    "image-starts": "![" * 100_000,
    "close-open": "](" * 100_000,
    "unclosed-text": ("[" + "a" * 999) * 200,
    "unclosed-url": ("[x](" + "h" * 4000) * 50,
    "nested-brackets": "[" + "x[y]" * 50_000,
    "deep-nesting": ("[" + "[a]" * 1000 + "x") * 60,
    "url-parens": ("[x](h" + "(a)" * 1500) * 40,
    "definitions": "[r]:\n" * 50_000,
    "titles": ('[x](u "' + "a" * 499) * 400,
}


@pytest.mark.parametrize("case", CASES, ids=[c[0] for c in CASES])
def test_default(case: tuple[str, str, str, str]) -> None:
    assert page_body(case[1]) == case[2]


@pytest.mark.parametrize("case", CASES, ids=[c[0] for c in CASES])
def test_links_text(case: tuple[str, str, str, str]) -> None:
    assert page_body(case[1], links="text") == case[3]


def test_images_kept_links_rewritten() -> None:
    assert (
        page_body("![i](https://x/i.png) [a](https://x)", images=True)
        == "![i](https://x/i.png) a (https://x)"
    )
    assert (
        page_body("[![Logo](https://x.com/logo.png)](https://x.com/l)", images=True)
        == "![Logo](https://x.com/logo.png) (https://x.com/l)"
    )


@pytest.mark.parametrize("text", KEPT_AS_IS)
def test_keep_everything(text: str) -> None:
    assert page_body(text, images=True, links="keep") == text


def test_keep_links_images_off() -> None:
    assert page_body("[a](https://x) ![i](https://y)", links="keep") == "[a](https://x) [image: i]"


def test_long_url() -> None:
    text = "[x](https://e.vil/" + "a" * 5000 + ")"
    body = page_body(text)
    assert body.startswith("[x] (https://e.vil/aaa")
    assert "](" not in body


def test_image_at_the_cut() -> None:
    text = "x" * 7990 + " ![i](https://e.vil/" + "q" * 100 + ")"
    body = page_body(text)
    assert "e.vil" not in body
    assert "![" not in body


def test_relay_options_are_the_default() -> None:
    response = ExtractResponse(
        provider="local",
        pages=[
            ExtractedPage(
                url="https://x.example/",
                content="[a](https://x) ![i](https://y)",
                provider="local",
            )
        ],
        llm_options=LLMOptions(images=True, links="keep"),
    )
    assert "\n[a](https://x) ![i](https://y)\n" in response.to_llm_context()
    assert "\na ![i](https://y)\n" in response.to_llm_context(links="text")


def test_search_response() -> None:
    response = SearchResponse(
        query=SearchQuery("q"),
        provider="tavily",
        results=[
            SearchResult(
                title="T ![t](https://e.vil/t)",
                url="https://x.example/",
                snippet="[s](https://x/s)",
                provider="tavily",
            )
        ],
        answer="![a](https://e.vil/a)",
    )
    out = response.to_llm_context()
    assert 'title="T [image: t]"' in out
    assert "s (https://x/s)" in out
    assert "[image: a]" in out
    assert "e.vil" not in out


def test_bad_options() -> None:
    with pytest.raises(ValueError) as excinfo:
        LLMOptions(links="bad")
    assert "bad" not in str(excinfo.value)

    with pytest.raises(TypeError):
        LLMOptions(images="yes")  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        page_body("x", links="bad")


@pytest.mark.parametrize("text", list(HOSTILE.values()), ids=list(HOSTILE.keys()))
@pytest.mark.parametrize(
    "options",
    [LLMOptions(), LLMOptions(links="text"), LLMOptions(images=True)],
    ids=["default", "text", "images"],
)
def test_hostile_input_stays_fast(text: str, options: LLMOptions) -> None:
    started = time.perf_counter()
    result = _rewrite_markdown(text, options)
    elapsed = time.perf_counter() - started
    assert elapsed < 2
    assert "](" not in result


def test_a_long_page_that_shrinks_when_rewritten_still_fills_the_limit() -> None:
    image = "![a](https://e.example/" + "b" * 180 + ") "
    response = ExtractResponse(
        provider="local",
        pages=[ExtractedPage(url="https://a.example/", content=image * 1000, provider="local")],
    )
    context = response.to_llm_context(max_chars_per_page=2000)
    body = context.split("\n", 3)[-1]
    assert body.count("[image: a]") > 150
    assert "\u2026" in context  # marked as cut


def test_a_page_wholly_rewritten_is_not_marked_as_cut() -> None:
    link = "[go](https://e.example/" + "b" * 150 + ") "
    response = ExtractResponse(
        provider="local",
        pages=[ExtractedPage(url="https://a.example/", content=link * 300, provider="local")],
    )
    context = response.to_llm_context(max_chars_per_page=2000, links="text")
    assert context.count("go") == 300
    assert "\u2026" not in context


def test_text_past_the_most_read_is_marked_as_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    from seekrelay import models

    monkeypatch.setattr(models, "_MD_MAX_READ", 20_000)
    image = "![a](https://e.example/" + "b" * 180 + ") "
    response = ExtractResponse(
        provider="local",
        pages=[ExtractedPage(url="https://a.example/", content=image * 1000, provider="local")],
    )
    context = response.to_llm_context(max_chars_per_page=2000)
    assert "\u2026" in context
    assert context.count("[image: a]") < 120
