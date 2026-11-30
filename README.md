# skills-catalog-cloud

A container image that serves the public [skills catalog](https://github.com/pocharlies-org/skills-catalog) as a hosted
MCP server and a web panel, for installations that run their own copy (CloudBlue first) without access to the
catalog's private source repository.

Image: `ghcr.io/pocharlies-org/skills-catalog-cloud:<tag>` (GitHub Container Registry, public, multi-arch
`linux/amd64` + `linux/arm64`). Pin it by digest: the release workflow prints `<tag>@sha256:…` in its summary.

> **This repository holds only public data.** The catalog is the public, tagged `pocharlies-org/skills-catalog`; the
> code is the MCP server, the panel and the stdio-to-HTTP bridge. No private skills, credentials, usage data, personal
> data or deployment manifests of any installation live here or in the image.

## What is inside

| Path in the image | What | Source and version |
|---|---|---|
| `/opt/catalogo/` | Full checkout of the public catalog: `plugins/catalogo/skills/` (136 skills) and `docs/catalog.json` | `pocharlies-org/skills-catalog` tag `v2026.11.27.2`, commit `d3316ce2d10f` |
| `/app/skills_mcp/` | The `skills` MCP server: `skill_search`, `skill_load` (plus `skill_propose`, `skill_buscar`, which need credentials this image does not carry) | catalog source repository, commit `032ca76f69cf` |
| `/app/tools/panel.py`, `/app/publico/plantilla/docs/index.html` | The panel (English UI): the catalog explorer page, `/catalog.json`, and the Usage/Logs tabs fed by Loki | same commit, plus the patches in `integrations/` |
| `/opt/bridge/` | `mcp-stdio-pool-bridge`: serves a stdio MCP server over MCP streamable HTTP, with a pooled child process | 0.1.9; since v0.3.0 its lockfile is refreshed for security fixes (`@modelcontextprotocol/sdk` 1.32.2, `body-parser` 1.20.9, `proxy-addr` 2.0.8) |
| `/opt/venv/` | Python venv from `app/skills_mcp/requirements.txt` (`mcp==1.30.0`, `httpx==0.28.1`, `pyyaml==6.0.2`); pip is removed once the requirements are installed | PyPI |
| base | `python:3.12-slim-bookworm` (Python 3.12.16) plus the `node` binary of `node:22-bookworm-slim` (Node 22.23.5), both pinned by digest in the `Dockerfile`; the final stage applies the Debian security updates available at build time | Docker Official Images |

`VERSIONS` pins every upstream piece. Runs as uid/gid `65534`, `HOME=/tmp`, works with a read-only root filesystem
(mount an `emptyDir` on `/tmp`). Since v0.3.0 the image has no CRITICAL or HIGH finding with a fixed version in a
Trivy 0.76.2 scan (`--scanners vuln,secret`), so it passes mirrors that gate on that rule.

Vendored code is byte-identical to its source, with two exceptions:

- `app/tools/genera_publico.py`: its `FUERA` exclusion list (terms of the source installation that must never reach a
  public tree) is empty here, and two comments that named private repositories are reworded. The panel only imports
  that module; this image never generates a catalog tree.
- `app/tools/panel.py` and `app/publico/plantilla/docs/index.html` (since v0.3.0): the panel UI, its error messages and
  its comments are in English, and the panel reads `CATALOG_JSON` and `LOKI_RETENTION_DAYS` (the former Spanish names
  are still read as deprecated aliases). The catalog data itself is untouched: the page shows English labels for the
  catalog's fixed values (`candidata` is shown as "candidate", `ficha` as "reference") and filters on the raw values.
  `integrations/k8s-skills-catalog-pocharlies/` carries these changes as patches for the source repository, so the
  next vendoring brings them back byte-identical.

The API between the page and the panel keeps its names (`/api/uso`, `/api/logs`, the `desde`/`hasta` query parameters,
the JSON keys and the error codes `loki_no_disponible`, `catalogo_no_disponible`, `no_encontrado`, which the page shows
in English), and so does the MCP server (tool arguments and messages): both are contracts shared with the source
installation and its other consumers.

## Run

The image has no entrypoint. Pick the process with the command (`CMD` defaults to `run-mcp.sh`):

```bash
IMG=ghcr.io/pocharlies-org/skills-catalog-cloud:v0.3.0

# MCP server: streamable HTTP on :3018, path /mcp, health /healthz
docker run --rm -p 3018:3018 "$IMG" run-mcp.sh

# Panel: explorer on :8080 (/, /catalog.json, /healthz; /api/uso and /api/logs need Loki)
docker run --rm -p 8080:8080 "$IMG" run-panel.sh

# MCP over stdio (what the bridge runs), e.g. for a local client
docker run -i --rm "$IMG" python -m skills_mcp.server
```

In Kubernetes, run two Deployments from the same image with `command: ["run-mcp.sh"]` and `command: ["run-panel.sh"]`.
Put the identity in front (a gateway with SSO for the MCP, an auth proxy for the panel): neither process authenticates
callers.

## Environment

| Variable | Used by | Default | Meaning |
|---|---|---|---|
| `PORT` | both | `3018` (`run-mcp.sh`), `8080` (`run-panel.sh`) | Listening port |
| `CATALOGO_DIR` | MCP | `/opt/catalogo/plugins/catalogo` | Catalog folders the MCP loads, separated by `:`; with the same skill name, the later path wins (add your own skills after the baked one) |
| `CATALOG_JSON` | panel | `/opt/catalogo/docs/catalog.json` (set by `run-panel.sh`) | Generated `catalog.json` the panel serves as `/catalog.json`. Renamed in v0.3.0 from `CATALOGO_JSON`, which is still read as a deprecated alias |
| `LOKI_URL` | panel | `http://loki-gateway.monitoring.svc.cluster.local` | Loki base URL for the Usage and Logs tabs |
| `LOKI_SELECTOR` | panel | the source installation's selector | LogQL selector that yields lines shaped like the `skills.uso.tools_call.v1` contract (`ev`, `ts`, `tool`, `user`, `session`, `ok`, `duration_ms`, optionally `skill`/`query`); rebuild them from your gateway access log with `line_format` |
| `LOKI_RETENTION_DAYS` | panel | `14` | Loki retention in days: the panel never asks for older data. Renamed in v0.3.0 from `LOKI_RETENCION_DIAS`, which is still read as a deprecated alias |
| `STDIO_CMD` | MCP | `python -m skills_mcp.server` | Command the bridge runs on stdio |
| `SESSION_TIMEOUT_MS`, `BACKEND_IDLE_TIMEOUT_MS`, `LOG_LEVEL` | MCP (bridge) | `600000`, `300000`, `info` | Bridge session and child idle timeouts, log level |
| `GITHUB_TOKEN_FILE` | MCP | unset | Optional file with a GitHub token for reading the source of reference skills (`tipo: ficha`; anonymous: 60 requests/hour) |
| `LITELLM_URL`, `LITELLM_KEY` | MCP | unset | Optional OpenAI-compatible proxy serving `bge-m3`: adds semantic search to the text (BM25) search |

Network: `skill_search` and `skill_load` of copied skills work offline. `skill_load` of a reference skill (`tipo: ficha`,
a skill that only points at its origin repository) reads it from `api.github.com`; without egress it answers
`error fuente_no_disponible`.

## Release

1. To move to a new catalog tag, change the `CATALOG_*` lines of `VERSIONS` and commit.
2. Push a tag `vX.Y.Z`. `.github/workflows/release.yml` builds the image, smoke-tests it (`tests/smoke.py`: panel
   with a read-only root filesystem and the English page, MCP over stdio, MCP through the bridge), and pushes
   `linux/amd64` + `linux/arm64` with provenance and SBOM to `ghcr.io/<owner>/skills-catalog-cloud:<tag>`; also to
   Docker Hub when the repository has the secrets `DOCKERHUB_USERNAME`, `DOCKERHUB_TOKEN` and the variable
   `DOCKERHUB_NAMESPACE`.

Local check:

```bash
docker build -t skills-catalog-cloud:local .
docker run -d -p 8080:8080 skills-catalog-cloud:local run-panel.sh
docker run -d -p 3018:3018 skills-catalog-cloud:local run-mcp.sh
python3 tests/smoke.py panel http://127.0.0.1:8080 136
python3 tests/smoke.py http http://127.0.0.1:3018
python3 tests/smoke.py stdio docker run -i --rm skills-catalog-cloud:local python -m skills_mcp.server
```

## Upstream patches

`integrations/` holds changes made here to vendored code, as patches for its source repository. They are applied there
by a person, never by this repository's automation: see `integrations/README.md`.

## License

Apache-2.0 (`LICENSE`). Third-party skills and dependencies keep their own licenses: `NOTICE`.
