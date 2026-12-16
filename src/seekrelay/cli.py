"""Command-line interface.

Examples::

    seekrelay search "fastapi background tasks" -n 3
    seekrelay search "python vacancy remote" --topic news --time-range week \\
        --include-domain djinni.co --format json
    seekrelay extract https://docs.tavily.com --format llm
    seekrelay providers

Exit codes: 0 success, 1 provider failure, 2 usage/configuration error,
3 request rejected by the PII guard, 4 the output could not be written (a closed pipe, a
full disk, a closed standard output).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
import logging
import os
import sys
import textwrap
import time
from collections.abc import Callable, Mapping, Sequence
from enum import Enum
from typing import Any, TextIO

from ._text import UNSAFE_CHARS_RE, one_line, strip_invisible
from ._version import __version__
from .config import (
    _SKIPPED_LOG_ATTR,
    _merge_env_file,
    _skipped_providers,
    build_relay_from_env,
    parse_csv,
)
from .errors import (
    ConfigurationError,
    NoProviderConfiguredError,
    ProviderError,
    QueryRejectedError,
    SeekRelayError,
)
from .models import LLM_LINK_MODES, ExtractResponse, SearchDepth, SearchResponse, TimeRange, Topic
from .relay import SeekRelay

EXIT_OK, EXIT_PROVIDER, EXIT_USAGE, EXIT_REJECTED, EXIT_OUTPUT = 0, 1, 2, 3, 4
_LOCAL_ENV_FILE = ".env"
_ENV_FILE_HINT = (
    f"note: ./{_LOCAL_ENV_FILE} is not read automatically; "
    f"if you trust it, put --env-file {_LOCAL_ENV_FILE} before the command"
)
_MAX_LINE = 1000


class _SafeArgumentParser(argparse.ArgumentParser):
    """Clean what argparse prints: its errors echo argv, and argv can hold text from the web."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.color = False  # Python 3.14 colours help with the sequences that the filter removes

    def _print_message(self, message: str | None, file: Any = None) -> None:
        # Not super(): argparse ignores a failed write, so --help into a full disk ended with 0.
        if message:
            _write(strip_invisible(message), file if file is not None else sys.stderr)


# The search options are parsed without choices= and type=int: argparse's errors for those
# repeat the value given, and a mistyped option may hold personal data (SearchQuery's own
# errors leave values out too).


def _one_of(kind: type[Enum]) -> Callable[[str], str]:
    names = [str(member.value) for member in kind]

    def parse(value: str) -> str:
        if value not in names:
            raise argparse.ArgumentTypeError(f"invalid choice (choose from {', '.join(names)})")
        return value

    return parse


def _link_mode(value: str) -> str:
    if value not in LLM_LINK_MODES:
        raise argparse.ArgumentTypeError("invalid choice (choose from rewrite, text, keep)")
    return value


def _choices_metavar(kind: type[Enum]) -> str:
    """What argparse shows for choices=, so that --help stays the same."""
    return "{" + ",".join(str(member.value) for member in kind) + "}"


def _whole_number(value: str) -> int:
    try:
        return int(value)
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("expected a whole number")


def _unrecognized(extra: Sequence[str]) -> str:
    """argparse's message without the words themselves: the rest of an unquoted query lands
    here. Option names are shown, as a mistyped option is the usual cause."""
    options = [item.split("=", 1)[0] for item in extra if item.startswith("-")]
    words = len(extra) - len(options)
    parts = [*options, f"{words} more word{'' if words == 1 else 's'}"] if words else options
    hint = "; put a query of several words in quotes" if words else ""
    return f"unrecognized arguments: {', '.join(parts)}{hint}"


