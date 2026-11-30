#!/usr/bin/env python3
"""panel: the catalog explorer plus the usage of the hosted MCP, for the home installation (SC-6842).

    /opt/venv/bin/python /app/tools/panel.py        (Deployment skills-panel; PORT, 8080 by default)

`/` is the same page as the public explorer (`publico/plantilla/docs/index.html`); here it also answers `api/uso`, so
it shows the Usage and Logs tabs. `/catalog.json` is the WHOLE catalog of the main branch (GitHub tarball, every TTL;
whatever does not validate stays out, as in the MCP), with what is new compared with main NOVEDADES_DIAS days ago
(SC-6852: the DGX dashboard shows it in its What's new tab). `/api/uso` and `/api/logs` ask Loki (LOKI_URL) for the
`skills.tools_call` lines the MCP writes (skills_mcp/server.py, `_uso`): Loki never reaches the browser.

Filters: from/to (`desde`/`hasta`, YYYY-MM-DD, UTC; at most RETENTION_DAYS back), user, skill and tool, validated before
they enter LogQL. The login is not handled here: the IngressRoute (sso-chain, Keycloak) or, for the DGX dashboard, its
backend (verified JWT; SC-6852) puts it in front, and the NetworkPolicy only lets in Traefik and that backend.

Another installation (CloudBlue, SC-6983) runs the same image with another environment: CATALOG_JSON serves an already
generated catalog.json (the public repository's) instead of the private main; LOKI_SELECTOR reads other lines shaped
like the contract (its gateway access log; ARCHITECTURE.md, CloudBlue section) and LOKI_RETENTION_DAYS is its Loki
retention. The former names CATALOGO_JSON and LOKI_RETENCION_DIAS are still read, as deprecated aliases.
"""
import datetime as dt
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import httpx
import yaml

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [RAIZ, os.path.join(RAIZ, "tools")]
import genera_publico  # noqa: E402
from skills_mcp import catalogo, github  # noqa: E402
from skills_mcp.formato import NOMBRE_SKILL, validar_texto  # noqa: E402

LOKI = os.environ.get("LOKI_URL", "http://loki-gateway.monitoring.svc.cluster.local")
HTML = os.path.join(RAIZ, "publico", "plantilla", "docs", "index.html")
# CONTRACT: skills.uso.tools_call.v1
SELECTOR = os.environ.get(
    "LOKI_SELECTOR", '{namespace="skills-catalog", container="skills-mcp"} |= "skills.tools_call" | json | __error__=""')
CATALOG_JSON = os.environ.get("CATALOG_JSON") or os.environ.get("CATALOGO_JSON")  # CATALOGO_JSON: deprecated
TOOLS = ("skill_search", "skill_load", "skill_propose", "skill_buscar")
USUARIO = re.compile(r"^[\w.@+-]{1,64}$")
# days: Loki retention_period (336 h at home); LOKI_RETENCION_DIAS is the deprecated name
RETENTION_DAYS = int(os.environ.get("LOKI_RETENTION_DAYS") or os.environ.get("LOKI_RETENCION_DIAS") or "14")
LOGS_MAX = 300
TTL = 300
NOVEDADES_DIAS = 7
HTTP = httpx.Client(timeout=30)
_cat = {"t": None, "json": None}
_antes = {}  # sha of main NOVEDADES_DIAS days ago -> {name: version}: changes once a day


def _versiones(textos):
    return {n: genera_publico.parsear_frontmatter(t)[0].get("version") for n, t in textos.items()}


def novedades(gh, ahora):
    """What changed in main since NOVEDADES_DIAS days ago (the last commit before that UTC midnight)."""
    desde = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=NOVEDADES_DIAS)).date().isoformat()
    r = gh.http.get(gh._ruta("repos", gh.repo, "commits"), params={"sha": "main", "until": f"{desde}T00:00:00Z", "per_page": 1},
                    headers=gh._h(gh._token()))
    r.raise_for_status()
    sha = r.json()[0]["sha"]
    if sha not in _antes:
        _antes.clear()
        _antes[sha] = _versiones(catalogo.leer_tarball(gh.tarball(sha))[0])
    return genera_publico.novedades(_antes[sha], _versiones(ahora), desde)


