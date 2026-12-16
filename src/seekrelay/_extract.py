"""Turn a downloaded HTML page into its visible main text. Needs ``pip install seekrelay[extract]``.

- The body is decoded strictly: byte order mark, then the ``charset`` of the response, then
  ``<meta charset>``, then UTF-8; a page none of them fits is detected, and a page nothing fits
  fails with ``bad_encoding`` instead of turning into garbage.
- Before extraction, everything a reader of the page does not see is removed: the ``hidden``
  attribute, ``aria-hidden="true"``, inline ``display: none`` and ``visibility: hidden``, a closed
  ``<dialog>``, ``<noscript>``, ``<template>``, ``<script>`` and ``<style>``. Text hidden by an
  external style sheet cannot be seen without a browser and stays.
- The main text is found by trafilatura, without images, links or reader comments, as markdown
  or plain text.
- Parsing runs in a daemon thread under a time limit and a limit on parallel parses. A parse
  that never ends keeps its slot, so a hostile page cannot pile up threads, and does not keep
  the interpreter from exiting.

Failures raise :class:`ExtractionError` whose ``reason`` is a short code: ``bad_encoding``,
``empty``, ``interstitial`` (a challenge, captcha or "enable JavaScript" page instead of the
content), ``extract_timeout`` or ``extract_error``. Messages carry the code only.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import re
import threading
import warnings
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

import lxml.html
from charset_normalizer import from_bytes
from lxml import etree

with warnings.catch_warnings():
    # trafilatura imports urllib3's SOCKS support for its own downloader, which we never use;
    # without PySocks that import warns on every start.
    warnings.simplefilter("ignore")
    from trafilatura.core import bare_extraction, determine_returnstring
    from trafilatura.metadata import Document
    from trafilatura.settings import Extractor

from ._text import one_line
from ._webfetch import FetchedPage
from .providers.base import EXTRACT_FORMATS

__all__ = [
    "DEFAULT_EXTRACT_TIMEOUT",
    "DEFAULT_MAX_PARALLEL",
    "IMAGE_SCHEMES",
    "LINK_SCHEMES",
    "MAX_SIGNAL_CHARS",
    "OUTLINE_HEADER",
    "SIGNAL_META",
    "ExtractionError",
    "PageText",
    "TextExtractor",
    "decode_body",
    "extract_text",
]

DEFAULT_EXTRACT_TIMEOUT = 10.0  # seconds per page, waiting for a free slot included
DEFAULT_MAX_PARALLEL = 4
INTERSTITIAL_MAX_WORDS = 200
SIGNAL_META = ("robots", "seekrelay", "tdm-reservation", "tdm-policy")
"""``<meta name=...>`` whose ``content`` goes into a page's signals: what the page says about
crawlers (``robots``, our own token) and text and data mining (TDMRep)."""
LINK_SCHEMES = frozenset({"http", "https", "mailto"})
"""Schemes a link may keep its address with; any other link keeps only its text."""
IMAGE_SCHEMES = frozenset({"http", "https"})
"""Schemes an image may have; any other image is left out."""
MAX_SIGNAL_CHARS = 1024  # one signal's value is cut to this length
OUTLINE_HEADER = "## Contents"
MAX_DESCRIPTION_CHARS = 1024  # the page's description is cut to this length
MAX_HEADING_CHARS = 300  # one heading in the outline is cut to this length
MAX_OUTLINE_ENTRIES = 500  # headings kept in the outline at most
_HEADING_LEVEL = re.compile(r"h([1-6])")
_MAX_SIGNAL_TAGS = 16  # tags of one name read at most

_T = TypeVar("_T")

_BOMS = (
    (codecs.BOM_UTF32_LE, "utf-32"),  # before UTF-16 LE: it starts with the same two bytes
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF8, "utf-8-sig"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)
_META_CHARSET = re.compile(rb"<meta\b[^>]*?charset\s*=\s*[\"']?\s*([A-Za-z0-9._:\-]+)", re.I)
_META_SCAN = 4096
# What browsers do with these labels (WHATWG Encoding): the bytes 0x80-0x9F are windows-1252.
_AS_WINDOWS_1252 = frozenset({"latin-1", "iso8859-1", "ascii"})
# UTF-7 can spell markup without "<"; browsers refuse it, and so do we.
_REFUSED_ENCODINGS = frozenset({"utf-7"})
_MAX_REPLACED = 1 / 1000  # undecodable bytes tolerated in a declared encoding

_XML_DECLARATION = re.compile(r"\A\s*<\?xml[^>]*\?>")
_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_CSS_ESCAPE = re.compile(r"\\(?:([0-9a-fA-F]{1,6})\s?|(.))", re.S)
_ALWAYS_HIDDEN = frozenset({"script", "style", "noscript", "template"})
_URL_NOISE = re.compile(r"[\x00-\x20\x7f]")  # browsers drop these inside a URL's scheme
_SCHEME = re.compile(r"([a-z][a-z0-9+.-]*):")
_KEPT_SCRIPTS = frozenset({"application/ld+json"})  # page facts (date, title), never shown
_UNSAFE_TAG = "seekrelay-unsafe"  # marks an element of trafilatura's tree to strip
# Characters that make markdown out of plain text: emphasis, code, links, images, autolinks, HTML.
_MARKDOWN_SPECIAL = re.compile(r"([\\`*_~\[\]<>])")

# Markers of a page that stands in for the content. Checked only when the visible text is short.
_INTERSTITIAL_MARKUP = (
    "cf-browser-verification",
    "challenge-platform",
    "cf_chl_opt",
    "g-recaptcha",
    "h-captcha",
    "px-captcha",
    "captcha-delivery.com",
    "_incapsula_resource",
)
_INTERSTITIAL_TEXT = (
    "enable javascript",
    "javascript is disabled",
    "javascript is required",
    "turn javascript on",
    "access denied",
    "verify you are human",
    "verify you are a human",
    "are you a robot",
    "checking your browser",
    "unusual traffic",
    "enable cookies",
    "just a moment",
    "attention required",
)


class ExtractionError(Exception):
    """No text was extracted. ``reason`` is a short code, the message is the same code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class PageText:
    """The visible main text of a page and what the page says about itself."""

    content: str
    title: str | None = None
    published_at: str | None = None
    description: str | None = None
    outline: tuple[tuple[int, str], ...] = ()
    """Headings of the main text as ``(level, text)``, all levels, in page order."""
    meta: tuple[tuple[str, str], ...] = ()
    """``<meta>`` values a page states about its use, as written: see :data:`SIGNAL_META`."""


