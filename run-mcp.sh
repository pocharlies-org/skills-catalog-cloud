#!/bin/sh
# The `skills` MCP over streamable HTTP: mcp-stdio-pool-bridge listens on $PORT (default 3018; path /mcp, health
# /healthz) and runs $STDIO_CMD (default `python -m skills_mcp.server`) on stdio against $CATALOGO_DIR.
set -eu
export PORT="${PORT:-3018}"
export STDIO_CMD="${STDIO_CMD:-python -m skills_mcp.server}"
export CATALOGO_DIR="${CATALOGO_DIR:-/opt/catalogo/plugins/catalogo}"
cd /app
exec node /opt/bridge/pool-bridge.mjs
