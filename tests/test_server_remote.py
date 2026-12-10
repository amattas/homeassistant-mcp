"""Tests for src.server_remote: path-secret auth, bind policy, headers, logs.

Hermetic: the key, salt and Home Assistant settings are generated per run, service
initialization is replaced by a recorder (no Home Assistant connection, no network),
and tests/conftest.py keeps .env files from being read.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import urllib.parse
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient
from uvicorn.importer import ImportFromStringError, import_from_string

from src import log_redaction, server_remote
from src._version import __version__

# Throwaway secrets, generated per run; the hash is computed here independently.
KEY = "k" + secrets.token_hex(16) + "-_" + secrets.token_hex(4)
SALT = secrets.token_hex(12)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


HASH = sha256_hex(SALT + KEY)
MCP_PATH = f"/app/{KEY}/{HASH}/mcp"
HEALTH = "/app/health"
# Dummy Home Assistant settings: .invalid never resolves, and nothing connects anyway.
HA_URL = f"http://ha-{secrets.token_hex(6)}.invalid:8123"
HA_TOKEN = "t" + secrets.token_urlsafe(48)
SERVER_NAME = "HomeAssistantMCP"
R = "[REDACTED]"

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}

EXPECTED_SECURITY_HEADERS = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "x-xss-protection": "1; mode=block",
    "referrer-policy": "no-referrer",
    "cache-control": "no-store, no-cache, must-revalidate, private",
    "content-security-policy": "default-src 'none'",
}
_SERVER_ENV = ("MCP_API_KEY", "MD5_SALT", "HOST", "PORT", "DEBUG")


def _runs(secret: str, length: int = 12) -> set[str]:
    folded = secret.casefold()
    return {folded[i : i + length] for i in range(len(folded) - length + 1)}


SECRET_RUNS = _runs(KEY) | _runs(HASH) | _runs(HA_TOKEN)


def assert_no_secret_runs(text: str) -> None:
    """No 12-character run of the key, hash or token, in any case or up to 3 decodes."""
    forms = [text]
    for _ in range(3):
        forms.append(urllib.parse.unquote(forms[-1]))
    for form in forms:
        folded = form.casefold()
        assert not [run for run in SECRET_RUNS if run in folded], form


@pytest.fixture(autouse=True)
def hermetic_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (*_SERVER_ENV, "DATABASE_URL", "CACHE_BACKEND"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HA_URL", HA_URL)
    monkeypatch.setenv("HA_TOKEN", HA_TOKEN)


@pytest.fixture(autouse=True)
def init_calls(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Replace service initialization (a Home Assistant connection) with a recorder."""
    calls: list[int] = []
    monkeypatch.setattr(server_remote, "_initialize_services", lambda: calls.append(1))
    monkeypatch.setattr(server_remote, "_services_initialized", False)
    return calls


