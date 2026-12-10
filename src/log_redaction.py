"""Process-wide redaction of registered secrets from log records.

Shared by both entry points (``python -m src.server`` over stdio and
``python -m src.server_remote`` over HTTP) and the Home Assistant service. Secrets
(the MCP API key and its path hash, the Home Assistant token, the Home Assistant URL
with its password and path prefix) are registered with ``register_secrets()``. From
the first registration on, every record a ``logging.Logger`` creates in this
process is redacted as it is created, whichever logger or handler later emits it.

Coverage, stated precisely: the message, its arguments, exception text and stack
info of records created through ``logging``. Not covered: ``extra`` fields (set after
the record factory runs) and text written to stdout/stderr without ``logging``.

Values shorter than ``MIN_REDACTED_LENGTH`` are never registered: masking a short
string everywhere would mangle every log line that happens to contain it.
"""

from __future__ import annotations

import base64
import logging
import re
import urllib.parse
from collections.abc import Callable, Mapping
from typing import Any

HEALTH_PATH = "/app/health"
REDACTED = "[REDACTED]"
# Shorter values are not redacted: they would mask ordinary text ("tt" in "http").
# Every real secret here is far longer (the hash is 64 characters, an HA long-lived
# token about 180) and an MCP_API_KEY under 16 characters already warns.
MIN_REDACTED_LENGTH = 8
_DROPPED = "[log record dropped: redaction failed]"

# The only request target uvicorn's loggers may print, compared byte for byte with
# the raw target (no query, no suffix, no encoding).
_PUBLIC_TARGETS = frozenset({HEALTH_PATH})
# uvicorn's request-line formats -> index of the request-target argument: the access
# line (h11/httptools) and the websocket lines on uvicorn.error.
_REQUEST_LINE_TARGET = {
    '%s - "%s %s HTTP/%s" %d': 2,
    '%s - "WebSocket %s" [accepted]': 1,
    '%s - "WebSocket %s" 403': 1,
    '%s - "WebSocket %s" %d': 1,
}
# Keys of an ASGI scope or message (uvicorn.asgi logs them at trace level): the path
# keys follow the allowlist; the others are always replaced, whatever they hold.
# Applied only to mappings whose "type" is an ASGI one; other dicts are masked by
# content, so an unrelated {"path": ...} stays readable.
_SCOPE_PATH_KEYS = frozenset({"path", "raw_path"})
_SCOPE_HIDDEN_KEYS = frozenset({"query_string", "root_path", "headers"})
_ASGI_TYPE_PREFIXES = frozenset({"http", "websocket", "lifespan"})
_MAX_DECODES = 3


def _public_or_redacted(value: object) -> object:
    """value if it is exactly an allowlisted target, else the marker (same type).

    Total over every type: anything but str/bytes is never a public target.
    """
    if isinstance(value, bytes):
        return value if value.decode("latin-1") in _PUBLIC_TARGETS else b"[REDACTED]"
    if isinstance(value, str):
        return value if value in _PUBLIC_TARGETS else REDACTED
    return REDACTED


def _hidden(value: object) -> object:
    return b"[REDACTED]" if isinstance(value, bytes) else REDACTED


def _safe_text(value: object) -> str:
    """str(value), never raising."""
    try:
        return str(value)
    except Exception:
        try:
            return repr(value)
        except Exception:
            return f"<unprintable {type(value).__name__}>"


def _is_asgi_mapping(mapping: Mapping[Any, object]) -> bool:
    kind = mapping.get("type")
    return isinstance(kind, str) and kind.split(".")[0] in _ASGI_TYPE_PREFIXES


