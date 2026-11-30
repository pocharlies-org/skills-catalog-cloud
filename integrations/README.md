# Upstream patches

The MCP server and the panel in `app/` are vendored from the catalog's private source repository,
`pocharlies-org/k8s-skills-catalog-pocharlies` (`VERSIONS`: `APP_COMMIT`). When this repository changes a vendored file,
the change is also written here as a patch for the source repository, so the source can take it and the next vendoring
is byte-identical again.

These patches carry code only: no credentials, no usage data, no deployment manifests. Nothing here is applied
automatically. A maintainer of the source repository applies them there, by hand, through a normal pull request.

## `k8s-skills-catalog-pocharlies/`

Paths in the patches are relative to the root of the source repository (`patch -p1`).

| Patch | Base | What |
|---|---|---|
| `v0.3.0.patch` | `032ca76` | The source repository's own changes to `tools/` and `skills_mcp/` between the vendored commit `032ca76` and its `main`, taken when v0.3.0 was cut (2026-11-30): `git diff 032ca76..main -- tools/ skills_mcp/`. Empty: `main` was still `032ca76`, so there was nothing new to vendor. Kept as the record of that check |
| `v0.3.0-english.patch` | `032ca76` | What v0.3.0 changed on top of the vendored files: the panel page (`publico/plantilla/docs/index.html`) and the panel (`tools/panel.py`) in English, and the env vars `CATALOGO_JSON` -> `CATALOG_JSON` and `LOKI_RETENCION_DIAS` -> `LOKI_RETENTION_DAYS` (the former names are still read as deprecated aliases). It also updates `tests/test_panel.py` for the renamed module attribute and adds a test for the aliases |

Not in the patches: the image hardening of v0.3.0 (`apt-get upgrade` in the final stage, pip removed from the venv,
the refreshed `bridge/package-lock.json`). Those belong to this repository's `Dockerfile` and vendored bridge, not to
the source repository's code.

What `v0.3.0-english.patch` keeps unchanged, on purpose: the API between the page and the panel (`/api/uso`,
`/api/logs`, the `desde`/`hasta` parameters, the JSON keys, and the error codes `loki_no_disponible`,
`catalogo_no_disponible`, `no_encontrado`, which belong to the `http.skills-panel.api.v1` contract and which the page
now shows in English), the `skills.uso.tools_call.v1` usage line, and the catalog data (the page shows English labels
for its fixed values and filters on the raw values).

### Applying them in the source repository

```bash
cd k8s-skills-catalog-pocharlies          # a clean checkout whose tools/ and publico/ still match 032ca76
git switch -c english-panel
patch -p1 --dry-run < .../integrations/k8s-skills-catalog-pocharlies/v0.3.0-english.patch
patch -p1 < .../integrations/k8s-skills-catalog-pocharlies/v0.3.0-english.patch
pytest tests/test_panel.py
```

Checked before publishing (2026-11-30): `patch -p1 --dry-run` applies all three files cleanly to a `git archive` of
`032ca76`, and `tests/test_panel.py` passes after the patch (11 tests, including the new alias test). The rest of the
source test suite gives the same result before and after the patch (212 passed before, 213 after with the new test;
the same 4 failures both times, in tests/test_importar.py, tests/test_pr_watch.py and tests/test_validate_skills.py,
which do not touch the panel; tests/test_evaluar.py needs `inspect_ai` and was not run).

After the patch, the source repository's own documents (`ARCHITECTURE.md`, the CloudBlue section, and the
`http.skills-panel.api.v1` note in `CONTRACTS.yaml`) still name `CATALOGO_JSON` and `LOKI_RETENCION_DIAS`: they keep
working as aliases, and the documents can move to the new names whenever convenient.
