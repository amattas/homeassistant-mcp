#!/usr/bin/env python3
"""Home Assistant MCP remote server: streamable HTTP with path-secret authentication.

Run with ``python -m src.server_remote``. With ``MCP_API_KEY`` set, MCP is served only
at ``/app/{MCP_API_KEY}/{sha256(MD5_SALT + MCP_API_KEY)}/mcp``; ``/app/health`` is
public. Without a key the server is unauthenticated at ``/mcp`` and refuses to start
unless it binds a loopback address.

Only this entry point applies the authentication and bind checks: nothing in this
module builds an app at import time. Designed to run behind a TLS-terminating gateway.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
import os
import re
import socket

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import Response
from fastmcp.server.http import HostOriginGuardMiddleware
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ._version import __version__
from .log_redaction import HEALTH_PATH, MIN_REDACTED_LENGTH, REDACTED, register_secrets
from .server import mcp
from .services.homeassistant import register_ha_secrets

logger = logging.getLogger(__name__)

# Binding to all interfaces is the container default; HOST overrides it. The literal
# has its own line: bandit checks every string on a `nosec B104` line.
DEFAULT_HOST = "0.0.0.0"  # nosec B104
DEFAULT_PORT = 8080
# Delay before answering a 404 under /app/ (anti-brute-force).
TARPIT_SECONDS: float = 30.0
# Indirection so tests can observe the tarpit without waiting for it.
_sleep = asyncio.sleep

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "X-XSS-Protection": "1; mode=block",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store, no-cache, must-revalidate, private",
    "Content-Security-Policy": "default-src 'none'",
}
_STRIPPED_HEADERS = ("server", "x-powered-by")

# ASCII letters and digits, '-' and '_', with at least one letter or digit.
_API_KEY_PATTERN = re.compile(r"[A-Za-z0-9_-]*[A-Za-z0-9][A-Za-z0-9_-]*")
_MIN_KEY_LENGTH = 16


def compute_api_key_hash(api_key: str, md5_salt: str = "") -> str:
    """Hex SHA-256 of ``MD5_SALT + key`` (of the key alone without a salt).

    The variable is called MD5_SALT for compatibility with the sibling servers;
    no MD5 is involved.
    """
    return hashlib.sha256(f"{md5_salt}{api_key}".encode()).hexdigest()


def validate_api_key(api_key: str) -> None:
    """Exit unless the key is ASCII ``[A-Za-z0-9_-]`` only; warn on short keys.

    ``fullmatch`` (not ``match`` with ``$``) so a trailing newline is rejected. The
    message never echoes the key.
    """
    if not _API_KEY_PATTERN.fullmatch(api_key):
        raise SystemExit(
            "MCP_API_KEY contains invalid characters. Use only ASCII letters, digits, "
            "'-' and '_' (for example: openssl rand -hex 32)."
        )
    if len(api_key) < _MIN_KEY_LENGTH:
        logger.warning(
            "MCP_API_KEY is too short. Use at least 32 random characters "
            "(for example: openssl rand -hex 32)."
        )


def normalize_host(host: str) -> str:
    """HOST as it will be bound: trimmed, lowercased, one surrounding [] pair removed.

    The brackets are removed whatever they hold (``[localhost]`` becomes
    ``localhost``); the loopback check and the bind then see the same string.

    ``[::1]`` and ``LOCALHOST`` are spellings people use but getaddrinfo does not
    resolve; run() binds the normalised form, so the check and the bind agree.
    """
    host = host.strip().lower()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    return host


def is_loopback_host(host: str) -> bool:
    """True for exactly ``localhost``, IPv4 127.0.0.0/8 and IPv6 ``::1``.

    Exact spellings only (see normalize_host). IPv4-mapped (``::ffff:127.0.0.1``)
    and scoped (``::1%lo0``) forms are refused: Python calls them loopback, but an
    IPv6-only socket bound to a mapped address never receives IPv4 traffic, and a
    scope adds nothing on loopback.
    """
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        return address == ipaddress.IPv6Address("::1") and address.scope_id is None
    return address.is_loopback


# --------------------------------------------------------------------------------------
# ASGI app
# --------------------------------------------------------------------------------------


class SecurityHeadersMiddleware:
    """Sets the security headers on every response start (streaming included)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                message.setdefault("headers", [])
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    headers[name] = value
                for name in _STRIPPED_HEADERS:
                    if name in headers:
                        del headers[name]
            await send(message)

        await self.app(scope, receive, send_with_headers)


# Track initialization state for lazy loading
_services_initialized = False


def _initialize_services() -> None:
    """Connect to Home Assistant (indirection so tests never do)."""
    from .server import initialize_services

    initialize_services()


