# Decisions

Project-specific decisions for homeassistant-mcp. Entries are final unless a later entry
supersedes them.

## 2026-12-09: HTTP server auth hardening (back-ported from the ita-mcp review)

These four decisions came out of the adversarial review of ita-mcp's implementation of
the shared path-secret scheme (`/app/{MCP_API_KEY}/{sha256(MD5_SALT + key)}/mcp`, public
`/app/health`, 30-second tarpit on 404 under `/app/`). They are final. The scheme itself
(path layout, hash construction, environment variable names, tarpit duration) is
unchanged.

1. **Log redaction everywhere.** The MCP key, its hash and `HA_TOKEN` (when set) are
   redacted from every log record when it is created, by wrapping the LogRecord factory.
   This covers non-propagating loggers (`fastmcp`, `uvicorn`) and handlers added after
   startup. Redaction fails closed: if it raises, the record is replaced with a fixed
   "dropped" message. No startup line prints the endpoint URL with the secret.
2. **ASCII-only key validation.** `MCP_API_KEY` must fully match ASCII
   `[A-Za-z0-9_-]` with at least one letter or digit (`str.isalnum()` accepted Unicode).
   A trailing newline is rejected. Error messages never echo the key.
3. **No key means loopback only.** With `MCP_API_KEY` unset or empty the server serves
   unauthenticated only when `HOST` is loopback (`localhost`, `127.0.0.0/8`, `::1`), with
   FastMCP's Host/Origin (DNS-rebinding) guard on; otherwise it exits 1 with a message
   saying what to set. `HOST` still defaults to `0.0.0.0`, so a keyless start with the
   defaults now fails by design.
4. **No module-level ASGI `app`.** `src.server_remote` exposes `create_app(...)` (whose
   `host` argument has no default) and `run()`; the image runs
   `python -m src.server_remote`. Nothing builds the app at import time, so
   `uvicorn src.server_remote:app --host 0.0.0.0` cannot bypass the bind check.

## 2026-12-09: fastmcp floor raised to 4.2.7 (owner decision)

`pyproject.toml` requires `fastmcp>=4.2.7` (was `>=4.1.3`). The keyless loopback mode
depends on FastMCP's Host/Origin guard (`host_origin_protection` on `http_app`, and
`fastmcp.server.http.HostOriginGuardMiddleware`, which `src.server_remote` also mounts in
front of lazy initialization); it is confirmed on 4.2.7 but not on 4.1.3. This supersedes
the "no pin changes" rule for this one dependency only. `mcp>=2.3.0` is unchanged:
fastmcp-slim 4.2.7, which carries fastmcp's server dependencies, itself requires
`mcp>=2.3.0,<3.0.0`.

## 2026-12-09: Follow-up hardening after independent verification

Implementation choices made while fixing the verifier's findings (see the README,
"Authentication"):

- **Loopback spellings.** `run()` normalises `HOST` (trim, lowercase, strip IPv6 brackets)
  and uses that one spelling for the loopback check, the bind and the logged URLs. The
  check accepts exactly `localhost`, IPv4 `127.0.0.0/8` and `::1`; IPv4-mapped
  (`::ffff:127.0.0.1`) and scoped (`::1%lo0`) forms are refused with the standard exit-1
  message. `run()` then test-binds every address `HOST` resolves to and exits 1 if one
  fails (port in use, or a `127.x` address no interface carries, as on macOS), so every
  refusal to start is exit 1 rather than uvicorn's exit 3.
- **Minimum redacted secret length: 8 characters.** Shorter values would mask ordinary
  text (`HA_TOKEN=tt` turned `http` into `h[REDACTED]p`); every real secret here is far
  longer (64-character hash, ~180-character HA token), and a skipped value logs a warning
  naming its variable.
- **`python -m src.server` is stdio-only** (`mcp.run(transport="stdio")`), so
  `FASTMCP_TRANSPORT`/`FASTMCP_HOST` (environment or a loaded `.env`) cannot turn it into
  an unauthenticated HTTP server.

## 2026-12-09: Round three (fleet-wide verifier findings)

- **Home Assistant errors never carry HA_URL.** requests puts the whole request URL
  (userinfo, path prefix, query) in its exception text. Every HomeAssistantService
  method that calls Home Assistant re-raises a requests failure as a
  `HomeAssistantError` (a ValueError, as before) whose text is the HTTP status, or
  `scheme://host:port` and the exception type; it is raised outside the `except`
  block, so the original is not chained into tracebacks. Logs and MCP tool results
  show only that text; `test_connection` reports the origin as its `url`.
- **Redaction is shared** (`src/log_redaction.py`) and installed by both entry
  points. The service registers `HA_TOKEN`, and from `HA_URL` the URL, its password
  and its path prefix, when it is constructed; a URL that is nothing but
  `scheme://host:port` is not registered, so the origin stays readable in logs.
- **Keyless guard:** fastmcp's `HostOriginGuardMiddleware(mode="strict")` wraps the
  whole keyless app (health and the 404 handler included), with the MCP app's own
  guard off, as in obsidian-mcp. Keyed mode has no guard; health stays public.
- **Failed initialization** answers an empty 503 inside the mount and is retried on
  the next request; the log names the exception type only. Initialization still runs
  synchronously on the event loop, as before.