def catalogo_json():
    """The main branch catalog in the explorer's shape; if GitHub fails, the last good one."""
    if CATALOG_JSON:  # another installation: only the public catalog, no GitHub and no private main
        try:
            with open(CATALOG_JSON, "rb") as f:
                return f.read()
        except OSError as e:
            print(f"panel: CATALOG_JSON is not readable ({type(e).__name__})", file=sys.stderr)
            return None
    if _cat["json"] is None or time.monotonic() - _cat["t"] >= TTL:
        try:
            gh = github.desde_entorno()
            textos, fuentes_txt, _ = catalogo.leer_tarball(gh.tarball("main"))
            fuentes = yaml.safe_load(fuentes_txt or "{}").get("fuentes") or []
            triples = [(f["repo"], f.get("prefijo") or "", f["tipo"]) for f in fuentes]
            textos = {n: t for n, t in textos.items() if not validar_texto(t, n, None, triples)[0]}
            try:
                nov = novedades(gh, textos)
            except Exception as e:  # without what is new, the catalog is served anyway
                print(f"panel: what is new not computed ({type(e).__name__})", file=sys.stderr)
                nov = None
            _cat["json"] = json.dumps(genera_publico.catalogo_json(
                textos, fuentes, tag=None, repo=gh.repo, ref="main", base="skills/", novedades=nov,
                instalar=["# home sessions: the gateway skills MCP already has it"]), ensure_ascii=False).encode()
        except Exception as e:  # the type only: the text of an HTTP error carries the URL with its token
            print(f"panel: catalog not reloaded ({type(e).__name__})", file=sys.stderr)
        _cat["t"] = time.monotonic()
    return _cat["json"]


def filtros(q):
    """(start, end, LogQL filter) from the parameters, validated; ValueError with the reason otherwise."""
    hoy = dt.datetime.now(dt.timezone.utc).date()
    try:
        hasta = min(dt.date.fromisoformat(q.get("hasta") or hoy.isoformat()), hoy)
        desde = max(dt.date.fromisoformat(q.get("desde") or (hasta - dt.timedelta(days=6)).isoformat()),
                    hoy - dt.timedelta(days=RETENTION_DAYS - 1))
    except ValueError:
        raise ValueError("invalid date: YYYY-MM-DD") from None
    if desde > hasta:
        raise ValueError("the start date is after the end date")
    f = ""
    # fullmatch: with `match`, `$` lets a trailing newline through (security, SC-6842)
    for clave, valida in (("user", USUARIO.fullmatch), ("skill", NOMBRE_SKILL.fullmatch), ("tool", TOOLS.__contains__)):
        v = q.get(clave)
        if v and not valida(v):
            raise ValueError(f"invalid {clave}")
        f += f' | {clave}="{v}"' if v else ""
    inicio = dt.datetime.combine(desde, dt.time(), dt.timezone.utc)
    return inicio, dt.datetime.combine(hasta + dt.timedelta(days=1), dt.time(), dt.timezone.utc), f


def _ns(t):
    return str(int(t.timestamp()) * 10**9)


def _loki(ruta, **params):
    r = HTTP.get(f"{LOKI}/loki/api/v1/{ruta}", params=params)
    r.raise_for_status()
    return r.json()["data"]["result"]


