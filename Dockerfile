# syntax=docker/dockerfile:1
# skills-catalog-cloud: the public skills catalog (pinned in VERSIONS) plus the `skills` MCP server and the catalog
# panel, in one image. Public data only. Two commands, no entrypoint:
#   run-mcp.sh    mcp-stdio-pool-bridge on :3018 (/mcp, /healthz) running `python -m skills_mcp.server` on stdio
#   run-panel.sh  python tools/panel.py on :8080 (/, /catalog.json, /healthz, /api/uso, /api/logs; English UI)

ARG PYTHON_IMAGE=python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
ARG NODE_IMAGE=node:22-bookworm-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb

# Catalog checkout at the pinned tag. Fails if the tag no longer resolves to the pinned commit.
FROM ${PYTHON_IMAGE} AS catalog
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY VERSIONS /tmp/VERSIONS
RUN set -eu; . /tmp/VERSIONS; \
    git -c advice.detachedHead=false clone --quiet --depth 1 --branch "$CATALOG_TAG" \
        "https://github.com/${CATALOG_REPO}.git" /opt/catalogo; \
    got="$(git -C /opt/catalogo rev-parse HEAD)"; \
    if [ "$got" != "$CATALOG_COMMIT" ]; then \
        echo "catalog: $CATALOG_TAG is $got, VERSIONS pins $CATALOG_COMMIT" >&2; exit 1; \
    fi; \
    rm -rf /opt/catalogo/.git; \
    test -f /opt/catalogo/plugins/catalogo/skills/_fuentes.yaml; \
    test -f /opt/catalogo/docs/catalog.json

# mcp-stdio-pool-bridge with its locked production dependencies.
FROM ${NODE_IMAGE} AS bridge
WORKDIR /opt/bridge
COPY bridge/package.json bridge/package-lock.json ./
RUN npm ci --omit=dev --no-audit --no-fund && npm cache clean --force
COPY bridge/pool-bridge.mjs ./

FROM ${PYTHON_IMAGE}
LABEL org.opencontainers.image.title="skills-catalog-cloud" \
      org.opencontainers.image.description="Public skills catalog with the skills MCP server and the catalog panel" \
      org.opencontainers.image.licenses="Apache-2.0"

# Debian security updates on top of the pinned base: consumers mirror this image behind a gate that refuses any fixable
# CRITICAL or HIGH finding, and the base digest lags the bookworm security archive.
RUN apt-get update \
    && apt-get -y upgrade --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

COPY --from=bridge /usr/local/bin/node /usr/local/bin/node
COPY --from=bridge /opt/bridge /opt/bridge

COPY app/skills_mcp/requirements.txt /app/skills_mcp/requirements.txt
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --disable-pip-version-check pip==26.2.2 \
    && /opt/venv/bin/pip install --no-cache-dir --disable-pip-version-check -r /app/skills_mcp/requirements.txt \
    && /opt/venv/bin/pip uninstall -y --disable-pip-version-check pip
# pip leaves the venv once it has installed the requirements: nothing runs it, and its vendored copies of urllib3,
# msgpack and setuptools would only add findings to the image scan.

COPY app /app
COPY --from=catalog /opt/catalogo /opt/catalogo
COPY --chmod=0755 run-mcp.sh run-panel.sh /usr/local/bin/
COPY VERSIONS LICENSE NOTICE /usr/share/doc/skills-catalog-cloud/

ENV PATH=/opt/venv/bin:$PATH \
    PYTHONPATH=/app \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    CATALOGO_DIR=/opt/catalogo/plugins/catalogo
# No CATALOG_JSON here: run-panel.sh defaults it to the baked catalog.json, after the deprecated CATALOGO_JSON, so an
# image-level default cannot shadow either name.

WORKDIR /app
USER 65534:65534
ENTRYPOINT []
CMD ["run-mcp.sh"]