def _build_parser() -> argparse.ArgumentParser:
    parser = _SafeArgumentParser(
        prog="seekrelay",
        description="Web search for AI agents: Tavily, Brave, Exa and SearXNG with fallback.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--env-file",
        help="a .env file to read settings from; none is read by default (env vars win)",
    )
    parser.add_argument("--providers", help="comma-separated provider order, e.g. searxng,tavily")
    parser.add_argument("-v", "--verbose", action="store_true", help="log to stderr")
    sub = parser.add_subparsers(dest="command", required=True)

    search = sub.add_parser("search", help="search the web")
    search.add_argument("query", help="query text")
    search.add_argument("-n", "--max-results", type=_whole_number, default=5)
    for option, kind, default in (
        ("--depth", SearchDepth, "basic"),
        ("--topic", Topic, "general"),
        ("--time-range", TimeRange, None),
    ):
        search.add_argument(
            option, type=_one_of(kind), metavar=_choices_metavar(kind), default=default
        )
    search.add_argument("--include-domain", action="append", default=[], metavar="DOMAIN")
    search.add_argument("--exclude-domain", action="append", default=[], metavar="DOMAIN")
    search.add_argument("--lang", help="ISO 639-1 language, e.g. en, uk, ru")
    search.add_argument("--country", help="ISO 3166-1 alpha-2 country, e.g. ua, kz")
    search.add_argument(
        "--raw",
        action="store_true",
        help="include full page text (Tavily); --format llm shows up to 1500 characters a result",
    )
    search.add_argument("--format", choices=["text", "json", "llm"], default="text")
    search.add_argument(
        "--llm-images",
        action="store_const",
        const=True,
        default=None,
        help="with --format llm: keep markdown images (default from SEEKRELAY_LLM_IMAGES)",
    )
    search.add_argument(
        "--llm-links",
        type=_link_mode,
        default=None,
        metavar="{rewrite,text,keep}",
        help="with --format llm: how links are shown (default from SEEKRELAY_LLM_LINKS)",
    )

    extract = sub.add_parser("extract", help="extract clean content from URLs")
    extract.add_argument("urls", nargs="+")
    extract.add_argument("--advanced", action="store_true")
    extract.add_argument("--format", choices=["text", "json", "llm"], default="text")
    extract.add_argument(
        "--llm-images",
        action="store_const",
        const=True,
        default=None,
        help="with --format llm: keep markdown images (default from SEEKRELAY_LLM_IMAGES)",
    )
    extract.add_argument(
        "--llm-links",
        type=_link_mode,
        default=None,
        metavar="{rewrite,text,keep}",
        help="with --format llm: how links are shown (default from SEEKRELAY_LLM_LINKS)",
    )

    sub.add_parser("providers", help="show configured providers in priority order")
    return parser


class _OutputError(Exception):
    """Standard output could not be written: a closed pipe, a full disk."""

    def __init__(self, error: OSError) -> None:
        super().__init__(str(error))
        self.error = error


def _write(text: str, file: TextIO | None) -> None:
    """Write ``text`` to ``file`` (stdout if None). A failed stdout ends the command with exit
    code 4; a failed stderr is ignored, as there is nowhere left to report it."""
    target = sys.stdout if file is None else file
    try:
        target.write(text)
    except OSError as exc:
        if target is sys.stdout:
            raise _OutputError(exc) from exc


def _emit(text: str, *, file: TextIO | None = None) -> None:
    """Print through here only: a terminal obeys control sequences in web and provider text."""
    _write(strip_invisible(text) + "\n", file)


_PLACEHOLDER = " [...]"


def _shorten(text: str, width: int) -> str:
    """Shorten the text that will be shown, so invisible padding cannot use up the width.

    Cut at a word boundary near the limit, as ``textwrap.shorten`` does; text without one
    there (Chinese, Japanese, a long URL) is cut at a character instead of vanishing whole.
    """
    words = " ".join(strip_invisible(text).split())
    if len(words) <= width:
        return words
    room = width - len(_PLACEHOLDER)
    if room <= 0:
        return _PLACEHOLDER.strip()[:width]
    head = words[:room]
    if words[room] != " ":  # the cut falls inside a word
        space = head.rfind(" ")
        if space >= room * 3 // 4:
            head = head[:space]
    return head.rstrip() + _PLACEHOLDER


def _line(text: str) -> str:
    """One line of bounded length, so that web text cannot pass for a line of our own."""
    line = one_line(text)
    return line if len(line) <= _MAX_LINE else line[: _MAX_LINE - 1] + "\U00002026"


def _dump_json(data: dict[str, Any]) -> str:
    """Readable JSON that stays lossless: unsafe characters become escape sequences."""
    dumped = json.dumps(data, ensure_ascii=False, indent=2)
    dumped = UNSAFE_CHARS_RE.sub(lambda match: json.dumps(match.group())[1:-1], dumped)
    try:
        dumped.encode(getattr(sys.stdout, "encoding", None) or "utf-8")
    except UnicodeEncodeError:
        # backslashreplace would print \xe9 or \U0001f600, which are not JSON escapes.
        return json.dumps(data, indent=2)
    return dumped