class _SecretRedactingFilter(logging.Filter):
    """Keeps request targets and the secrets out of the logs.

    Allowlist, not pattern matching: the request target in uvicorn's request lines
    (access log; websocket lines on uvicorn.error) and the ``path``/``raw_path`` of a
    logged ASGI scope or message (uvicorn.asgi at trace level) are printed only if
    the raw target is exactly ``/app/health``; anything else, in any encoding, case,
    shape or type, becomes ``[REDACTED]``. The scope's query string, root path and
    headers are always replaced. Arguments keep their position and type, so
    uvicorn's AccessFormatter can still unpack client/method/path/version/status.

    Free text (other messages and arguments, exception text, stack info) has no
    structure to allowlist: there the registered secrets are masked,
    case-insensitively and after up to three percent-decodes. If one survives in the
    formatted message (split across arguments, or produced by a ``%r`` repr) the
    record is flattened to its masked message.

    Total over argument types: unhashable, unprintable or odd values never make it
    raise, so the factory's fail-closed drop stays a last resort.
    """

    def __init__(self) -> None:
        super().__init__()
        self._secrets: set[str] = set()
        self._pattern = re.compile(r"(?!)")  # matches nothing until add()

    def add(self, *values: str) -> list[str]:
        """Redact these values; returns the ones skipped as too short (not empty)."""
        skipped = [value for value in values if 0 < len(value) < MIN_REDACTED_LENGTH]
        self._secrets.update(
            value for value in values if len(value) >= MIN_REDACTED_LENGTH
        )
        if self._secrets:
            alternatives = sorted(self._secrets, key=len, reverse=True)
            self._pattern = re.compile(
                "|".join(re.escape(value) for value in alternatives), re.IGNORECASE
            )
        return skipped

    def _leaks(self, text: str) -> bool:
        for _ in range(_MAX_DECODES + 1):
            if self._pattern.search(text):
                return True
            decoded = urllib.parse.unquote(text)
            if decoded == text:
                return False
            text = decoded
        return False

    def _mask(self, text: str) -> str:
        masked = self._pattern.sub(REDACTED, text)
        for _ in range(_MAX_DECODES):  # only an encoded secret is left: decode it
            if not self._leaks(masked):
                break
            masked = self._pattern.sub(REDACTED, urllib.parse.unquote(masked))
        return masked

    def _redact_mapping(self, mapping: Mapping[Any, object]) -> dict[Any, object]:
        """An ASGI scope or message: allowlist the path, hide query/root/headers.

        Any other mapping: mask each value by its content.
        """
        if not _is_asgi_mapping(mapping):
            return {key: self._redact_arg(item) for key, item in mapping.items()}
        redacted: dict[Any, object] = {}
        for key, item in mapping.items():
            if key in _SCOPE_PATH_KEYS:
                redacted[key] = _public_or_redacted(item)
            elif key in _SCOPE_HIDDEN_KEYS:
                redacted[key] = _hidden(item)
            else:
                redacted[key] = self._redact_arg(item)
        return redacted

    def _redact_arg(self, value: object) -> object:
        if isinstance(value, str):
            return self._mask(value)
        if isinstance(value, bytes):
            text = value.decode("latin-1")
            masked = self._mask(text)
            return value if masked == text else masked.encode("utf-8", "replace")
        # Numbers stay numbers so %d/%f keep working; filter()'s final check applies.
        if value is None or isinstance(value, (int, float)):
            return value
        if isinstance(value, Mapping):
            return self._redact_mapping(value)
        try:
            text = str(value)
        except Exception:  # an unprintable arg: the final check below decides
            return value
        masked = self._mask(text)
        return value if masked == text else masked

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._secrets:
            return True
        msg, args = record.msg, record.args
        if isinstance(args, tuple):
            redacted = [self._redact_arg(arg) for arg in args]
            target = _REQUEST_LINE_TARGET.get(msg) if isinstance(msg, str) else None
            if target is not None and target < len(args):
                redacted[target] = _public_or_redacted(args[target])
            record.args = tuple(redacted)
        elif isinstance(args, Mapping):
            record.args = self._redact_mapping(args)
        if isinstance(msg, str):
            # The format string is never percent-decoded: "%de" is a placeholder.
            record.msg = self._pattern.sub(REDACTED, msg)
        try:
            message: str | None = record.getMessage()
        except Exception:  # unprintable msg, or an arg no longer fits its placeholder
            message = None
        if message is None or self._leaks(message):
            text = _safe_text(record.msg) if message is None else message
            record.msg, record.args = self._mask(text), ()
        if record.stack_info:
            record.stack_info = self._mask(record.stack_info)
        if record.exc_info:
            text = record.exc_text or logging.Formatter().formatException(
                record.exc_info
            )
            masked = self._mask(text)
            if masked != text:
                record.exc_text, record.exc_info = masked, None
        return True


