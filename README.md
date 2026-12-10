<p align="center">
  <img src="docs/logo.svg" width="120" alt="Home Assistant MCP logo">
</p>

# Home Assistant MCP Server

A specialized Model Context Protocol (MCP) server for Home Assistant device control and monitoring. This Docker-based server enables Claude Desktop and other MCP clients to interact with your Home Assistant instance for controlling smart home devices, monitoring sensors, and managing automations.

## Features

- **Device Control**: Control lights, switches, covers, locks, and climate devices
- **WebSocket Support**: Advanced connectivity with WebSocket fallback for areas and entities
- **Sensor Monitoring**: Organize and query 345+ sensors across 9 categories
- **Area Management**: Access 24+ home areas via WebSocket API
- **Scene & Automation**: Trigger scenes and execute automations
- **Entity Queries**: Query states from 1,500+ entities
- **Service Execution**: Call any Home Assistant service
- **Energy Monitoring**: Track energy usage and consumption
- **Security Checks**: Monitor locks, doors, and security sensors
- **Caching**: Optional PostgreSQL-backed (or in-memory) response cache
- **Docker Support**: Easy deployment with Docker and Docker Compose

## Prerequisites

- **Docker** and **Docker Compose** (for containerized deployment)
- **Home Assistant**: A running Home Assistant instance (local or remote)
- **Long-Lived Access Token**: Generated from your Home Assistant profile
- **Network Access**: Server must be able to reach your Home Assistant instance
- **Claude Desktop** (optional): For MCP client integration

## Quick Start

### 1. Get Your Home Assistant Access Token