def lazy_initialize_services() -> bool:
    """Initialize services on the first MCP request instead of at startup.

    Keeps cold starts fast for scale-to-zero deployments. True once initialized;
    False if initialization raised, which is logged and retried on the next request.
    """
    global _services_initialized

    if _services_initialized:
        return True

    logger.info("Lazy initializing services on first request...")
    try:
        _initialize_services()
    except Exception as exc:
        # The type only: the exception text can carry the Home Assistant URL.
        logger.error(
            "Service initialization failed (%s); retrying on the next request",
            type(exc).__name__,
        )
        return False
    _services_initialized = True
    logger.info("Services initialized successfully")
    return True


class LazyInitApp:
    """Wraps the mounted MCP app: initializes services on its first request, and
    answers an empty 503 (retrying on the next request) if that fails.

    It sits inside the mount, so with a key only requests the router has already
    matched to the authenticated prefix reach it; health and every wrong guess are
    routed past it, and the tarpit answers a wrong guess the same whether or not
    initialization works. Without a key the Host/Origin guard wraps the whole app
    (see create_app), so a request it rejects never reaches this either. Only
    requests that passed those checks ever contact Home Assistant.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and not lazy_initialize_services():
            await Response(status_code=503)(scope, receive, send)
            return
        await self.app(scope, receive, send)


def create_app(api_key: str | None, md5_salt: str = "", *, host: str) -> FastAPI:
    """Build the ASGI app for a server that will bind ``host``.

    With a key, MCP is served only under ``/app/{key}/{hash}/mcp``. Without one it is
    served unauthenticated at ``/mcp``, and only if ``host`` is a loopback address;
    otherwise this raises SystemExit with a message for stderr. ``host`` has no
    default so nothing (``uvicorn --factory`` included) can skip the bind check.
    """
    if api_key:
        validate_api_key(api_key)
        if md5_salt:
            logger.info("MCP_API_KEY is set - path authentication with salted hash")
        else:
            logger.warning(
                "MCP_API_KEY is set but MD5_SALT is not - using an unsalted hash"
            )
        api_key_hash = compute_api_key_hash(api_key, md5_salt)
        mount_path = f"/app/{api_key}/{api_key_hash}"
        # Encoded spellings need no entry: the filter also checks decoded text.
        path_secrets: tuple[str, ...] = (api_key, api_key_hash)
    else:
        if not is_loopback_host(host):
            raise SystemExit(
                f"Refusing to start: MCP_API_KEY is not set and HOST={host!r} is not a "
                "loopback address. Set MCP_API_KEY (and MD5_SALT) to serve on this "
                "address, or set HOST to 127.0.0.1, ::1 or localhost."
            )
        logger.warning(
            "MCP_API_KEY not set - serving UNAUTHENTICATED on loopback address %s", host
        )
        mount_path = ""
        path_secrets = ()
    if api_key and len(api_key) < MIN_REDACTED_LENGTH:
        logger.warning(
            "MCP_API_KEY is shorter than %d characters and is not redacted from logs",
            MIN_REDACTED_LENGTH,
        )
    register_secrets(*path_secrets)
    # The HA token and URL too: the credential to the home itself, and a URL that
    # can carry a password or a secret path prefix.
    register_ha_secrets(os.getenv("HA_URL"), os.getenv("HA_TOKEN"))

    if not os.getenv("HA_URL") or not os.getenv("HA_TOKEN"):
        logger.warning(
            "Home Assistant not configured - set HA_URL and HA_TOKEN "
            "(services initialize on the first MCP request)"
        )

    # The MCP app's own Host/Origin guard stays off: without a key the guard wraps
    # the whole app instead (below), so it also covers health and the 404 handler
    # and runs before lazy initialization.
    mcp_app = mcp.http_app(stateless_http=True, host_origin_protection=False)
    # A trailing-slash redirect would echo the key and hash in a Location header.
    mcp_app.router.redirect_slashes = False

    app = FastAPI(
        title="Home Assistant MCP Remote Server",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,  # see above: no Location header with the secrets
        lifespan=mcp_app.lifespan,  # REQUIRED: runs the MCP session manager
    )
    if not api_key:
        # DNS-rebinding guard for the keyless (loopback-only) server: a Host that is
        # not loopback (or the bound address) gets 421, a foreign or "null" Origin
        # 403, on every route. "strict" because a keyless server always binds
        # loopback. With a key the path secret covers this, and a reverse proxy
        # forwards the public Host header.
        app.add_middleware(HostOriginGuardMiddleware, mode="strict")
    # Added last, so outermost: also wraps the guard's 421/403 and the 503 from a
    # failed lazy initialization.
    app.add_middleware(SecurityHeadersMiddleware)

    # Public, unauthenticated and fast (no service initialization): no secret, Home
    # Assistant URL or connection state.
    @app.get(HEALTH_PATH)
    async def health_check() -> dict[str, str]:
        return {"status": "healthy", "server": mcp.name, "version": __version__}

    # The MCP app has its internal route /mcp. Lazy initialization lives inside the
    # mount (see LazyInitApp): an unauthenticated request never reaches it.
    app.mount(mount_path or "/", LazyInitApp(mcp_app))

    async def not_found_handler(request: Request, exc: Exception) -> Response:
        path = request.url.path
        if mount_path and path.startswith("/app/") and path != HEALTH_PATH:
            # The path is never logged: a near-miss can carry the real key or hash.
            logger.warning(
                "Invalid authentication path attempted from %s",
                request.client.host if request.client else "unknown",
            )
            await _sleep(TARPIT_SECONDS)
        # Empty body, so an upstream proxy can render its own 404 page.
        return Response(status_code=404)

    app.add_exception_handler(404, not_found_handler)
    return app


# --------------------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------------------


def _configure_logging() -> None:
    debug = os.getenv("DEBUG", "false").lower() == "true"
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    # Redaction is not configured here: create_app() installs a record factory that
    # covers every logger and handler.
    for name in _BODY_LOGGERS:
        # At DEBUG these print whole MCP messages (tool results, Home Assistant
        # state); DEBUG=true must not put those in the logs.
        logging.getLogger(name).setLevel(logging.INFO)


# Loggers that dump MCP message bodies at DEBUG: sse_starlette ("chunk: ..." for
# every streamed response) and the MCP SDK's SSE transport.
_BODY_LOGGERS = ("sse_starlette", "mcp.server.sse")


def _check_bindable(host: str, port: int) -> None:
    """Exit 1 unless every address HOST resolves to can be bound on PORT.

    uvicorn would bind the same addresses (asyncio: SO_REUSEADDR, IPv6-only for
    AF_INET6) and exit 3 on failure; checking first keeps every refusal to start
    at exit 1 with one message, e.g. for a 127.x address no interface carries.
    """
    try:
        infos = socket.getaddrinfo(
            host, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE
        )
        for family, kind, proto, _, address in infos:
            with socket.socket(family, kind, proto) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if family == socket.AF_INET6:
                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                sock.bind(address)
    except OSError as exc:
        reason = exc.strerror or exc.__class__.__name__
    except ValueError:  # UnicodeError included: e.g. a DNS label over 63 characters
        reason = "not a valid host name"
    else:
        return
    raise SystemExit(f"Cannot listen on HOST={host!r} PORT={port}: {reason}.")


def _port_from_env() -> int:
    raw = os.getenv("PORT") or str(DEFAULT_PORT)
    try:
        port = int(raw)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        raise SystemExit(f"PORT must be an integer from 1 to 65535, got {raw!r}.")
    return port


def run() -> None:
    """Serve MCP over streamable HTTP, configured from the environment."""
    load_dotenv(".env.local")
    load_dotenv(".env")
    _configure_logging()
    # One spelling for the loopback check, the bind and the logged URLs.
    host = normalize_host(os.getenv("HOST") or "") or DEFAULT_HOST
    port = _port_from_env()
    api_key = os.getenv("MCP_API_KEY") or None
    app = create_app(api_key, os.getenv("MD5_SALT", ""), host=host)
    _check_bindable(host, port)

    display_host = f"[{host}]" if ":" in host else host
    base = f"http://{display_host}:{port}"
    if api_key:
        logger.info("MCP endpoint: %s/app/%s/%s/mcp", base, REDACTED, REDACTED)
        logger.info("Use scripts/verify_auth.py to calculate the endpoint URL")
        logger.warning(
            "Keep the API key secret and terminate TLS in front of this server"
        )
    else:
        logger.info("MCP endpoint (UNAUTHENTICATED): %s/mcp", base)
    logger.info("Health check (public): %s%s", base, HEALTH_PATH)
    logger.info("Services will initialize lazily on first MCP request")

    uvicorn.run(
        app,
        host=host,
        port=port,
        loop="uvloop",  # faster event loop
        http="httptools",  # faster HTTP parser
        log_level="warning",
        access_log=False,  # request targets carry the key
        server_header=False,
        date_header=False,
        # Tarpitted requests would otherwise hold shutdown for TARPIT_SECONDS.
        timeout_graceful_shutdown=10,
    )


if __name__ == "__main__":
    run()
