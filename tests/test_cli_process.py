"""The CLI as a finished process: its exit code, stdout and stderr.

Some failures only show at this level: Python flushes stdout once more at exit, and sets
``sys.stderr`` to None when descriptor 2 is closed. Every case runs twice, with buffered output
and with ``PYTHONUNBUFFERED=1``, because a failed write surfaces at a different moment. Nothing
leaves the machine: a search that succeeds goes to a SearXNG stub on 127.0.0.1.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import IO, Any

import pytest

import seekrelay

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX descriptors and /bin/sh are needed"
)

_SRC = str(Path(seekrelay.__file__).resolve().parents[1])
_BUFFERING = pytest.mark.parametrize("unbuffered", [False, True], ids=["buffered", "unbuffered"])
_NOT_WRITTEN = "error: the output was not written: "
_STUB_TITLE = "Stub page"


class _SearXNGStub(BaseHTTPRequestHandler):
    """``/search`` answers with one result; under ``/down/`` the instance is unavailable."""

    def do_GET(self) -> None:
        if self.path.startswith("/down/"):
            self.send_error(503)
            return
        result = {"url": "https://example.org/a", "title": _STUB_TITLE, "content": "stub snippet"}
        body = json.dumps({"results": [result], "unresponsive_engines": []}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture(scope="module")
def searxng() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SearXNGStub)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@dataclass(frozen=True)
class _Done:
    code: int
    stdout: bytes
    stderr: str

    @property
    def err_lines(self) -> list[str]:
        return self.stderr.splitlines()


def _run(
    args: Sequence[str],
    tmp_path: Path,
    *,
    env: Mapping[str, str] | None = None,
    unbuffered: bool = False,
    stdout: int | IO[bytes] = subprocess.PIPE,
    stderr: int | IO[bytes] = subprocess.PIPE,
    close: int | None = None,
) -> _Done:
    """Run ``python -m seekrelay`` with a clean environment, in an empty directory.

    ``close`` starts the process with that descriptor closed, as the shell's ``>&-`` does.
    """
    command = [sys.executable, "-s", "-m", "seekrelay", *args]
    if close is not None:
        command = ["/bin/sh", "-c", f'exec "$@" {close}>&-', "sh", *command]
    full_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONPATH": _SRC}
    if unbuffered:
        full_env["PYTHONUNBUFFERED"] = "1"
    full_env.update(env or {})
    done = subprocess.run(
        command,
        env=full_env,
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        stdout=stdout,
        stderr=stderr,
        timeout=60,
        check=False,
    )
    return _Done(done.returncode, done.stdout or b"", (done.stderr or b"").decode())


def _commands(base_url: str) -> list[tuple[list[str], dict[str, str]]]:
    configured = {"SEARXNG_BASE_URL": base_url}
    return [
        (["providers"], configured),
        (["search", "stub query"], configured),
        (["--help"], {}),
        (["--version"], {}),
    ]


_COMMAND_IDS = ["providers", "search", "help", "version"]


# Output that cannot be written: exit code 4 everywhere.


@_BUFFERING
@pytest.mark.parametrize("command", range(4), ids=_COMMAND_IDS)
def test_closed_pipe_ends_with_code_4_and_no_message(
    searxng: str, tmp_path: Path, command: int, unbuffered: bool
) -> None:
    args, env = _commands(searxng)[command]
    read_end, write_end = os.pipe()
    os.close(read_end)  # the reader went away, as `| head` does
    try:
        done = _run(args, tmp_path, env=env, unbuffered=unbuffered, stdout=write_end)
    finally:
        os.close(write_end)
    assert done.code == 4
    assert done.stderr == ""  # no "Exception ignored", no traceback


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="needs /dev/full")
@_BUFFERING
@pytest.mark.parametrize("command", range(4), ids=_COMMAND_IDS)
def test_full_disk_ends_with_code_4_and_one_line(
    searxng: str, tmp_path: Path, command: int, unbuffered: bool
) -> None:
    args, env = _commands(searxng)[command]
    with open("/dev/full", "wb") as full:
        done = _run(args, tmp_path, env=env, unbuffered=unbuffered, stdout=full)
    assert done.code == 4
    assert len(done.err_lines) == 1
    assert done.err_lines[0].startswith(_NOT_WRITTEN)


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="needs /dev/full")
@_BUFFERING
@pytest.mark.parametrize("command", range(4), ids=_COMMAND_IDS)
def test_full_disk_for_both_streams_still_ends_with_code_4(
    searxng: str, tmp_path: Path, command: int, unbuffered: bool
) -> None:
    # Review of 0.4.1 (also in 0.4.0): the line about stdout failed on stderr as well, and
    # the flush of stderr at interpreter exit turned the code into 120.
    args, env = _commands(searxng)[command]
    with open("/dev/full", "wb") as full:
        done = _run(args, tmp_path, env=env, unbuffered=unbuffered, stdout=full, stderr=full)
    assert done.code == 4


@_BUFFERING
@pytest.mark.parametrize("command", range(4), ids=_COMMAND_IDS)
def test_closed_stdout_ends_with_code_4_and_one_line(
    searxng: str, tmp_path: Path, command: int, unbuffered: bool
) -> None:
    args, env = _commands(searxng)[command]
    done = _run(args, tmp_path, env=env, unbuffered=unbuffered, close=1)
    assert done.code == 4
    assert done.err_lines == [_NOT_WRITTEN + "standard output is closed"]


# A closed stderr: what was meant for it must not end up in stdout.


def _failing_commands(base_url: str) -> list[tuple[list[str], dict[str, str], int]]:
    return [
        # No provider configured ("local" left out: it needs no key when the extra is there).
        (["providers"], {"SEEKRELAY_PROVIDERS": "tavily,brave,exa,searxng"}, 2),
        (["search", "jobs for jane@corp.example"], {"SEARXNG_BASE_URL": base_url}, 3),
        (["no-such-command"], {}, 2),  # argparse's usage error
        (
            ["search", "stub query"],
            {"SEARXNG_BASE_URL": base_url + "/down", "SEEKRELAY_MAX_ATTEMPTS": "1"},
            1,
        ),
    ]


@_BUFFERING
@pytest.mark.parametrize("case", range(4), ids=["config", "pii", "usage", "provider"])
def test_closed_stderr_keeps_stdout_empty_and_the_code(
    searxng: str, tmp_path: Path, case: int, unbuffered: bool
) -> None:
    args, env, code = _failing_commands(searxng)[case]
    assert _run(args, tmp_path, env=env, unbuffered=unbuffered).code == code  # the same open
    done = _run(args, tmp_path, env=env, unbuffered=unbuffered, close=2)
    assert done.code == code
    assert done.stdout == b""


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="needs /dev/full")
@_BUFFERING
@pytest.mark.parametrize("case", range(4), ids=["config", "pii", "usage", "provider"])
def test_full_disk_on_stderr_keeps_stdout_empty_and_the_code(
    searxng: str, tmp_path: Path, case: int, unbuffered: bool
) -> None:
    args, env, code = _failing_commands(searxng)[case]
    with open("/dev/full", "wb") as full:
        done = _run(args, tmp_path, env=env, unbuffered=unbuffered, stderr=full)
    assert done.code == code  # not 120
    assert done.stdout == b""


# A broken proxy variable: a usage error that does not print the proxy address.


@_BUFFERING
@pytest.mark.parametrize("variable", ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "https_proxy"])
@pytest.mark.parametrize(
    "proxy",
    [
        "http://user:secret@proxy.example:port",
        "http://user:secret@[::1",
        "foo://user:secret@proxy.example:8080",
    ],
    ids=["bad-port", "bad-host", "unknown-scheme"],
)
def test_broken_proxy_is_one_line_without_the_address(
    searxng: str, tmp_path: Path, variable: str, proxy: str, unbuffered: bool
) -> None:
    env = {"SEARXNG_BASE_URL": searxng, variable: proxy}
    done = _run(["providers"], tmp_path, env=env, unbuffered=unbuffered)
    assert done.code == 2
    assert done.stdout == b""
    assert len(done.err_lines) == 1
    assert done.err_lines[0].startswith("error: cannot create the HTTP client")
    assert "proxy variables" in done.stderr
    for part in ("user", "secret", "proxy.example", "port", "::1", "8080"):
        assert part not in done.stderr


# Skipped providers: reported once.


@_BUFFERING
def test_providers_reports_a_named_skipped_provider_once(
    searxng: str, tmp_path: Path, unbuffered: bool
) -> None:
    env = {"SEEKRELAY_PROVIDERS": "searxng,exa", "SEARXNG_BASE_URL": searxng}
    done = _run(["providers"], tmp_path, env=env, unbuffered=unbuffered)
    assert done.code == 0
    assert done.stdout.decode() == "1. searxng\nskipped: exa (EXA_API_KEY is not set)\n"
    assert done.stderr == ""


@_BUFFERING
def test_all_named_providers_skipped_is_one_error_line(tmp_path: Path, unbuffered: bool) -> None:
    env = {"SEEKRELAY_PROVIDERS": "searxng,exa"}
    done = _run(["providers"], tmp_path, env=env, unbuffered=unbuffered)
    assert done.code == 2
    assert done.stdout == b""
    assert done.err_lines == [
        "error: No search provider is configured: searxng (SEARXNG_BASE_URL is not set), "
        "exa (EXA_API_KEY is not set)."
    ]


@_BUFFERING
def test_search_warns_once_about_a_named_skipped_provider(
    searxng: str, tmp_path: Path, unbuffered: bool
) -> None:
    env = {"SEARXNG_BASE_URL": searxng}
    done = _run(
        ["--providers", "searxng,exa", "search", "stub query"],
        tmp_path,
        env=env,
        unbuffered=unbuffered,
    )
    assert done.code == 0
    assert done.stdout.decode().startswith("[searxng] 1 results")
    assert _STUB_TITLE in done.stdout.decode()
    assert done.err_lines == ["WARNING seekrelay: provider exa skipped: EXA_API_KEY is not set"]


@_BUFFERING
def test_search_is_quiet_about_the_default_order(
    searxng: str, tmp_path: Path, unbuffered: bool
) -> None:
    done = _run(
        ["search", "stub query"],
        tmp_path,
        env={"SEARXNG_BASE_URL": searxng},
        unbuffered=unbuffered,
    )
    assert done.code == 0
    assert _STUB_TITLE in done.stdout.decode()
    assert done.stderr == ""  # INFO, shown only with -v


# --env-file with no file name.


@_BUFFERING
@pytest.mark.parametrize("name", ["", "  "], ids=["empty", "blank"])
def test_env_file_without_a_name_is_a_usage_error(
    searxng: str, tmp_path: Path, name: str, unbuffered: bool
) -> None:
    env = {"SEARXNG_BASE_URL": searxng}
    done = _run(["--env-file", name, "providers"], tmp_path, env=env, unbuffered=unbuffered)
    assert done.code == 2
    assert done.stdout == b""
    assert done.err_lines == ["error: --env-file needs a file name"]