def decode_body(body: bytes, charset: str | None = None) -> str:
    """Decode a page body, or raise ``ExtractionError("bad_encoding")``.

    Order: byte order mark, ``charset`` of the response, ``<meta charset>``, UTF-8, detection.
    A declared encoding may leave at most one byte in a thousand undecodable; a detected one
    must decode every byte.
    """
    for bom, name in _BOMS:
        if body.startswith(bom):
            text = _decode(body, name, tolerant=False)
            if text is None:
                raise ExtractionError("bad_encoding")
            return text
    meta = _META_CHARSET.search(body[:_META_SCAN])
    declared = [charset, meta.group(1).decode("ascii") if meta else None, "utf-8"]
    for codec in dict.fromkeys(_codec(label) for label in declared):
        if codec is not None and (text := _decode(body, codec, tolerant=True)) is not None:
            return text
    best = from_bytes(body).best()
    detected = _codec(best.encoding) if best is not None else None
    if detected is not None and (text := _decode(body, detected, tolerant=False)) is not None:
        return text
    raise ExtractionError("bad_encoding")


def extract_text(
    page: FetchedPage,
    *,
    format: str = "markdown",
    links: bool = False,
    images: bool = False,
    unsafe_urls: bool = False,
    outline: bool = True,
    outline_depth: int | None = None,
) -> PageText:
    """Extract the visible main text of a fetched page. Blocking: run it off the event loop.

    By default the text only: a link keeps its text, images are left out. With
    ``format="markdown"``, ``links=True`` keeps links as ``[text](url)`` and ``images=True``
    images as ``![alt](src)``, their addresses made absolute against the page's final URL.
    ``format="text"`` is plain text: no links, no images. Hidden elements are always removed.
    Addresses that are no place on the web (``javascript:``, ``data:`` and the like, see
    :data:`LINK_SCHEMES` and :data:`IMAGE_SCHEMES`) are removed too, unless
    ``unsafe_urls=True``: markdown holding them is dangerous to render.

    With ``outline`` the markdown starts with the page's title, its description and a table of
    contents of the main text's headings down to ``outline_depth`` (``None``: every level the
    page has), then ``---`` and the text. ``description`` and ``outline`` are returned as
    fields in any format.
    """
    if outline_depth is not None and not 1 <= outline_depth <= 6:
        raise ValueError("outline_depth must be from 1 to 6, or None for every level")
    if format not in EXTRACT_FORMATS:
        raise ValueError("format must be 'markdown' or 'text'")
    html = decode_body(page.body, page.charset)
    if page.media_type == "text/plain":
        content = html.strip()
        if not content:
            raise ExtractionError("empty")
        return PageText(content=content)
    tree = _parse(html)
    shown_instead = " ".join(_text_of(el) for el in tree.iter("noscript", "title"))
    _drop_hidden(tree)
    meta = _meta_signals(tree)
    markdown = format == "markdown"
    links = links and markdown
    images = images and markdown
    if not unsafe_urls:
        _drop_unsafe_targets(tree, links=links, images=images)
    options = Extractor(
        output_format="markdown" if markdown else "txt",
        comments=False,
        links=links,
        images=images,
        with_metadata=True,
        url=page.final_url,
    )
    document = bare_extraction(tree, options=options, as_dict=False)
    content, title, published, description = "", None, None, None
    headings: tuple[tuple[int, str], ...] = ()
    if isinstance(document, Document):
        if not unsafe_urls:
            _drop_unsafe_output(document, links=links, images=images)
        options.with_metadata = False  # the facts go to fields, not into a header in the text
        content = determine_returnstring(document, options).strip()
        title = one_line(document.title or "") or None
        published = document.date or None
        description = one_line(document.description or "")[:MAX_DESCRIPTION_CHARS] or None
        headings = _headings(document.body)
    if _is_interstitial(html, f"{content} {shown_instead}", content):
        raise ExtractionError("interstitial")
    if not content:
        raise ExtractionError("empty")
    if outline and markdown:
        content = _with_outline(content, title, description, headings, outline_depth)
    return PageText(
        content=content,
        title=title,
        published_at=published,
        description=description,
        outline=headings,
        meta=meta,
    )