class _SafeFormatter(logging.Formatter):
    """Clean the final record: messages and tracebacks can hold a provider's text.

    LF stays, because tracebacks are multi-line.
    """

    def format(self, record: logging.LogRecord) -> str:
        return strip_invisible(super().format(record))


def _print_search(
    response: SearchResponse,
    fmt: str,
    *,
    raw: bool = False,
    images: bool | None = None,
    links: str | None = None,
) -> None:
    if fmt == "json":
        _emit(_dump_json(response.to_dict()))
        return
    if fmt == "llm":
        _emit(response.to_llm_context(use_raw_content=raw, images=images, links=links))
        return
    source = "cache" if response.from_cache else f"{response.latency_ms:.0f} ms"
    _emit(f"[{response.provider}] {len(response.results)} results · {source}")
    for attempt in response.attempts:
        _emit(f"  fallback: {attempt.provider} -> {attempt.error}: {_line(attempt.message)}")
    if response.answer:
        _emit("\nAnswer: " + _shorten(response.answer, 500))
    for index, result in enumerate(response.results, start=1):
        _emit(f"\n{index}. {_line(result.title) or '(no title)'}")
        _emit(f"   {_line(result.url)}")
        published = _line(result.published_at or "")
        if published:
            _emit(f"   published: {published}")
        if result.snippet:
            snippet = _shorten(result.snippet, 300)
            _emit(textwrap.indent(textwrap.fill(snippet, 96), "   "))


def _print_extract(
    response: ExtractResponse, fmt: str, *, images: bool | None = None, links: str | None = None
) -> None:
    if fmt == "json":
        _emit(_dump_json(response.to_dict()))
        return
    if fmt == "llm":
        _emit(response.to_llm_context(images=images, links=links))
        return
    mixed = len(response.providers) > 1  # some URLs went on to a backup provider
    label = "+".join(response.providers) if mixed else response.provider
    _emit(f"[{label}] {len(response.pages)} pages · {response.latency_ms:.0f} ms")
    for page in response.pages:
        content = strip_invisible(page.content)  # before the cut, as in _shorten
        source = f" · {page.provider}" if mixed else ""
        _emit(f"\n=== {_line(page.url)} ({len(content)} chars){source}\n")
        # Indented, so that no line of a page can pass for a header or a FAILED line.
        _emit(textwrap.indent(content[:2000], "   ") + ("\n…" if len(content) > 2000 else ""))
    for failure in response.failed:
        _emit(f"\nFAILED {_line(failure.url)}: {_line(failure.error)}")


