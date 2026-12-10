# Getting Started

This guide walks through setting up the Home Assistant MCP server and connecting it to your Home Assistant instance.

## Prerequisites

- A running Home Assistant instance (local or remote)
- A long-lived access token from your Home Assistant profile
- Network access from the server to Home Assistant
- Python 3.14 (stdio server) or Docker and Docker Compose (HTTP server)

The server runs in one of two ways: as a local stdio server that Claude Desktop starts
(`python -m src.server`), or as an authenticated HTTP server in Docker
(`python -m src.server_remote`, the image's command).

## Local stdio server for Claude Desktop

Install the project into a Python 3.14 environment:

```bash
cd homeassistant-mcp
pip install -e .
```

Update your Claude Desktop configuration file:

- macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
- Windows: `%APPDATA%\\Claude\\claude_desktop_config.json`

Example configuration:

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

Restart Claude Desktop to activate the server. The stdio server opens no network port.

When you run the server yourself from the project directory, it also reads `.env.local`
and `.env` there (copy `.env.example` to start). You can enable the optional cache with
`CACHE_BACKEND=memory` for local development, or `DATABASE_URL` for a PostgreSQL database
(see [Configuration](configuration.md)).

## HTTP server in Docker

Docker Compose takes its settings from the environment it runs in:

```bash
export HA_URL=http://homeassistant.local:8123 HA_TOKEN=<HA_TOKEN>
export MCP_API_KEY=<MCP_API_KEY> MD5_SALT=<MD5_SALT>
docker compose up --build
```

Compose stops before starting anything if `HA_URL`, `HA_TOKEN` or `MCP_API_KEY` is unset
or empty. MCP is then served only at `/app/<MCP_API_KEY>/<HASH>/mcp`; see "Authentication"
in the README for the hash, the keyless loopback-only rule, and why the server must sit
behind TLS.