def uso(q):
    inicio, fin, f = filtros(q)
    s, rango = SELECTOR + f, f"[{int((fin - inicio).total_seconds())}s]"

    def por(expr, *etiquetas):
        res = _loki("query", query=expr, time=_ns(fin))
        filas = [(*(m["metric"].get(e, "") for e in etiquetas), float(m["value"][1])) for m in res]
        return sorted(filas, key=lambda x: (-x[-1], x[:-1]))

    consultas = {
        "por_tool": (f"sum by (tool) (count_over_time({s} {rango}))", "tool"),
        "cargadas": (f'sum by (skill) (count_over_time({s} | tool="skill_load" {rango}))', "skill"),
        "por_user": (f"sum by (user) (count_over_time({s} {rango}))", "user"),
        "busquedas": (f'topk(20, sum by (query) (count_over_time({s} | tool="skill_search" {rango})))', "query"),
        "errores": (f'sum by (tool, error) (count_over_time({s} | ok="false" {rango}))', "tool", "error"),
        "p50": (f"quantile_over_time(0.5, {s} | unwrap duration_ms | __error__=\"\" {rango}) by (tool)", "tool"),
        "p95": (f"quantile_over_time(0.95, {s} | unwrap duration_ms | __error__=\"\" {rango}) by (tool)", "tool"),
        "sesiones": (f'count(sum by (session) (count_over_time({s} | session!="" {rango})))',),
    }
    with ThreadPoolExecutor(len(consultas) + 1) as ex:
        fut = {k: ex.submit(por, *v) for k, v in consultas.items()}
        dia = ex.submit(_loki, "query_range", query=f"sum by (tool) (count_over_time({s} [1d]))",
                        start=_ns(inicio + dt.timedelta(days=1)), end=_ns(fin), step="86400")
        r = {k: v.result() for k, v in fut.items()}
        por_dia = {}
        for serie in dia.result():
            for t, n in serie["values"]:  # point t counts (t-1d, t]: it is the previous day
                d = (dt.datetime.fromtimestamp(t, dt.timezone.utc) - dt.timedelta(days=1)).date().isoformat()
                por_dia.setdefault(d, {"dia": d})[serie["metric"].get("tool", "")] = int(float(n))
    enteros = lambda filas: [[a, int(n)] for a, n in filas]  # noqa: E731
    return {
        "desde": inicio.date().isoformat(), "hasta": (fin - dt.timedelta(days=1)).date().isoformat(),
        "total": int(sum(n for _, n in r["por_tool"])), "por_tool": {t: int(n) for t, n in r["por_tool"]},
        "cargadas": enteros(r["cargadas"]), "por_user": enteros(r["por_user"]), "busquedas": enteros(r["busquedas"]),
        "usuarios": sum(1 for u, _ in r["por_user"] if u),
        "errores": [{"tool": t, "error": e, "n": int(n)} for t, e, n in r["errores"]],
        "latencias": {t: {"p50": p, "p95": dict(r["p95"]).get(t)} for t, p in sorted(r["p50"])},
        "sesiones": int(r["sesiones"][0][0]) if r["sesiones"] else 0,
        "por_dia": [por_dia[d] for d in sorted(por_dia)],
    }


def logs(q):
    inicio, fin, f = filtros(q)
    res = _loki("query_range", query=SELECTOR + f, start=_ns(inicio),
                end=_ns(fin), limit=str(LOGS_MAX), direction="backward")
    eventos = []
    for serie in res:
        for _, linea in serie["values"]:
            try:
                eventos.append(json.loads(linea))
            except ValueError:
                continue
    eventos.sort(key=lambda e: e.get("ts") or "", reverse=True)
    return {"eventos": eventos[:LOGS_MAX]}


class Panel(BaseHTTPRequestHandler):
    # The error codes (catalogo_no_disponible, no_encontrado, loki_no_disponible) belong to the contract
    # http.skills-panel.api.v1 that the DGX dashboard consumes: they stay as they are; the page shows them in English.
    def _responde(self, codigo, cuerpo, tipo="application/json"):
        self.send_response(codigo)
        self.send_header("Content-Type", f"{tipo}; charset=utf-8")
        self.send_header("Content-Length", str(len(cuerpo)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(cuerpo)

    def do_GET(self):  # noqa: N802
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        try:
            if url.path in ("/", "/index.html"):
                with open(HTML, "rb") as f:
                    return self._responde(200, f.read(), "text/html")
            if url.path == "/healthz":
                return self._responde(200, b"ok", "text/plain")
            if url.path == "/catalog.json":
                datos = catalogo_json()
                return self._responde(200, datos) if datos else self._responde(502, b'{"error":"catalogo_no_disponible"}')
            api = {"/api/uso": uso, "/api/logs": logs}.get(url.path)
            if api is None:
                return self._responde(404, b'{"error":"no_encontrado"}')
            return self._responde(200, json.dumps(api(q), ensure_ascii=False).encode())
        except ValueError as e:
            return self._responde(400, json.dumps({"error": str(e)}, ensure_ascii=False).encode())
        except httpx.HTTPError as e:
            print(f"panel: Loki is not answering ({type(e).__name__})", file=sys.stderr)
            return self._responde(502, b'{"error":"loki_no_disponible"}')

    def log_message(self, fmt, *args):  # one line per request, without the query (it carries user filters)
        print(f"panel: {self.command} {urlparse(self.path).path} {args[1] if len(args) > 1 else ''}", file=sys.stderr)


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), Panel).serve_forever()
