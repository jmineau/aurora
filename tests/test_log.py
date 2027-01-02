"""
What the server's log leaves out: places, addresses, numbers and tokens.

The formatter is tested on finished lines, as it writes them, and the set-up
once in a process of its own.
"""

import logging
import subprocess
import sys
import time

import httpx
import pytest

from opennight import main


def written(message, *args, exc_info=None) -> str:
    """Return the line the log would hold, without its time and level."""
    record = logging.LogRecord("x", logging.INFO, "", 0, message, args, exc_info)
    return main.PrivateFormatter("%(message)s").format(record)


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (
            '1.2.3.4:0 - "GET /api/public/places?q=O\'Brien%20St HTTP/1.1" 200',
            '1.2.3.4:0 - "GET /api/public/places?... HTTP/1.1" 200',
        ),
        (
            '1.2.3.4:0 - "POST /api/member/unsubscribe/Ab_c-1 HTTP/1.1" 204',
            '1.2.3.4:0 - "POST /api/member/unsubscribe/... HTTP/1.1" 204',
        ),
        (
            '1.2.3.4:0 - "GET /subscriptions/%2B15551234567 HTTP/1.1" 200',
            '1.2.3.4:0 - "GET /subscriptions/... HTTP/1.1" 200',
        ),
        (
            "Max retries exceeded with url: /search?q=12+Elm&format=json (Caused by X)",
            "Max retries exceeded with url: /search?... (Caused by X)",
        ),
        ("{'kim.b@example.com': (550, b'no')}", "{'k...@example.com': (550, b'no')}"),
        ("reply from o'brien@example.com: Y", "reply from o...@example.com: Y"),
        ("SMS opt-out from +15551234567: 2", "SMS opt-out from ...4567: 2"),
        (
            "conversation legacy:66666666-7777-4888-9999-aaaaaaaaaaaa.",
            "conversation legacy:...aaaa.",
        ),
        # Nothing here is private.
        (
            '1.2.3.4:0 - "PATCH /api/member/subscriptions/3 HTTP/1.1" 200',
            '1.2.3.4:0 - "PATCH /api/member/subscriptions/3 HTTP/1.1" 200',
        ),
        (
            "sub=3  score=41.0  alert=True  drive=75min",
            "sub=3  score=41.0  alert=True  drive=75min",
        ),
    ],
)
def test_a_line_is_written_without_what_is_private(message, expected):
    assert written("%s", message) == expected


def test_a_traceback_is_written_without_the_coordinates():
    request = httpx.Request("GET", "https://api.example.com/v1?latitude=41.7123")
    try:
        httpx.Response(429, request=request).raise_for_status()
    except httpx.HTTPStatusError:
        line = written(
            "Error processing subscription id=%d", 3, exc_info=sys.exc_info()
        )
    assert "HTTPStatusError" in line and "https://api.example.com/v1?..." in line
    assert "41.7123" not in line


def test_a_very_long_path_does_not_hold_up_the_server():
    start = time.perf_counter()
    written("%s", "a" * 60_000)
    written("%s", "1a.-" * 15_000)
    written("%s", "a'" * 30_000)
    assert time.perf_counter() - start < 0.5


def test_the_server_logs_through_the_formatter():
    """In a process of its own: here pytest has handlers on the root logger."""
    code = (
        "import logging, uvicorn\n"
        "from opennight import main\n"
        "uvicorn.run = lambda app, **kw: uvicorn.Config(app, **kw)\n"
        "main.start([])\n"
        "logging.getLogger('uvicorn.access').info('GET /places?q=secret')\n"
        "logging.getLogger('httpx').info('GET https://example.com/secret')\n"
    )
    ran = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60
    )
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout == ""
    assert ran.stderr.count("GET /places?...") == 1
    assert "secret" not in ran.stderr