1. Open your Home Assistant instance
2. Click your profile (bottom left)
3. Scroll to "Long-Lived Access Tokens"
4. Click "Create Token"
5. Give it a name (e.g., "MCP Server")
6. Copy the generated token immediately (it won't be shown again)

### 2. Clone and Configure

```bash
cd homeassistant-mcp
cp .env.example .env.local
```

Edit `.env.local` and add your Home Assistant details:

```env
# Home Assistant URL (include http:// or https://)
HA_URL=http://homeassistant.local:8123

# Long-lived access token
HA_TOKEN=your-long-lived-access-token-here

# SSL verification (set to false for self-signed certificates)
HA_VERIFY_SSL=true

# Debug mode
DEBUG=false

# Optional cache: a PostgreSQL database, or CACHE_BACKEND=memory for local dev
# DATABASE_URL=postgresql://user:password@host:5432/homeassistant_mcp?sslmode=require
# CACHE_BACKEND=memory
```

`.env.local` (and `.env`) are read only when you run the server with Python from this
directory. The Docker image and Compose take their settings from the environment.

There are two ways to run the server: over stdio on your own machine (step 3), or as an
HTTP server in Docker (step 4).

### 3. Local stdio server for Claude Desktop

Install the project into a Python 3.14 environment (`pip install -e .`), then add this to
your Claude Desktop config file:

**macOS**: `~/Library/Application Support/Claude/claude_desktop_config.json`
**Windows**: `%APPDATA%\Claude\claude_desktop_config.json`

```json
{
  "mcpServers": {
    "homeassistant": {
      "command": "/path/to/your/environment/bin/python",
      "args": ["-m", "src.server"],
      "env": {
        "HA_URL": "http://homeassistant.local:8123",
        "HA_TOKEN": "<HA_TOKEN>"
      }
    }
  }
}
```

Restart Claude Desktop to activate the server. `python -m src.server` speaks stdio only and
opens no network port.

### 4. HTTP server in Docker

```bash
export HA_URL=http://homeassistant.local:8123 HA_TOKEN=<HA_TOKEN>
export MCP_API_KEY=<MCP_API_KEY> MD5_SALT=<MD5_SALT>
docker compose up --build
```

Compose stops before starting anything if `HA_URL`, `HA_TOKEN` or `MCP_API_KEY` is unset
or empty. The container runs the HTTP server described in [Authentication](#authentication);
point an MCP client that supports streamable HTTP servers at the authenticated URL, behind
TLS.

## Configuration

### Environment Variables

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `HA_URL` | Yes | - | Home Assistant URL (e.g., http://homeassistant.local:8123). It must not contain credentials (`user:password@`, which would replace `HA_TOKEN` and fail authentication), a query or a fragment; the server warns at startup if it does |
| `HA_TOKEN` | Yes | - | Long-lived access token |
| `HA_VERIFY_SSL` | No | `true` | Verify SSL certificates (set to false for self-signed) |
| `DEBUG` | No | `false` | Enable debug logging. The HTTP server still keeps `sse_starlette` and `mcp.server.sse` at INFO, because at DEBUG they log whole MCP messages (tool results, Home Assistant state) |
| `DATABASE_URL` | No | - | PostgreSQL URL for the response cache (e.g. `postgresql://user:pw@host:5432/homeassistant_mcp?sslmode=require`). Unset: no cache |
| `CACHE_BACKEND` | No | - | Set to `memory` for a process-local cache (local development); takes precedence over `DATABASE_URL` |
| `CACHE_TTL_<NAME>` | No | see `docs/configuration.md` | Override a cache TTL in seconds (`HA_STATES`, `HA_DEVICE_LIST`, `HA_ENTITY_LIST`, `HA_AREAS`, `HA_SERVICES`) |
| `MCP_API_KEY` | HTTP server: yes, unless `HOST` is loopback | - | Path-secret key; see [Authentication](#authentication) |
| `MD5_SALT` | No | empty | Salt prefixed to the key before hashing (SHA-256; the name is historical) |
| `HOST` | No | `0.0.0.0` | Address the HTTP server binds. Surrounding spaces and one surrounding pair of square brackets (whatever is inside them) are removed and it is lowercased (`[::1]` binds `::1`, `[localhost]` binds `localhost`) |
| `PORT` | No | `8080` | Port the HTTP server binds (1-65535); the image's health check follows it |

## Authentication

The HTTP server (`python -m src.server_remote`, the Docker image's command) authenticates
with a secret path. MCP is served only at:

```
https://<host>/app/<MCP_API_KEY>/<HASH>/mcp
```

where `<HASH>` is the lowercase hex SHA-256 of `MD5_SALT` followed by `MCP_API_KEY` (of the
key alone when `MD5_SALT` is unset). Compute it with:

```bash
printf '%s' "$MD5_SALT$MCP_API_KEY" | shasum -a 256
```

or print the whole URL (redacted unless you pass `--show-secrets`) with
`python scripts/verify_auth.py --domain <host>`.

- `GET /app/health` is public and returns only status, server name and version (in
  keyless mode it is behind the `Host`/`Origin` check below, like every other route).
- If connecting to Home Assistant fails on the first authenticated MCP request, that
  request gets an empty 503 and the next one tries again.
- A request under `/app/` that does not carry the key and hash gets an empty 404 after a
  30-second delay (brute-force tarpit) and never reaches Home Assistant. The server never
  redirects (not even to add or drop a trailing slash), so a secret path is never echoed
  in a `Location` header.
- `MCP_API_KEY` may contain only ASCII letters, digits, `-` and `_`, with at least one
  letter or digit; anything else (including non-ASCII letters or a trailing newline) stops
  the server at startup. Use at least 32 random characters, for example
  `openssl rand -hex 32`; keys under 16 characters log a warning.
- Without `MCP_API_KEY` (unset or empty) the server serves MCP unauthenticated at `/mcp`,
  and only when `HOST` is a loopback address: `localhost`, an IPv4 address in
  `127.0.0.0/8`, or `::1` (IPv4-mapped `::ffff:127.0.0.1` and scoped `::1%lo0` are not
  accepted). On every route (health and unknown paths included) it then answers 421 to a
  `Host` header that is not loopback and 403 to a foreign `Origin` (DNS-rebinding
  protection), before anything can reach Home Assistant. With any other `HOST`, including
  the default `0.0.0.0`, it refuses to start and exits with status 1: set `MCP_API_KEY`,
  or set `HOST=127.0.0.1`.
- If `HOST`/`PORT` cannot be bound (port in use, an invalid host name, or a `127.x`
  address no interface has, as on macOS for anything but `127.0.0.1`), the server also
  exits with status 1.
- The key, its hash, `HA_TOKEN` and the secret parts of `HA_URL` (its password and path
  prefix) are redacted from every log line, and the server writes no access log. A value
  shorter than 8 characters is not redacted (it would mangle ordinary text); the server
  logs a warning naming the variable. The stdio server (`python -m src.server`) redacts
  `HA_TOKEN` and `HA_URL` the same way.
- Errors from Home Assistant, in the logs and in tool results, give the HTTP status or
  `scheme://host:port` only, never the full `HA_URL`.
- The secret travels in the URL: serve it only over TLS (terminate TLS at a gateway in
  front of the server) and turn off request-path logging at that gateway and any proxy.

Only the `src.server_remote` entry point serves HTTP with these authentication and bind
checks. `python -m src.server` is stdio-only (it ignores `FASTMCP_TRANSPORT`); an HTTP
transport you start yourself from the `mcp` object bypasses the checks.

## Available MCP Tools

The Home Assistant MCP server provides the following tools:

### Device Control

**Lights:**
- `turn_on_light` - Turn on a light with optional brightness
- `turn_off_light` - Turn off a light
- `toggle_light` - Toggle light state
- `set_light_brightness` - Set brightness (0-100%)

**Switches:**
- `turn_on_switch` - Turn on a switch
- `turn_off_switch` - Turn off a switch
- `toggle_switch` - Toggle switch state

**Climate:**
- `set_temperature` - Set target temperature
- `set_hvac_mode` - Set HVAC mode (heat, cool, auto, off)
- `turn_on_climate` - Turn on climate device
- `turn_off_climate` - Turn off climate device

**Covers (Blinds/Shades):**
- `open_cover` - Open a cover
- `close_cover` - Close a cover
- `stop_cover` - Stop cover movement
- `set_cover_position` - Set cover position (0-100%)

**Locks:**
- `lock_door` - Lock a door
- `unlock_door` - Unlock a door

### Scene & Automation
- `activate_scene` - Activate a scene
- `trigger_automation` - Trigger an automation
- `run_script` - Execute a script

### Entity & State Queries
- `get_entity_state` - Get state of a specific entity
- `get_all_entities` - List all entities
- `get_entities_by_area` - Get entities in an area
- `get_entities_by_domain` - Get entities by type (light, switch, etc.)

### Area Management
- `get_all_areas` - List all areas
- `get_area_devices` - Get devices in an area
- `get_area_entities` - Get entities in an area

### Sensor Monitoring
- `get_all_sensors` - Get all sensor states
- `get_sensors_by_category` - Get sensors by category (weather, HVAC, energy, etc.)
- `get_sensor_value` - Get specific sensor value

**Sensor Categories:**
- Weather (temperature, humidity, pressure)
- Pool (temperature, chemical levels)
- Air Quality (PM2.5, VOC, CO2)
- HVAC (climate controls)
- Energy (power, consumption)
- Security (doors, locks, motion)
- Media (TV, audio status)
- Network (connectivity)
- System (battery, diagnostics)

### Service Execution
- `call_service` - Call any Home Assistant service
- `execute_service` - Execute a service with parameters

### Server Management
- `get_server_status` - Check server health
- `get_server_config` - View server configuration
- `test_connection` - Test Home Assistant connection
- `get_cache_stats` - View cache performance metrics
- `clear_cache` - Clear cached data
- `get_cache_info` - View cache backend, database and size

## Local Development

### Without Docker

1. Create a virtual environment:
```bash
python -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate
```

2. Install dependencies:
```bash
pip install -e .
```

3. Set environment variables:
```bash
export HA_URL=http://homeassistant.local:8123
export HA_TOKEN=your-token
```

4. Run the server, over stdio:
```bash
python -m src.server
```
or as the HTTP server (see [Authentication](#authentication) for `MCP_API_KEY`/`HOST`):
```bash
HOST=127.0.0.1 python -m src.server_remote
```

### Running the tests

```bash
pip install -e ".[dev]"
pytest -q
```

The PostgreSQL cache tests run only when `TEST_DATABASE_URL` points at a scratch database
(the tests delete every cache entry in it):

```bash
docker run -d --rm --name pgtest -e POSTGRES_PASSWORD=pw -p 55432:5432 postgres:18
TEST_DATABASE_URL=postgresql://postgres:pw@localhost:55432/postgres pytest -q
docker stop pgtest
```

### With Docker

Build and run:
```bash
docker build -t homeassistant-mcp .
docker run -p 8080:8080 -e HA_URL -e HA_TOKEN -e MCP_API_KEY -e MD5_SALT homeassistant-mcp
```

The `-e NAME` form passes each value from your shell, so it stays off the command line.
Without `MCP_API_KEY` the container exits at once (see [Authentication](#authentication)).

## Testing

### Test Server Status

You can test the server by connecting via Claude Desktop and asking:

> "What's the status of my Home Assistant server?"

### Test Device Control

> "Turn on the living room lights"
> "Set the bedroom temperature to 72 degrees"
> "Lock the front door"

### Test Sensor Queries

> "What's the current temperature?"
> "Show me all weather sensors"
> "What's my energy consumption?"

### Test Automation

> "Activate the movie night scene"
> "Run the good morning automation"

## Troubleshooting

### "Home Assistant not configured"

**Solution**: Ensure both `HA_URL` and `HA_TOKEN` are set in your `.env.local` file.

### Connection Test Failed

**Solution**:
- Verify `HA_URL` is correct and accessible from the Docker container
- Check that Home Assistant is running
- Ensure the access token is valid
- For HTTPS with self-signed certificates, set `HA_VERIFY_SSL=false`

### SSL Certificate Errors

**Solution**:
- If using a self-signed certificate, set `HA_VERIFY_SSL=false`
- Consider using HTTP for local network connections
- Ensure certificates are valid if using HTTPS

### Entity Not Found

**Solution**:
- Use `get_all_entities` to list available entities
- Check entity ID format (e.g., `light.living_room`, not `living_room`)
- Verify the entity exists in Home Assistant

### WebSocket Connection Issues

**Solution**:
- The server automatically falls back to WebSocket for certain operations
- Check Home Assistant logs for WebSocket errors
- Ensure WebSocket port (usually 8123) is accessible

## Architecture

The Home Assistant MCP server follows this architecture:

```
Claude Desktop (local)              MCP client (remote)
     ↓ stdio                             ↓ HTTPS, /app/<MCP_API_KEY>/<HASH>/mcp
python -m src.server                TLS gateway → Docker container
                                         ↓
                                    python -m src.server_remote (HTTP, path auth)
     └──────────────┬───────────────────┘
                    ↓
MCP Server (FastMCP)
     ↓
Home Assistant Client
     ├─ REST API (primary)
     ├─ WebSocket API (fallback/advanced)
     └─ SSE (Server-Sent Events)
     ↓
Home Assistant Instance
     ├─ Entities (1,500+)
     ├─ Areas (24+)
     ├─ Sensors (345+)
     └─ Services
```

An optional cache (a table in the service's PostgreSQL database, or in-memory for local development) reduces calls to Home Assistant. Cache errors never fail a request: the server backs off for 30 seconds and calls Home Assistant directly.

## Advanced Features

### WebSocket Areas Support

The server uses WebSocket API to access area information when REST API is insufficient. This provides:
- Real-time area updates
- Access to 24+ home areas
- Comprehensive device listings per area

### Sensor Categorization

Sensors are automatically categorized into 9 groups:
1. **Weather**: Temperature, humidity, pressure sensors
2. **Pool**: Pool temperature, chemical sensors
3. **Air Quality**: PM2.5, VOC, CO2 sensors
4. **HVAC**: Climate and heating sensors
5. **Energy**: Power and consumption sensors
6. **Security**: Door, lock, motion sensors
7. **Media**: TV and audio status sensors
8. **Network**: Connectivity sensors
9. **System**: Battery and diagnostic sensors

### Percentage-Based Brightness

Light brightness is handled as percentages (0-100%) for better usability, automatically converting to Home Assistant's 0-255 range.

## Security Notes

- Never commit your `.env.local` file or access tokens to version control
- Use environment-specific `.env` files
- Consider network isolation for Docker containers
- Long-lived access tokens should be rotated periodically
- Use HTTPS for remote Home Assistant connections
- Tokens are never exposed through MCP tool responses

## Performance

- **Automatic Caching**: Entity states are cached to reduce API calls
- **WebSocket Fallback**: Efficient real-time updates via WebSocket
- **Shared Cache**: Optional PostgreSQL cache shared by every replica
- **Connection Pooling**: Reuses HTTP connections for better performance

## Entity ID Format

Home Assistant uses domain-prefixed entity IDs:
- Lights: `light.living_room_lamp`
- Switches: `switch.bedroom_fan`
- Sensors: `sensor.outdoor_temperature`
- Climate: `climate.thermostat`
- Covers: `cover.bedroom_blinds`
- Locks: `lock.front_door`

## License

Released under the Apache License 2.0; see [LICENSE](LICENSE).

## Support

For Home Assistant documentation, visit: https://www.home-assistant.io/docs/