def _headings(body: Any) -> tuple[tuple[int, str], ...]:
    """``(level, text)`` of every heading trafilatura kept in the main text, in order."""
    if body is None:
        return ()
    found: list[tuple[int, str]] = []
    for el in body.iter("head"):
        level = _HEADING_LEVEL.fullmatch((el.get("rend") or "").strip().lower())
        text = one_line(" ".join(el.itertext()))[:MAX_HEADING_CHARS]
        if level and text:
            found.append((int(level.group(1)), text))
            if len(found) >= MAX_OUTLINE_ENTRIES:
                break
    return tuple(found)


def _with_outline(
    body: str,
    title: str | None,
    description: str | None,
    headings: tuple[tuple[int, str], ...],
    depth: int | None,
) -> str:
    """The title, the description and a table of contents in front of ``body``.

    Their text is the page's own and is written as text: markdown in it is escaped, as
    trafilatura escapes the body, so a title cannot add a link or an image.
    """
    parts = []
    head = [f"# {_escape_markdown(title)}"] if title else []
    if description:
        head.append(f"> {_escape_markdown(description)}")
    if head:
        parts.append("\n".join(head))
    shown = [(level, text) for level, text in headings if depth is None or level <= depth]
    if shown:
        top = min(level for level, _ in shown)
        lines = [OUTLINE_HEADER] + [
            f"{'  ' * (level - top)}- {_escape_markdown(text)}" for level, text in shown
        ]
        parts.append("\n".join(lines))
    if not parts:
        return body
    return "\n\n".join(parts) + "\n\n---\n\n" + body


