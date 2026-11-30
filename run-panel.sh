#!/bin/sh
# The catalog panel: python tools/panel.py on $PORT (default 8080). Serves $CATALOGO_JSON (default: the baked
# catalog) as /catalog.json and asks Loki ($LOKI_URL, $LOKI_SELECTOR, $LOKI_RETENCION_DIAS) for /api/uso and /api/logs.
set -eu
export PORT="${PORT:-8080}"
export CATALOGO_JSON="${CATALOGO_JSON:-/opt/catalogo/docs/catalog.json}"
cd /app
exec python tools/panel.py
