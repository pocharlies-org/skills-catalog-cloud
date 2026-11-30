#!/usr/bin/env python3
"""panel — el explorador del catálogo con el uso del MCP alojado, para la casa (SC-6842).

    /opt/venv/bin/python /app/tools/panel.py        (Deployment skills-panel; PORT, 8080 por defecto)

`/` es la misma página que el explorador público (`publico/plantilla/docs/index.html`); aquí además responde
`api/uso`, así que enseña las pestañas Uso y Logs. `/catalog.json` es el catálogo ENTERO de la rama principal (tarball
de GitHub, cada TTL; lo que no valida no entra, como en el MCP), con sus novedades frente a main de hace NOVEDADES_DIAS
días (SC-6852: el DGX dashboard las enseña en su pestaña Novedades). `/api/uso` y `/api/logs` preguntan a Loki (LOKI_URL)
por las líneas `skills.tools_call` que escribe el MCP (skills_mcp/server.py, `_uso`): Loki nunca llega al navegador.

Filtros: desde/hasta (AAAA-MM-DD, UTC; como mucho RETENCION días atrás), user, skill y tool, validados antes de entrar en
LogQL. El login no es de aquí: lo pone la IngressRoute (sso-chain, Keycloak) o, para el DGX dashboard, su backend (JWT
verificado; SC-6852), y la NetworkPolicy solo deja entrar a Traefik y a ese backend.

Otra instalación (CloudBlue, SC-6983) usa la misma imagen con otro entorno: CATALOGO_JSON sirve un catalog.json ya
generado (el del repo público) en vez del main privado; LOKI_SELECTOR lee otras líneas con la forma del contrato (el
access log de su gateway, ARCHITECTURE.md § Otra instalación) y LOKI_RETENCION_DIAS es la retención de su Loki.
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
CATALOGO_JSON = os.environ.get("CATALOGO_JSON")
TOOLS = ("skill_search", "skill_load", "skill_propose", "skill_buscar")
USUARIO = re.compile(r"^[\w.@+-]{1,64}$")
RETENCION = int(os.environ.get("LOKI_RETENCION_DIAS", "14"))  # días: retention_period de Loki (en casa, 336 h)
LOGS_MAX = 300
TTL = 300
NOVEDADES_DIAS = 7
HTTP = httpx.Client(timeout=30)
_cat = {"t": None, "json": None}
_antes = {}  # sha de main de hace NOVEDADES_DIAS días → {nombre: version}: cambia una vez al día


def _versiones(textos):
    return {n: genera_publico.parsear_frontmatter(t)[0].get("version") for n, t in textos.items()}


def novedades(gh, ahora):
    """Qué cambió en main desde hace NOVEDADES_DIAS días (el último commit antes de esa medianoche UTC)."""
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
    """El catálogo de la rama principal en la forma del explorador; si GitHub falla, el último bueno."""
    if CATALOGO_JSON:  # otra instalación: solo el catálogo público, sin GitHub ni el main privado
        try:
            with open(CATALOGO_JSON, "rb") as f:
                return f.read()
        except OSError as e:
            print(f"panel: CATALOGO_JSON no se lee ({type(e).__name__})", file=sys.stderr)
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
            except Exception as e:  # sin novedades el catálogo se sirve igual
                print(f"panel: novedades no calculadas ({type(e).__name__})", file=sys.stderr)
                nov = None
            _cat["json"] = json.dumps(genera_publico.catalogo_json(
                textos, fuentes, tag=None, repo=gh.repo, ref="main", base="skills/", novedades=nov,
                instalar=["# sesiones de casa: el MCP skills de la gateway ya lo trae"]), ensure_ascii=False).encode()
        except Exception as e:  # solo el tipo: el texto de un error HTTP lleva la URL con su token
            print(f"panel: catálogo no recargado ({type(e).__name__})", file=sys.stderr)
        _cat["t"] = time.monotonic()
    return _cat["json"]


def filtros(q):
    """(inicio, fin, filtro LogQL) de los parámetros, validados; ValueError con el motivo si no."""
    hoy = dt.datetime.now(dt.timezone.utc).date()
    try:
        hasta = min(dt.date.fromisoformat(q.get("hasta") or hoy.isoformat()), hoy)
        desde = max(dt.date.fromisoformat(q.get("desde") or (hasta - dt.timedelta(days=6)).isoformat()),
                    hoy - dt.timedelta(days=RETENCION - 1))
    except ValueError:
        raise ValueError("fecha inválida: AAAA-MM-DD") from None
    if desde > hasta:
        raise ValueError("desde es posterior a hasta")
    f = ""
    # fullmatch: con `match`, `$` deja pasar un salto de línea final (security, SC-6842)
    for clave, valida in (("user", USUARIO.fullmatch), ("skill", NOMBRE_SKILL.fullmatch), ("tool", TOOLS.__contains__)):
        v = q.get(clave)
        if v and not valida(v):
            raise ValueError(f"{clave} inválido")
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
            for t, n in serie["values"]:  # el punto t cuenta (t-1d, t]: es el día anterior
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
            print(f"panel: Loki no responde ({type(e).__name__})", file=sys.stderr)
            return self._responde(502, b'{"error":"loki_no_disponible"}')

    def log_message(self, fmt, *args):  # una línea por petición, sin la query (lleva filtros de usuario)
        print(f"panel: {self.command} {urlparse(self.path).path} {args[1] if len(args) > 1 else ''}", file=sys.stderr)


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), Panel).serve_forever()