@pytest.fixture(autouse=True)
def tarpit_calls(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Replace the tarpit sleep with a recorder: no delay, but every call is seen."""
    calls: list[float] = []

    async def record(seconds: float) -> None:
        calls.append(seconds)

    monkeypatch.setattr(server_remote, "_sleep", record)
    return calls


# tests/conftest.py gives every test a fresh, uninstalled log redaction filter.


@contextmanager
def running(
    api_key: str | None = KEY,
    salt: str = SALT,
    host: str = "0.0.0.0",
    base_url: str = "http://testserver",
) -> Iterator[TestClient]:
    app = server_remote.create_app(api_key, salt, host=host)
    with TestClient(app, base_url=base_url, raise_server_exceptions=False) as client:
        yield client


def assert_no_secrets(response: Any) -> None:
    exposed = response.text + repr(response.headers.multi_items())
    for secret in (KEY, HASH, HASH[:8], HA_URL, HA_TOKEN):
        assert secret not in exposed
    assert "location" not in response.headers


def assert_security_headers(response: Any) -> None:
    for name, value in EXPECTED_SECURITY_HEADERS.items():
        assert response.headers.get(name) == value, name
    assert "server" not in response.headers
    assert "x-powered-by" not in response.headers


@pytest.mark.parametrize(
    ("server_salt", "client_salt", "status"),
    [
        ("", "", 200),
        (SALT, SALT, 200),
        (SALT, "", 404),
        ("", SALT, 404),
        (SALT, SALT + "x", 404),
    ],
    ids=["unsalted", "salted", "salt-dropped", "salt-added", "salt-changed"],
)
def test_salt_is_part_of_the_path_secret(
    tarpit_calls: list[float], server_salt: str, client_salt: str, status: int
) -> None:
    path = f"/app/{KEY}/{sha256_hex(client_salt + KEY)}/mcp"
    with running(salt=server_salt) as client:
        response = client.post(path, json=INITIALIZE, headers=MCP_HEADERS)
    assert response.status_code == status
    assert (SERVER_NAME in response.text) is (status == 200)
    assert tarpit_calls == ([] if status == 200 else [30.0])
    assert server_remote.compute_api_key_hash(KEY, server_salt) == sha256_hex(
        server_salt + KEY
    )


@pytest.mark.parametrize(
    ("method", "path", "status", "tarpitted"),
    [
        ("POST", MCP_PATH, 200, False),
        ("POST", f"/app/wrong-key-0123456789/{HASH}/mcp", 404, True),
        ("POST", f"/app/{KEY}/{'0' * 64}/mcp", 404, True),
        ("POST", f"/app/{KEY}/{HASH.upper()}/mcp", 404, True),
        ("POST", f"/app/{HASH}/{KEY}/mcp", 404, True),
        ("POST", f"/app/{KEY}/mcp", 404, True),
        ("POST", f"/app/{KEY}/{HASH}", 404, True),
        ("POST", "/app/", 404, True),
        ("GET", "/app/health/", 404, True),
        ("POST", f"{MCP_PATH}/", 404, False),
        ("POST", "/mcp", 404, False),
        ("GET", "/", 404, False),
    ],
    ids=[
        "valid",
        "wrong-key",
        "wrong-hash",
        "hash-uppercase",
        "swapped",
        "missing-hash",
        "prefix-without-slash-no-redirect",
        "app-root",
        "health-slash-no-redirect",
        "mcp-slash-no-redirect",
        "unauthenticated-endpoint-absent",
        "root",
    ],
)
def test_routing_auth_and_response_hygiene(
    tarpit_calls: list[float],
    init_calls: list[int],
    method: str,
    path: str,
    status: int,
    tarpitted: bool,
) -> None:
    with running() as client:
        response = client.request(method, path, json=INITIALIZE, headers=MCP_HEADERS)
    assert response.status_code == status
    assert tarpit_calls == ([30.0] if tarpitted else [])
    assert_security_headers(response)
    assert_no_secrets(response)
    if status == 200:
        assert SERVER_NAME in response.text
    if tarpitted:
        assert response.content == b""
    # Home Assistant is contacted only for requests that carry the path secret.
    assert init_calls == ([1] if path.startswith(f"/app/{KEY}/{HASH}/") else [])


@pytest.mark.parametrize(
    ("api_key", "host"),
    [(KEY, "0.0.0.0"), (None, "127.0.0.1")],
    ids=["keyed", "no-key"],
)
def test_health_is_public_and_minimal(
    tarpit_calls: list[float], init_calls: list[int], api_key: str | None, host: str
) -> None:
    with running(api_key=api_key, host=host) as client:
        response = client.get("/app/health")
    assert response.status_code == 200
    assert response.json() == {
        "status": "healthy",
        "server": SERVER_NAME,
        "version": __version__,
    }
    assert_security_headers(response)
    assert_no_secrets(response)
    assert "8123" not in response.text
    assert tarpit_calls == []
    assert init_calls == []


@pytest.mark.parametrize(
    ("api_key", "outcome"),
    [
        ("bad/key-0123456789abcdef", "exit"),
        ("has space-0123456789abcdef", "exit"),
        ("dots.key.0123456789abcdef", "exit"),
        ("pct%2e%2e0123456789abcdef", "exit"),
        ("newline0123456789abcdef\n", "exit"),
        ("unicodeé-0123456789abcdef", "exit"),
        ("arabic-digit٣-0123456789abcdef", "exit"),
        ("fullwidthＡ-0123456789abcdef", "exit"),
        ("---___", "exit"),
        ("short-key", "warn"),
        (KEY, "ok"),
    ],
    ids=[
        "slash",
        "space",
        "dots",
        "percent",
        "trailing-newline",
        "non-ascii-letter",
        "non-ascii-digit",
        "fullwidth-letter",
        "no-alnum",
        "short",
        "valid",
    ],
)
def test_api_key_validation(
    caplog: pytest.LogCaptureFixture, api_key: str, outcome: str
) -> None:
    with caplog.at_level(logging.INFO, logger=server_remote.logger.name):
        if outcome == "exit":
            with pytest.raises(SystemExit) as exc:
                server_remote.create_app(api_key, SALT, host="0.0.0.0")
            message = str(exc.value.code)
            assert "MCP_API_KEY" in message
            assert api_key.strip() not in message
        else:
            server_remote.create_app(api_key, SALT, host="0.0.0.0")
    assert ("too short" in caplog.text) is (outcome == "warn")
    assert api_key.strip() not in caplog.text


@pytest.mark.parametrize(
    ("api_key", "host", "mcp_status"),
    [
        (None, "0.0.0.0", None),
        (None, "::", None),
        (None, "192.168.1.10", None),
        (None, "example.com", None),
        ("", "0.0.0.0", None),
        # Only spellings that bind as given count as loopback (run() normalises
        # HOST first, see test_run_reads_env_and_never_logs_secrets).
        (None, "[::1]", None),
        (None, "LOCALHOST", None),
        (None, "::ffff:127.0.0.1", None),
        (None, "::1%lo0", None),
        (None, "127.0.0.1", 200),
        (None, "127.8.9.10", 200),
        (None, "::1", 200),
        (None, "localhost", 200),
        (KEY, "0.0.0.0", 404),
    ],
    ids=[
        "no-key-any-v4",
        "no-key-any-v6",
        "no-key-lan",
        "no-key-hostname",
        "empty-key-any",
        "no-key-v6-bracketed",
        "no-key-localhost-uppercase",
        "no-key-v4-mapped",
        "no-key-v6-scoped",
        "no-key-v4-loopback",
        "no-key-v4-loopback-range",
        "no-key-v6-loopback",
        "no-key-localhost",
        "key-any",
    ],
)
def test_bind_policy_without_key_is_loopback_only(
    caplog: pytest.LogCaptureFixture,
    api_key: str | None,
    host: str,
    mcp_status: int | None,
) -> None:
    if mcp_status is None:
        with pytest.raises(SystemExit) as exc:
            server_remote.create_app(api_key, SALT, host=host)
        message = str(exc.value.code)
        assert "MCP_API_KEY" in message and host in message
        return
    with (
        caplog.at_level(logging.WARNING),
        running(api_key=api_key, host=host) as client,
    ):
        response = client.post("/mcp", json=INITIALIZE, headers=MCP_HEADERS)
    assert response.status_code == mcp_status
    assert ("UNAUTHENTICATED" in caplog.text) is (api_key is None)
    if mcp_status == 200:
        assert SERVER_NAME in response.text
        assert_security_headers(response)


@pytest.mark.parametrize(
    ("api_key", "path", "headers", "status"),
    [
        (None, "/mcp", {"Host": "127.0.0.1:8080"}, 200),
        (
            None,
            "/mcp",
            {"Host": "localhost:8080", "Origin": "http://localhost:3000"},
            200,
        ),
        (None, "/favicon.ico", {"Host": "127.0.0.1:8080"}, 404),
        (None, "/mcp", {"Host": "attacker.example"}, 421),
        (
            None,
            "/mcp",
            {"Host": "127.0.0.1:8080", "Origin": "https://attacker.example"},
            403,
        ),
        (None, "/favicon.ico", {"Host": "attacker.example"}, 421),
        (
            None,
            "/favicon.ico",
            {"Host": "127.0.0.1:8080", "Origin": "https://attacker.example"},
            403,
        ),
        # The guard wraps the whole keyless app: health and the 404 handler too.
        (None, HEALTH, {"Host": "127.0.0.1:8080"}, 200),
        (None, HEALTH, {"Host": "attacker.example"}, 421),
        (
            None,
            HEALTH,
            {"Host": "127.0.0.1:8080", "Origin": "https://attacker.example"},
            403,
        ),
        # A keyed server behind a local reverse proxy keeps the public Host header
        (KEY, MCP_PATH, {"Host": "mcp.example.com"}, 200),
        (
            KEY,
            HEALTH,
            {"Host": "mcp.example.com", "Origin": "https://attacker.example"},
            200,
        ),
    ],
    ids=[
        "loopback-host",
        "loopback-origin",
        "loopback-other-path",
        "rebound-host",
        "foreign-origin",
        "rebound-host-other-path",
        "foreign-origin-other-path",
        "health-loopback-host",
        "health-rebound-host",
        "health-foreign-origin",
        "keyed-proxied",
        "keyed-health-public",
    ],
)
def test_loopback_host_origin_guard_only_without_key(
    init_calls: list[int],
    api_key: str | None,
    path: str,
    headers: dict[str, str],
    status: int,
) -> None:
    # TestClient's scope["server"] is ("testserver", 80), not loopback: only a guard
    # that does not depend on it ("strict", the fleet standard) rejects these.
    with running(api_key=api_key, host="127.0.0.1") as client:
        response = client.request(
            "GET" if path == HEALTH else "POST",
            path,
            json=None if path == HEALTH else INITIALIZE,
            headers={**MCP_HEADERS, **headers},
        )
    assert response.status_code == status
    assert_security_headers(response)
    # A request the guard rejects never makes the server contact Home Assistant,
    # and health never does.
    assert init_calls == ([] if status in (403, 421) or path == HEALTH else [1])


@pytest.mark.parametrize(
    ("api_key", "path"), [(KEY, MCP_PATH), (None, "/mcp")], ids=["keyed", "no-key"]
)
def test_failed_initialization_is_503_and_retried(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    api_key: str | None,
    path: str,
) -> None:
    detail = "init-detail-" + secrets.token_hex(8)
    calls: list[int] = []

    def flaky() -> None:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError(f"{detail} {HA_URL} {HA_TOKEN}")

    monkeypatch.setattr(server_remote, "_initialize_services", flaky)
    caplog.set_level(logging.INFO)
    with running(
        api_key=api_key, host="127.0.0.1", base_url="http://127.0.0.1:8080"
    ) as client:
        failed = client.post(path, json=INITIALIZE, headers=MCP_HEADERS)
        retried = client.post(path, json=INITIALIZE, headers=MCP_HEADERS)
    assert failed.status_code == 503
    assert failed.content == b""
    assert_security_headers(failed)
    assert retried.status_code == 200 and SERVER_NAME in retried.text
    assert calls == [1, 1]
    # The log names the exception type only: its text can carry the HA URL or token.
    assert "RuntimeError" in caplog.text
    for text in (detail, HA_URL, HA_TOKEN, "Traceback"):
        assert text not in caplog.text


def test_no_importable_app_bypasses_the_bind_check() -> None:
    # `uvicorn src.server_remote:app --host 0.0.0.0` must not find an app to serve...
    with pytest.raises(ImportFromStringError):
        import_from_string("src.server_remote:app")
    # ...and `uvicorn --factory src.server_remote:create_app` cannot build one.
    with pytest.raises(TypeError):
        server_remote.create_app()  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "configured",
    [True, False],
    # Without HA_URL no service is built, so only the entry point registers the token.
    ids=["ha-configured", "token-only"],
)
def test_stdio_entry_point_is_stdio_only_and_redacts(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, configured: bool
) -> None:
    # `python -m src.server` must never serve HTTP, whatever FASTMCP_TRANSPORT /
    # FASTMCP_HOST say (in the environment or a .env file it loads).
    import runpy

    import fastmcp
    from fastmcp import FastMCP

    monkeypatch.setattr(fastmcp.settings, "transport", "http")
    monkeypatch.setenv("FASTMCP_TRANSPORT", "http")
    monkeypatch.setenv("FASTMCP_HOST", "0.0.0.0")
    # Home Assistant on a port nothing listens on (picked by the OS, then closed):
    # its connection test fails at once, and the URL carries credentials, a path
    # and a query (neither of which can work; both are warned about).
    user, password = "hauser" + secrets.token_hex(4), "pw" + secrets.token_hex(8)
    prefix, query_value = "/p" + secrets.token_hex(8), "q" + secrets.token_hex(8)
    with socket.socket() as spare:
        spare.bind(("127.0.0.1", 0))
        port = spare.getsockname()[1]
    # A 7-character value is too short to register alone; the whole query is not.
    short_pair = "pin=" + secrets.token_hex(4)[:7]
    query = f"key={query_value}&{short_pair}"
    ha_url = f"http://{user}:{password}@127.0.0.1:{port}{prefix}?{query}"
    if configured:
        monkeypatch.setenv("HA_URL", ha_url)
    else:
        monkeypatch.delenv("HA_URL")
    caplog.set_level(logging.DEBUG)
    started: list[str] = []

    async def stdio(self: Any, *args: Any, **kwargs: Any) -> None:
        started.append("stdio")

    async def http(self: Any, *args: Any, **kwargs: Any) -> None:
        started.append(f"http {kwargs.get('transport')}")

    monkeypatch.setattr(FastMCP, "run_stdio_async", stdio)
    monkeypatch.setattr(FastMCP, "run_http_async", http)
    # Executed as `python -m src.server` would: a fresh __main__, not the imported one.
    monkeypatch.delitem(sys.modules, "src.server")
    runpy.run_module("src.server", run_name="__main__")
    assert started == ["stdio"]
    # The stdio server redacts the HA secrets from every log record, as the HTTP
    # server does: its own startup lines and any later record on any logger.
    expected = "connection test failed" if configured else "not configured"
    assert expected in caplog.text
    warnings = ("must not contain credentials", "must not contain a query")
    for warning in warnings:  # each said once, naming no value
        assert caplog.text.count(warning) == (1 if configured else 0)
    secrets_known = (
        (ha_url, user, password, prefix, query, query_value, HA_TOKEN)
        if configured
        else (HA_TOKEN,)
    )
    for secret in secrets_known:  # one record each: no masking by a longer neighbour
        logging.getLogger("src.probe").warning("value %s", secret)
        assert secret not in caplog.text
    if configured:  # the query as a whole, so its short value goes with it
        assert short_pair not in caplog.text


@pytest.mark.parametrize(
    ("env", "host", "port", "url"),
    [
        (
            {"MCP_API_KEY": KEY, "MD5_SALT": SALT},
            "0.0.0.0",
            8080,
            "http://0.0.0.0:8080/app/",
        ),
        (
            {"HOST": "127.0.0.1", "PORT": "9001"},
            "127.0.0.1",
            9001,
            "http://127.0.0.1:9001/mcp",
        ),
        ({"HOST": "[::1]", "PORT": "9001"}, "::1", 9001, "http://[::1]:9001/mcp"),
        (
            {"HOST": " LOCALHOST ", "PORT": "9001"},
            "localhost",
            9001,
            "http://localhost:9001/mcp",
        ),
    ],
    ids=["keyed-defaults", "no-key-loopback", "no-key-v6-bracketed", "no-key-upper"],
)
def test_run_reads_env_and_never_logs_secrets(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    env: dict[str, str],
    host: str,
    port: int,
    url: str,
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        server_remote.uvicorn, "run", lambda app, **kwargs: calls.append(kwargs)
    )
    # The bind pre-check is exercised in test_entry_point_refuses_to_start; here
    # it only records, so no fixed port is ever bound.
    checked: list[tuple[str, int]] = []
    monkeypatch.setattr(
        server_remote, "_check_bindable", lambda h, p: checked.append((h, p))
    )
    caplog.set_level(logging.INFO)
    server_remote.run()
    # A stray record on any logger after startup, through the root handlers, with
    # every secret this server knows (the path secret only exists with a key).
    known = (MCP_PATH, HA_TOKEN) if "MCP_API_KEY" in env else (HA_TOKEN,)
    logging.getLogger("src.probe").warning("request with %s", " ".join(known))
    [kwargs] = calls
    assert (kwargs["host"], kwargs["port"]) == (host, port)
    assert checked == [(host, port)]
    assert url in caplog.text
    assert (kwargs["loop"], kwargs["http"]) == ("uvloop", "httptools")
    assert kwargs["access_log"] is False
    assert kwargs["server_header"] is False
    assert "/mcp" in caplog.text  # the endpoint is announced...
    assert_no_secret_runs(caplog.text)  # ...without the key, hash or token


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, "MCP_API_KEY is not set"),
        ({"HOST": "10.1.2.3", "MCP_API_KEY": ""}, "MCP_API_KEY is not set"),
        ({"MCP_API_KEY": "bad/key-0123456789abcdef"}, "invalid characters"),
        ({"MCP_API_KEY": KEY, "PORT": "eighty"}, "PORT"),
        ({"HOST": "::ffff:127.0.0.1"}, "MCP_API_KEY is not set"),
        # A loopback HOST that cannot be bound: the same exit 1, not uvicorn's 3.
        ({"HOST": "127.0.0.1", "PORT": "{busy}"}, "Cannot listen on"),
        # A DNS label over 63 characters fails IDNA encoding before any lookup.
        ({"MCP_API_KEY": KEY, "HOST": "a" * 64 + ".example"}, "Cannot listen on"),
    ],
    ids=[
        "no-key-default-host",
        "empty-key-lan",
        "bad-key",
        "bad-port",
        "no-key-v4-mapped",
        "port-in-use",
        "host-label-too-long",
    ],
)
def test_entry_point_refuses_to_start(
    tmp_path: Path, env: dict[str, str], expected: str
) -> None:
    child_env = {
        name: value
        for name, value in os.environ.items()
        if name not in _SERVER_ENV and not name.startswith("HA_")
    }
    # The working tree's src, run from an empty directory: no .env file to find.
    child_env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    child_env.update(HA_URL=HA_URL, HA_TOKEN=HA_TOKEN, **env)
    # "{busy}": a port this test holds open (picked by the OS, never a fixed one).
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        if child_env.get("PORT") == "{busy}":
            child_env["PORT"] = str(busy.getsockname()[1])
        elif "PORT" not in env:
            # Never the fixed default: if a refusal regressed, the child would
            # otherwise serve on 8080 until the timeout.
            with socket.socket() as spare:
                spare.bind(("127.0.0.1", 0))
                child_env["PORT"] = str(spare.getsockname()[1])
        result = subprocess.run(
            [sys.executable, "-m", "src.server_remote"],
            check=False,
            cwd=tmp_path,
            env=child_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
    assert result.returncode == 1
    assert expected in result.stderr
    assert "Traceback" not in result.stderr
    if expected == "MCP_API_KEY is not set":
        # The refusal says how to fix it.
        assert "127.0.0.1" in result.stderr and "HOST" in result.stderr
    assert_no_secret_runs(result.stderr)


def _encoded(text: str) -> str:
    return "".join(f"%{b:02x}" for b in text.encode())


@pytest.mark.parametrize(
    ("handler_logger", "name"),
    [
        ("fastmcp", "fastmcp"),
        ("fastmcp", "fastmcp.server.http"),
        ("uvicorn", "uvicorn.access"),
    ],
    ids=["fastmcp", "fastmcp-child", "uvicorn-access"],
)
def test_every_log_record_is_redacted(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    handler_logger: str,
    name: str,
) -> None:
    # Loggers that do not propagate to the root (fastmcp's, uvicorn's) and handlers
    # added after startup must never see the key, the hash or the HA token.
    server_remote.create_app(KEY, SALT, host="0.0.0.0")
    parent = logging.getLogger(handler_logger)
    monkeypatch.setattr(parent, "propagate", False)
    stream = io.StringIO()
    late = logging.StreamHandler(stream)
    late.setFormatter(logging.Formatter("%(name)s %(message)s"))
    parent.addHandler(late)
    logger = logging.getLogger(name)
    try:
        logger.warning("request for %s", MCP_PATH)
        logger.warning("raw %s", MCP_PATH.encode())
        logger.warning(f"inline {MCP_PATH} with token {HA_TOKEN}")
        logger.warning("%r", {"path": _encoded(MCP_PATH)})
        # uvicorn's access line: only /app/health may be printed as the target, so
        # a near-miss of the key (all but one character) never reaches the log.
        logger.warning(
            '%s - "%s %s HTTP/%s" %d', "1.2.3.4:5", "POST", MCP_PATH[:-5], "1.1", 404
        )
        try:
            raise RuntimeError(f"failed on {MCP_PATH} with Bearer {HA_TOKEN}")
        except RuntimeError:
            logger.exception("handler crashed")
    finally:
        parent.removeHandler(late)
    late_text = stream.getvalue()
    assert late_text.count(R) >= 7, late_text
    assert "Traceback" in late_text  # the traceback is kept, masked
    # FastMCP's own (Rich) handlers write to stderr.
    for text in (late_text, capsys.readouterr().err):
        assert_no_secret_runs(text)


def test_redaction_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    server_remote.create_app(KEY, SALT, host="0.0.0.0")

    class Broken:
        def filter(self, record: logging.LogRecord) -> bool:
            raise ValueError("redaction bug")

    monkeypatch.setattr(log_redaction, "_redacting_filter", Broken())
    logger = logging.getLogger("src.probe.broken")
    monkeypatch.setattr(logger, "propagate", False)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    logger.addHandler(handler)
    try:
        try:
            raise RuntimeError(MCP_PATH)
        except RuntimeError:
            logger.exception("request for %s", MCP_PATH)
    finally:
        logger.removeHandler(handler)
    assert stream.getvalue() == "[log record dropped: redaction failed]\n"


class _Unprintable:
    def __str__(self) -> str:
        raise RuntimeError("no text")

    __repr__ = __str__


def _emit_stack(logger: logging.Logger) -> None:
    # A stack dump that carries the path secret (as it would through a frame repr).
    record = logger.makeRecord(
        logger.name,
        logging.WARNING,
        __file__,
        1,
        "with stack",
        (),
        None,
        sinfo=f"Stack (most recent call last):\n  request {MCP_PATH}",
    )
    logger.handle(record)


@pytest.mark.parametrize(
    ("emit", "expected"),
    [
        (lambda log: log.warning("payload %s", {"path": ["a", "b"]}), "['a', 'b']"),
        (
            lambda log: log.warning(
                '%s - "%s %s HTTP/%s" %d', "c:1", "GET", ["x"], "1.1", 200
            ),
            '"GET [REDACTED] HTTP/1.1" 200',
        ),
        (lambda log: log.warning("%s", {"path": "/docs/readme"}), "/docs/readme"),
        (lambda log: log.warning("%s", {"path": MCP_PATH}), R),
        (
            lambda log: log.warning(
                "%s", {"type": "http", "path": MCP_PATH[:-5], "query_string": b"q=1"}
            ),
            "'path': '[REDACTED]'",
        ),
        (lambda log: log.warning(_Unprintable()), "unprintable"),
        (_emit_stack, "Stack (most recent call last)"),
    ],
    ids=[
        "unhashable-value",
        "access-line-unhashable-target",
        "dict-with-path-no-secret",
        "dict-with-path-secret",
        "asgi-scope-near-miss",
        "msg-str-raises",
        "stack-info-secret",
    ],
)
def test_redaction_is_total_over_odd_records(
    monkeypatch: pytest.MonkeyPatch, emit: Any, expected: str
) -> None:
    server_remote.create_app(KEY, SALT, host="0.0.0.0")
    logger = logging.getLogger("src.probe.odd")
    monkeypatch.setattr(logger, "propagate", False)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    logger.addHandler(handler)
    try:
        emit(logger)
    finally:
        logger.removeHandler(handler)
    text = stream.getvalue()
    assert "dropped" not in text
    assert expected in text, text
    assert_no_secret_runs(text)


@pytest.mark.parametrize(
    ("token", "redacted"),
    [
        ("tt", False),
        (secrets.token_hex(4)[:7], False),
        (secrets.token_hex(4), True),
    ],
    ids=["2-chars", "7-chars", "8-chars"],
)
def test_secrets_shorter_than_8_characters_are_not_redacted(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    token: str,
    redacted: bool,
) -> None:
    # A very short value would mask ordinary text ("tt" inside "http"); a real HA
    # token is ~180 characters and the hash 64, so 8 is far below any real secret.
    monkeypatch.setenv("HA_TOKEN", token)
    caplog.set_level(logging.INFO)
    server_remote.create_app(None, host="127.0.0.1")
    logging.getLogger("src.probe").warning("GET http://ha.test token=%s", token)
    [line] = [r.getMessage() for r in caplog.records if r.name == "src.probe"]
    assert "GET http://ha.test token=" in line
    assert line.endswith(R if redacted else token)
    warned = "HA_TOKEN is shorter than 8 characters" in caplog.text
    assert warned is not redacted


def test_debug_logging_never_logs_response_bodies(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    marker = "body-" + secrets.token_hex(8)

    def debug_body_probe() -> str:
        return marker

    monkeypatch.setenv("DEBUG", "true")
    caplog.set_level(logging.DEBUG)
    # fastmcp's loggers do not propagate to the root: capture them as well.
    fastmcp_logger = logging.getLogger("fastmcp")
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setLevel(logging.DEBUG)
    fastmcp_logger.addHandler(handler)
    levels = {
        name: logger.level
        for name, logger in logging.root.manager.loggerDict.items()
        if isinstance(logger, logging.Logger)
    }
    server_remote.mcp.add_tool(debug_body_probe)
    try:
        server_remote._configure_logging()
        with running() as client:
            response = client.post(
                MCP_PATH,
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "debug_body_probe", "arguments": {}},
                },
                headers=MCP_HEADERS,
            )
    finally:
        server_remote.mcp.local_provider.remove_tool("debug_body_probe")
        fastmcp_logger.removeHandler(handler)
        for name, level in levels.items():
            logging.getLogger(name).setLevel(level)
    assert marker in response.text  # the body was produced...
    assert marker not in caplog.text  # ...and never logged
    assert marker not in stream.getvalue()


def test_docker_healthcheck_follows_port() -> None:
    dockerfile = (Path(__file__).resolve().parent.parent / "Dockerfile").read_text()
    match = re.search(r'HEALTHCHECK[^\n]*\\\n\s*CMD python -c "([^"]+)"', dockerfile)
    assert match, "HEALTHCHECK python -c probe not found"
    code = match.group(1)
    # Checked first, so this test never probes a fixed port on this machine.
    assert "PORT" in code

    class Health(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200 if self.path == "/app/health" else 404)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    def probe(port: int) -> int:
        result = subprocess.run(
            [sys.executable, "-c", code],
            check=False,
            env={**os.environ, "PORT": str(port)},
            capture_output=True,
            timeout=30,
        )
        return result.returncode

    server = ThreadingHTTPServer(("127.0.0.1", 0), Health)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        healthy = probe(port)
    finally:
        server.shutdown()
        server.server_close()
    assert healthy == 0
    assert probe(port) != 0  # nothing listens there any more
