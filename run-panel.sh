#!/bin/sh
# The catalog panel: python tools/panel.py on $PORT (default 8080). Serves $CATALOG_JSON (default: the baked catalog)
# as /catalog.json and asks Loki ($LOKI_URL, $LOKI_SELECTOR, $LOKI_RETENTION_DAYS) for /api/uso and /api/logs.
# CATALOGO_JSON and LOKI_RETENCION_DIAS, the former names, are still read as deprecated aliases.
set -eu
export PORT="${PORT:-8080}"
export CATALOG_JSON="${CATALOG_JSON:-${CATALOGO_JSON:-/opt/catalogo/docs/catalog.json}}"
cd /app
exec python tools/panel.py