_redacting_filter = _SecretRedactingFilter()


class _RedactingRecordFactory:
    """LogRecord factory that redacts every record as it is created.

    Logger and handler filters cannot cover every path: a logger's filters skip
    records propagated from its children, some loggers do not propagate to the root
    (fastmcp's, uvicorn's) and bring their own handlers, and handlers can be replaced
    after startup (fastmcp's configure_logging, uvicorn's dictConfig). Every record a
    ``Logger`` creates passes through the record factory, so redacting here covers
    all loggers and handlers, present and future, in this process.
    """

    def __init__(self, base: Callable[..., logging.LogRecord]) -> None:
        self._base = base

    def __call__(self, *args: Any, **kwargs: Any) -> logging.LogRecord:
        record = self._base(*args, **kwargs)
        try:
            # Looked up per call, so tests can swap in a fresh filter.
            _redacting_filter.filter(record)
        except Exception:  # fail closed: never emit a record that was not redacted
            record.msg, record.args = _DROPPED, ()
            record.exc_info = record.exc_text = record.stack_info = None
        return record


def register_secrets(*secrets: str | None) -> list[str]:
    """Redact these values from every log record from now on.

    Installs the record factory (once) even with nothing to register, so an entry
    point can call it bare. Values shorter than MIN_REDACTED_LENGTH are not
    registered; they are returned so the caller can warn. Empty values are ignored.
    """
    skipped = _redacting_filter.add(*(secret for secret in secrets if secret))
    if not isinstance(logging.getLogRecordFactory(), _RedactingRecordFactory):
        logging.setLogRecordFactory(
            _RedactingRecordFactory(logging.getLogRecordFactory())
        )
    return skipped


def mask_secrets(text: str) -> str:
    """text with every registered secret masked (as in log records)."""
    return _redacting_filter._mask(text)


def url_secrets(url: str | None) -> list[str]:
    """The parts of a URL worth redacting: the URL, userinfo, path and query.

    The URL as given and without a trailing slash; the username and password raw
    and percent-decoded, and the Basic credential requests builds from them; the
    path (a reverse-proxy prefix) raw and decoded; the query string and each query
    value. Scheme, host and port are not secret and stay readable in other text: a
    URL that is nothing more than its origin is not registered at all.
    """
    if not url or url.rstrip("/") == safe_url(url):
        return []
    values = [url, url.rstrip("/")]
    try:
        parts = urllib.parse.urlsplit(url)
        username, password = parts.username, parts.password
    except ValueError:
        return values
    for part in (username, password):
        if part:
            values += [part, urllib.parse.unquote(part)]
    if username or password:
        userinfo = ":".join(urllib.parse.unquote(p or "") for p in (username, password))
        values += [userinfo, base64.b64encode(userinfo.encode()).decode()]
    path = parts.path.rstrip("/")
    if path:
        values += [path, urllib.parse.unquote(path)]
    if parts.query:
        values += [parts.query, urllib.parse.unquote(parts.query)]
        values += [value for _, value in urllib.parse.parse_qsl(parts.query)]
    return values


def safe_url(url: str | None) -> str:
    """``scheme://host[:port]`` of a URL: no userinfo, path, query or fragment."""
    try:
        parts = urllib.parse.urlsplit(url or "")
    except ValueError:  # e.g. an unbalanced IPv6 bracket
        return "<invalid url>"
    host = parts.hostname or ""
    try:
        port = parts.port
    except ValueError:  # an out-of-range or non-numeric port is left out
        port = None
    if not parts.scheme or not host:
        return "<invalid url>"
    if ":" in host:
        host = f"[{host}]"
    return f"{parts.scheme}://{host}" + (f":{port}" if port else "")