async def _run(
    args: argparse.Namespace, relay: SeekRelay, skipped: Sequence[tuple[str, str]] = ()
) -> int:
    async with relay:
        if args.command == "providers":
            for index, status in enumerate(relay.status().values(), start=1):
                line = f"{index}. {status.name}"
                if status.quota is not None and status.quota_resets_at is not None:
                    resets = time.strftime("%Y-%m-%d", time.gmtime(status.quota_resets_at))
                    line += (
                        f" (quota: {status.quota_used or 0:g} of {status.quota:g} used, "
                        f"starts over {resets} UTC)"
                    )
                _emit(line)
            for name, reason in skipped:
                _emit(f"skipped: {name} ({reason})")
            return EXIT_OK
        if args.command == "search":
            options: dict[str, Any] = {
                "max_results": args.max_results,
                "depth": args.depth,
                "topic": args.topic,
                "time_range": args.time_range,
                "include_domains": tuple(args.include_domain),
                "exclude_domains": tuple(args.exclude_domain),
                "language": args.lang,
                "country": args.country,
                "include_raw_content": args.raw,
            }
            response = await relay.search(args.query, **options)
            _print_search(
                response, args.format, raw=args.raw, images=args.llm_images, links=args.llm_links
            )
            return EXIT_OK
        _print_extract(
            await relay.extract(args.urls, advanced=args.advanced),
            args.format,
            images=args.llm_images,
            links=args.llm_links,
        )
        return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line and return its exit code.

    ``--help``, ``--version`` and usage errors end with ``SystemExit``, as argparse does.
    Both streams are flushed here, not at interpreter exit: there a failed flush is only
    printed ("Exception ignored") and the process ends with code 120.
    """
    stdout_closed = _prepare_streams()
    request: SystemExit | None = None
    try:
        try:
            code = _main(argv)
        except SystemExit as exc:  # argparse: --help, --version or a usage error
            request = exc
            code = exc.code if isinstance(exc.code, int) else EXIT_USAGE if exc.code else EXIT_OK
        sys.stdout.flush()
    except _OutputError as exc:
        code = _output_failed(exc.error)
    except OSError as exc:  # from the flush
        code = _output_failed(exc)
    if stdout_closed and code == EXIT_OK:
        _emit("error: the output was not written: standard output is closed", file=sys.stderr)
        code = EXIT_OUTPUT
    _settle_stderr()
    if request is not None:
        raise SystemExit(code)
    return code


def _prepare_streams() -> bool:
    """Point a closed stderr or stdout at /dev/null. Returns True if stdout was closed.

    Python sets ``sys.stderr`` to None when descriptor 2 is closed, and ``print(file=None)``
    and argparse's usage then go to stdout, where they would spoil ``--format json``.
    """
    streams: Any = sys  # mypy takes sys.stdout and sys.stderr for never None
    if streams.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    if streams.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
        return True
    return False


def _to_devnull(stream: TextIO) -> None:
    """Point the descriptor under ``stream`` at /dev/null, so that the flush at interpreter
    exit has somewhere to go and does not fail again."""
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull, stream.fileno())
        finally:
            os.close(devnull)
    except (OSError, ValueError):  # no descriptor, e.g. a StringIO in tests
        pass


def _settle_stderr() -> None:
    """A failed stderr (a full disk, a reader that went away) is ignored, but what is left in
    its buffer would fail again at interpreter exit and turn any exit code into 120."""
    try:
        sys.stderr.flush()
    except (OSError, ValueError):
        _to_devnull(sys.stderr)
        with contextlib.suppress(OSError, ValueError):
            sys.stderr.flush()


def _output_failed(error: OSError) -> int:
    """Standard output failed: report it (unless the reader went away, as ``| head`` does)."""
    _to_devnull(sys.stdout)
    if not isinstance(error, BrokenPipeError):
        reason = error.strerror or type(error).__name__
        _emit(_line(f"error: the output was not written: {reason}"), file=sys.stderr)
    return EXIT_OUTPUT


def _main(argv: Sequence[str] | None) -> int:
    # A title outside the output encoding must not lose the results and report a usage error.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="backslashreplace")
    parser = _build_parser()
    args, extra = parser.parse_known_args(argv)
    if extra:
        parser.error(_unrecognized(extra))
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(_SafeFormatter("%(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING, handlers=[handler]
    )
    # Their INFO lines hold request URLs: search queries, and a password in a SearXNG URL.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    if args.command == "providers":
        handler.addFilter(lambda record: not getattr(record, _SKIPPED_LOG_ATTR, False))
    if args.env_file is not None and not args.env_file.strip():
        _emit("error: --env-file needs a file name", file=sys.stderr)
        return EXIT_USAGE
    try:
        # Only a file named on the command line: ./.env may be a stranger's, for example in a
        # cloned repository, and it could redirect queries or switch the PII guard off. Read
        # once (it may be a pipe) and outside the event loop, so that Ctrl-C works while a
        # pipe has no writer.
        env: Mapping[str, str] = os.environ
        if args.env_file is not None:
            env = _merge_env_file(env, args.env_file)
        order = parse_csv(args.providers) or None
        relay = build_relay_from_env(env, order=order)
        skipped = _skipped_providers(env, order=order) if args.command == "providers" else []
        return asyncio.run(_run(args, relay, skipped))
    except QueryRejectedError as exc:
        _emit(_line(f"rejected: {exc}"), file=sys.stderr)
        return EXIT_REJECTED
    except NoProviderConfiguredError as exc:
        _emit(_line(f"error: {exc}"), file=sys.stderr)
        if args.env_file is None and os.path.isfile(_LOCAL_ENV_FILE):
            _emit(_ENV_FILE_HINT, file=sys.stderr)
        return EXIT_USAGE
    except (ConfigurationError, ValueError, TypeError, OSError) as exc:
        _emit(_line(f"error: {exc}"), file=sys.stderr)
        return EXIT_USAGE
    except ProviderError as exc:
        # With --format llm a model reads this, and a provider's words have no untrusted wrapper.
        detail = type(exc).__name__ if getattr(args, "format", None) == "llm" else exc
        _emit(_line(f"provider error: {detail}"), file=sys.stderr)
        return EXIT_PROVIDER
    except SeekRelayError as exc:
        _emit(_line(f"error: {exc}"), file=sys.stderr)
        return EXIT_PROVIDER
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