class TextExtractor:
    """Runs :func:`extract_text` off the event loop, with a time limit and a parallel limit.

    One instance belongs to one event loop (the one that first uses it).
    """

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_EXTRACT_TIMEOUT,
        max_parallel: int = DEFAULT_MAX_PARALLEL,
        links: bool = False,
        images: bool = False,
        unsafe_urls: bool = False,
        outline: bool = True,
        outline_depth: int | None = None,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        if max_parallel < 1:
            raise ValueError("max_parallel must be at least 1")
        self._timeout = timeout
        self._slots = asyncio.Semaphore(max_parallel)
        if outline_depth is not None and not 1 <= outline_depth <= 6:
            raise ValueError("outline_depth must be from 1 to 6, or None for every level")
        self._options: dict[str, Any] = {
            "links": links,
            "images": images,
            "unsafe_urls": unsafe_urls,
            "outline": outline,
            "outline_depth": outline_depth,
        }

    async def extract(self, page: FetchedPage, *, format: str = "markdown") -> PageText:
        if format not in EXTRACT_FORMATS:
            raise ValueError("format must be 'markdown' or 'text'")
        try:
            return await asyncio.wait_for(
                self._run(extract_text, page, format=format, **self._options),
                self._timeout,
            )
        except ExtractionError:
            raise
        except asyncio.TimeoutError:
            raise ExtractionError("extract_timeout") from None
        except Exception:
            # A parser bug on a hostile page must not escape as an unknown error.
            raise ExtractionError("extract_error") from None

    async def _run(self, func: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
        """Call ``func`` in a daemon thread; its slot is freed when the thread ends, not before."""
        await self._slots.acquire()
        loop = asyncio.get_running_loop()
        future: asyncio.Future[_T] = loop.create_future()

        def settle(result: Any, error: BaseException | None) -> None:
            self._slots.release()
            if future.done():  # the caller gave up waiting
                return
            if error is not None:
                future.set_exception(error)
            else:
                future.set_result(result)

        def work() -> None:
            result: Any = None
            error: BaseException | None = None
            try:
                result = func(*args, **kwargs)
            except BaseException as exc:
                error = exc
            with contextlib.suppress(RuntimeError):  # the loop is closed; nobody is waiting
                loop.call_soon_threadsafe(settle, result, error)

        try:
            threading.Thread(target=work, name="seekrelay-extract", daemon=True).start()
        except BaseException:
            self._slots.release()
            raise
        return await future


def _codec(name: str | None) -> str | None:
    """The Python codec for an encoding label, or ``None`` when it is unknown or refused."""
    if not name:
        return None
    try:
        info = codecs.lookup(name.strip())
    except LookupError:
        return None
    if not getattr(info, "_is_text_encoding", True) or info.name in _REFUSED_ENCODINGS:
        return None
    return "cp1252" if info.name in _AS_WINDOWS_1252 else info.name


def _decode(body: bytes, name: str, *, tolerant: bool) -> str | None:
    try:
        return body.decode(name)
    except UnicodeDecodeError:
        if not tolerant:
            return None
    except LookupError:
        return None
    text = body.decode(name, errors="replace")
    return text if text.count("\ufffd") <= len(text) * _MAX_REPLACED else None


def _parse(html: str) -> Any:
    # lxml refuses a str that still declares its encoding; it is decoded already.
    html = _XML_DECLARATION.sub("", html, count=1)
    if not html.strip():
        raise ExtractionError("empty")
    parser = lxml.html.HTMLParser(remove_comments=True, remove_pis=True, no_network=True)
    try:
        return lxml.html.document_fromstring(html, parser=parser)
    except (etree.ParserError, ValueError):
        raise ExtractionError("empty") from None


def _drop_hidden(tree: Any) -> None:
    hidden = [el for el in tree.iter() if isinstance(el.tag, str) and _is_hidden(el)]
    for el in hidden:
        if el.getparent() is not None:
            el.drop_tree()  # keeps the text that follows the element


def _drop_unsafe_targets(tree: Any, *, links: bool, images: bool) -> None:
    """Strip what would turn into a dangerous address in the markdown.

    A link whose scheme is not in :data:`LINK_SCHEMES` loses its ``href`` (its text stays); an
    image whose scheme is not in :data:`IMAGE_SCHEMES` is removed. Browsers ignore tabs and
    line breaks inside a scheme, so ``java&#9;script:`` counts as ``javascript:``.
    """
    if links:
        for el in tree.iter("a"):
            href = el.get("href")
            if href is not None and not _scheme_allowed(href, LINK_SCHEMES):
                del el.attrib["href"]
    if images:
        unsafe = [
            el for el in tree.iter("img") if not _scheme_allowed(el.get("src") or "", IMAGE_SCHEMES)
        ]
        for el in unsafe:
            if el.getparent() is not None:
                el.drop_tree()


def _drop_unsafe_output(document: Any, *, links: bool, images: bool) -> None:
    """The check of :func:`_drop_unsafe_targets` on what trafilatura made of the page.

    trafilatura chooses an image's address itself, from lazy-loading attributes (``data-src``
    and the like), ``srcset`` or a ``<source>`` of a ``<picture>`` before ``src``, so the
    address it writes is checked here: a link with another scheme keeps its text only, an
    image with another scheme is left out.
    """
    for body in (document.body, getattr(document, "commentsbody", None)):
        if body is None:
            continue
        marked = False
        if links:
            for el in body.iter("ref"):
                target = el.get("target")
                if target is not None and not _scheme_allowed(target, LINK_SCHEMES):
                    el.tag, marked = _UNSAFE_TAG, True
        if images:
            for el in body.iter("graphic"):
                if not _scheme_allowed(el.get("src") or "", IMAGE_SCHEMES):
                    el.tag, marked = _UNSAFE_TAG, True
        if marked:
            # The element goes, its text and the text after it stay (an image has no text).
            etree.strip_tags(body, _UNSAFE_TAG)


def _escape_markdown(text: str) -> str:
    return _MARKDOWN_SPECIAL.sub(r"\\\1", text)


def _scheme_allowed(address: str, schemes: frozenset[str]) -> bool:
    """True for a relative address or one whose scheme is in ``schemes``."""
    cleaned = _URL_NOISE.sub("", address).lower()
    found = _SCHEME.match(cleaned)
    return found is None or found.group(1) in schemes


def _is_hidden(el: Any) -> bool:
    tag = el.tag.lower()
    if tag in _ALWAYS_HIDDEN:
        return not (tag == "script" and (el.get("type") or "").strip().lower() in _KEPT_SCRIPTS)
    if tag == "dialog" and el.get("open") is None:
        return True
    if el.get("hidden") is not None:
        return True
    if (el.get("aria-hidden") or "").strip().lower() == "true":
        return True
    style = el.get("style")
    return bool(style) and _style_hides(style)


def _style_hides(style: str) -> bool:
    style = _CSS_ESCAPE.sub(_css_unescape, _CSS_COMMENT.sub("", style))
    for declaration in style.split(";"):
        prop, _, value = declaration.partition(":")
        prop = prop.strip().lower()
        value = value.lower().replace("!important", "").strip()
        if (prop == "display" and value == "none") or (
            prop == "visibility" and value in ("hidden", "collapse")
        ):
            return True
    return False


def _css_unescape(match: re.Match[str]) -> str:
    if match.group(1):
        code = int(match.group(1), 16)
        return chr(code) if 0 < code <= 0x10FFFF and not 0xD800 <= code <= 0xDFFF else "\ufffd"
    return match.group(2)


def _meta_signals(tree: Any) -> tuple[tuple[str, str], ...]:
    """``content`` of the ``<meta>`` tags named in :data:`SIGNAL_META`, joined per name.

    Read after hidden parts are dropped, so a tag inside ``<noscript>`` or ``<template>`` does
    not count. Values are taken as written, on one line, and cut to a fixed length.
    """
    found: dict[str, list[str]] = {}
    for el in tree.iter("meta"):
        name = (el.get("name") or "").strip().lower()
        content = el.get("content")
        if name in SIGNAL_META and content is not None:
            values = found.setdefault(name, [])
            if len(values) < _MAX_SIGNAL_TAGS:
                values.append(one_line(content))
    return tuple(
        (name, ", ".join(found[name])[:MAX_SIGNAL_CHARS]) for name in SIGNAL_META if name in found
    )


def _text_of(el: Any) -> str:
    return " ".join(el.itertext())


def _is_interstitial(html: str, shown: str, content: str) -> bool:
    if len(content.split()) > INTERSTITIAL_MAX_WORDS:
        return False
    lowered = html.lower()
    if any(marker in lowered for marker in _INTERSTITIAL_MARKUP):
        return True
    shown = " ".join(shown.lower().split())
    return any(phrase in shown for phrase in _INTERSTITIAL_TEXT)
