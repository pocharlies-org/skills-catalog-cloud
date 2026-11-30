"""MCP `skills` (SC-1821): `skill_search`, `skill_load`, `skill_propose` y `skill_buscar` (SC-4383).

`skill_load` sirve también los ficheros de apoyo (SC-4695) con el modelo de datos de la extensión Skills de
MCP (SEP-2640, `io.modelcontextprotocol/skills`): manifiesto con ruta, bytes y sha256 de cada fichero, y
lectura por ruta relativa al directorio de la skill. Por tool y no por `skills/list` + `resources/read`:
ni Claude Code ni Hermes implementan aún la extensión, ni el SDK de Python la publica (05-11-2026).

Transporte stdio (en casa lo lanza mcp-stdio-pool-bridge en el pod; instalado como plugin, Claude Code). Las herramientas devuelven texto plano:
las respuestas de error son `error <codigo>` y las de aviso `aviso: <codigo>`, en línea propia.
Configuración por entorno: CATALOGO_DIR (catálogos en disco, separados por `:`; gana la ruta posterior), CATALOGO_REPO, GITHUB_TOKEN_FILE,
SKILLS_WRITE_TOKEN_FILE (propuestas), LITELLM_URL y LITELLM_KEY (embeddings; sin ellas, búsqueda solo de texto),
SKILLS_RECONOCIDOS (repos de skills para skill_buscar, separados por `:`), SKILLS_USO_LOG (uso, abajo).

Uso (SC-6842): con SKILLS_USO_LOG (una ruta), una línea JSON por tools/call con ts, tool, skill o query, results,
duration_ms, ok, error, session y user. Solo lo define el Deployment de casa; el plugin local por stdio no escribe ni envía
datos de uso. `user` y `session` los pone el puente HTTP, nunca el cliente: ver `_quien`.
"""
import base64
import datetime
import functools
import hashlib
import inspect
import json
import logging
import os
import posixpath
import re
import sys
import time
from collections import deque

import httpx
import yaml
from mcp.server.fastmcp import FastMCP

from . import catalogo, github, indice
from .formato import NOMBRE_SKILL, ORIGENES, SECRETO, partir, una_linea, validar_texto
from .github import BusquedaNoDisponible, EscrituraNoDisponible, FuenteNoDisponible

# vigentes = verificada + candidata (SC-4695): las verificadas son casi todas fichas que el consumidor ya lleva
# nativas; las candidatas las fusiona el LLM local al pasar su CI (SC-6576) y skill_load las sirve con su aviso.
ESTADOS_BUSQUEDA = ("vigentes", "verificada", "candidata", "todas")
LIMITE_MAX, LIMITE_DEFECTO = 20, 10
TOPE_RESPUESTA = 2000  # por debajo de los 2048 B del contrato
PIE_MAX = 210  # reserva para «… N más» y la línea que manda cargar la ficha
DESC_BUSQUEDA = 160
CARGA = "carga la ficha antes de actuar: skill_load(nombre). La descripción es un resumen, no el procedimiento."
DESC_MAX, CUERPO_MAX = 300, 64 * 1024
FICHERO_MAX = 8 * 1024 * 1024  # por fichero servido
# Tope de la extensión Skills de MCP: «SHOULD NOT exceed 512 files or 16 MiB per skill», SKILL.md incluido.
SKILL_FICHEROS_MAX, SKILL_BYTES_MAX = 512, 16 * 1024 * 1024
PROPUESTAS_HORA = 10
TEMA_MAX, CANDIDATAS_MAX = 120, 5
SHA_COMMIT = re.compile(r"[0-9a-f]{40}")
# Repos de skills reconocidos: la búsqueda pasa por ellos antes que por GitHub entero (SC-4383).
RECONOCIDOS = tuple(r for r in os.environ.get("SKILLS_RECONOCIDOS", "anthropics/skills").split(":") if r)
# En casa, /proc/1/fd/1: el stdout del contenedor, porque el stderr del hijo lo reescribe el puente con su prefijo.
USO_LOG = os.environ.get("SKILLS_USO_LOG")
USO_TEXTO_MAX = 200  # la línea entera queda bajo PIPE_BUF (4096): un write atómico, sin mezclarse con el puente
# shortcut: la sesión sale del id que pone mcp-stdio-pool-bridge (pool_<n>_<sesión>_<id>); si el puente cambia su
# forma, `session` queda null y el resto de la línea sigue (pasarla por _meta en el puente si hace falta más).
SESION_PUENTE = re.compile(r"^pool_\d+_([0-9a-f-]{36})_")

mcp = FastMCP("skills", instructions=(
    "Catálogo de skills. skill_search encuentra; skill_load trae el SKILL.md entero; "
    "skill_propose deja una candidata como PR contra el catálogo; skill_buscar "
    "registra candidatas externas sobre un tema que el catálogo no cubre."))

_gh = _cat = _idx = None
_recientes = deque()  # instantes (monotonic) de las propuestas abiertas en la última hora


def configurar(gh, cat, idx):
    global _gh, _cat, _idx
    _gh, _cat, _idx = gh, cat, idx


def _catalogo(sha=None):
    return _cat.actual(sha) if _cat else None


def _cuota_libre():
    ahora = time.monotonic()
    while _recientes and ahora - _recientes[0] > 3600:
        _recientes.popleft()
    return len(_recientes) < PROPUESTAS_HORA


def _quien():
    """(user, session) de la petición en curso. El usuario es el `x-user-name` (o `x-user-sub`) que el puente pone en
    `_meta` desde las cabeceras que sella la gateway con el JWT validado, y el puente borra las que traiga el cliente."""
    try:
        ctx = mcp._mcp_server.request_context
    except LookupError:  # llamada directa, fuera de una petición MCP (tests)
        return None, None
    extra = (ctx.meta.model_extra or {}) if ctx.meta else {}
    sesion = SESION_PUENTE.match(str(ctx.request_id))
    return extra.get("x-user-name") or extra.get("x-user-sub") or None, sesion.group(1) if sesion else None


def _uso_escribir(linea):
    try:
        fd = os.open(USO_LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, linea.encode("utf-8"))
        finally:
            os.close(fd)
    except OSError as e:  # el uso nunca tumba una tool
        print(f"uso: no se escribe ({type(e).__name__})", file=sys.stderr)


def _uso(campo):
    """Decora una tool: tras cada llamada, con USO_LOG, su línea de uso. `campo`: `skill` o `query`, el valor del
    primer argumento. results = líneas «- » de la salida (search, buscar) o 1/0 (load, propose)."""
    def decorar(fn):
        firma = inspect.signature(fn)

        @functools.wraps(fn)
        def tool(*a, **kw):
            if not USO_LOG:
                return fn(*a, **kw)
            t0, salida, error = time.monotonic(), "", None
            try:
                salida = fn(*a, **kw)
                return salida
            except Exception as e:
                error = type(e).__name__
                raise
            finally:
                if error is None and salida.startswith("error "):
                    error = salida.split()[1].rstrip(":")
                user, sesion = _quien()
                valor = str(next(iter(firma.bind_partial(*a, **kw).arguments.values()), ""))[:USO_TEXTO_MAX]
                listadas = sum(1 for ln in salida.splitlines() if ln.startswith("- "))
                # CONTRACT: skills.uso.tools_call.v1
                _uso_escribir(json.dumps({
                    "ev": "skills.tools_call",
                    "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds"),
                    "tool": fn.__name__, campo: valor,
                    "results": listadas if campo == "query" else int(error is None),
                    "duration_ms": round((time.monotonic() - t0) * 1000),
                    "ok": error is None, "error": error, "session": sesion, "user": user,
                }, ensure_ascii=False) + "\n")
        return tool
    return decorar


def _skill_md(nombre, description, origen, cuerpo, origen_url=None):
    fm = {"name": nombre, "description": description, "estado": "candidata", "origen": origen,
          **({"origen_url": origen_url} if origen_url else {}), "version": 1}
    cab = yaml.safe_dump(fm, sort_keys=False, allow_unicode=True)
    return f"---\n{cab}---\n{cuerpo}"


@mcp.tool()
@_uso("query")
def skill_search(consulta: str, estado: str = "vigentes", limite: int = LIMITE_DEFECTO) -> str:
    """Busca skills del catálogo por texto libre (BM25 y, si hay embeddings, similitud semántica).

    estado: vigentes (por defecto: verificadas y candidatas), verificada, candidata o todas (con las retiradas).
    limite: 1 a 20. Devuelve una línea por skill: nombre · estado · temas — descripción. Primera línea:
    busqueda:hibrida o busqueda:texto. Es un índice, no el procedimiento: la ficha se carga con skill_load."""
    if estado not in ESTADOS_BUSQUEDA:
        return f"error estado_invalido: {estado!r} no es vigentes, verificada, candidata ni todas"
    snap = _catalogo()
    if snap is None:
        return "error catalogo_no_cargado"
    orden, modo = _idx.buscar(snap, consulta)
    elegidas = [snap.skills[n] for n in orden
                if estado == "todas" or snap.skills[n].estado == estado
                or (estado == "vigentes" and snap.skills[n].estado != "retirada")]
    limite = min(max(limite, 1), LIMITE_MAX)
    salida = [f"busqueda:{modo}"]
    tam, mostradas = len(salida[0].encode()) + 1, 0
    if not elegidas:
        salida.append("sin resultados")
    for s in elegidas[:limite]:
        temas = ", ".join(s.temas) or "-"
        linea = f"- {s.name} · {s.estado} · {temas} — {s.description[:DESC_BUSQUEDA]}"
        if tam + len(linea.encode()) + 1 > TOPE_RESPUESTA - PIE_MAX:
            break
        salida.append(linea)
        tam += len(linea.encode()) + 1
        mostradas += 1
    if len(elegidas) > mostradas:
        salida.append(f"… {len(elegidas) - mostradas} más: acota con estado o con una consulta más concreta")
    if mostradas:
        salida.append(CARGA)
    return "\n".join(salida)


def _ruta_valida(ruta):
    """Relativa al directorio de la skill, sin `..`, sin barra inicial ni contrabarra, ya normalizada."""
    return (not ruta.startswith("/") and "\\" not in ruta and posixpath.normpath(ruta) == ruta
            and ".." not in ruta.split("/"))


def _cabecera(rel, datos):
    return f"{rel}\t{len(datos)}\tsha256:{hashlib.sha256(datos).hexdigest()}"


@mcp.tool()
@_uso("skill")
def skill_load(nombre: str, ruta: str = "", sha: str = "") -> str:
    """Devuelve el SKILL.md entero de una skill. Las fichas se leen de su repo de origen; si su contenido
    ya no coincide con el registrado, la respuesta lleva `aviso: ficha_desactualizada`.

    Si la skill trae ficheros de apoyo (references/, scripts/, assets/…), una línea `ficheros: N` lo dice.
    ruta=".": el manifiesto, una línea `ruta<TAB>bytes<TAB>sha256:…` por fichero, SKILL.md incluido.
    ruta="references/x.md": ese fichero, tras una línea `fichero: ruta<TAB>bytes<TAB>sha256:…<TAB>texto|base64`.
    sha: el commit de main que ya ves (40 hex): uno que no se había anunciado recarga el catálogo antes de servir."""
    if not NOMBRE_SKILL.match(nombre or ""):
        return "error nombre_invalido"
    if ruta and ruta != "." and not _ruta_valida(ruta):
        return "error ruta_invalida"
    if sha and not SHA_COMMIT.fullmatch(sha):
        return "error sha_invalido"
    snap = _catalogo(sha)
    if snap is None:
        return "error catalogo_no_cargado"
    skill = snap.skills.get(nombre)
    if skill is None:
        return "error skill_not_found"
    if skill.estado == "retirada":
        return "error skill_retirada"
    try:
        texto, desactualizada = snap.cuerpo(skill, _gh)
    except FuenteNoDisponible:
        return "error fuente_no_disponible"
    try:
        apoyo = snap.apoyo(skill, _gh)
    except FuenteNoDisponible:
        if ruta:
            return "error fuente_no_disponible"
        apoyo = {}  # sin el árbol de la fuente el SKILL.md se sirve igual, sin la línea de ficheros
    if not ruta:
        avisos = (["aviso: candidata"] if skill.estado == "candidata" else []) \
            + (["aviso: ficha_desactualizada"] if desactualizada else []) \
            + ([f"ficheros: {len(apoyo)} (skill_load con ruta=\".\" da el manifiesto)"] if apoyo else [])
        return "\n".join(avisos + [texto])
    md = texto.encode("utf-8")
    leer = {"SKILL.md": (len(md), lambda: md, lambda: hashlib.sha256(md).hexdigest()), **apoyo}
    try:
        if ruta == ".":
            total = sum(t for t, *_ in leer.values())
            if len(leer) > SKILL_FICHEROS_MAX or total > SKILL_BYTES_MAX:
                return (f"error skill_demasiado_grande: {len(leer)} ficheros y {total} bytes; la extensión Skills "
                        f"de MCP pone el tope en {SKILL_FICHEROS_MAX} y {SKILL_BYTES_MAX}. Pide los ficheros por ruta")
            return "\n".join([f"manifiesto: {nombre} · {len(leer)} ficheros"]
                             + [f"{r}\t{leer[r][0]}\tsha256:{leer[r][2]()}" for r in sorted(leer)])
        if ruta not in leer:
            return "error fichero_no_encontrado"
        datos = leer[ruta][1]()
    except FuenteNoDisponible:
        return "error fuente_no_disponible"
    if len(datos) > FICHERO_MAX:
        return f"error fichero_demasiado_grande: {len(datos)} bytes, hasta {FICHERO_MAX}"
    try:
        return f"fichero: {_cabecera(ruta, datos)}\ttexto\n{datos.decode('utf-8')}"
    except UnicodeDecodeError:
        return f"fichero: {_cabecera(ruta, datos)}\tbase64\n{base64.b64encode(datos).decode('ascii')}"


@mcp.tool()
@_uso("skill")
def skill_propose(nombre: str, description: str, cuerpo: str, origen: str = "claude") -> str:
    """Propone una skill nueva como candidata: abre una PR contra el catálogo, que decide quien lo mantiene. Devuelve la URL
    de la PR (o el mismo error)."""
    if not NOMBRE_SKILL.match(nombre or ""):
        return "error nombre_invalido"
    if not description or "\n" in description or len(description) > DESC_MAX:
        return f"error description_invalida: una línea, hasta {DESC_MAX} caracteres"
    if len(cuerpo.encode("utf-8")) > CUERPO_MAX:
        return "error cuerpo_demasiado_grande: hasta 64 KB"
    if origen not in ORIGENES:
        return f"error origen_invalido: {origen!r} no es {' ni '.join(ORIGENES)}"
    if SECRETO.search(description) or SECRETO.search(cuerpo):
        return "error secreto_detectado: la propuesta no lleva credenciales"
    snap = _catalogo()
    if snap is None:
        return "error catalogo_no_cargado"
    if nombre in snap.skills:
        return "error ya_existe"
    texto = _skill_md(nombre, " ".join(description.split()), origen, cuerpo)
    errores, _ = validar_texto(texto, nombre, None)
    if errores:
        return "error skill_invalida: " + "; ".join(errores)
    if not _gh.puede_escribir():
        return "error propuesta_no_disponible"
    if not _cuota_libre():
        return f"error limite_propuestas: {PROPUESTAS_HORA} por hora"
    try:
        url = _gh.proponer(nombre, texto)
    except EscrituraNoDisponible:
        return "error propuesta_no_disponible"
    except httpx.HTTPError as e:
        return f"error propuesta_fallida: {e}"
    _recientes.append(time.monotonic())
    return f"propuesta: {url}"


def _candidata_externa(snap, gh, repo, ruta, rama):
    """((nombre, origen_url, texto), None) de un SKILL.md externo listo para registrar, o
    (None, motivo). El frontmatter lo arma el catálogo (`origen: externa` + `origen_url`, como el
    importador); el cuerpo es el de la fuente. Nada con pinta de secreto ni nada que no valide el
    validador sale de aquí."""
    try:
        crudo = gh.fichero(repo, ruta, rama)
    except FuenteNoDisponible:
        return None, "no legible en origen"
    fm, cuerpo = partir(crudo.decode("utf-8", "replace"))
    if fm is None or not fm.get("description") or not cuerpo.strip():
        return None, "sin frontmatter con description o sin cuerpo"
    nombre = str(fm.get("name") or "")
    if not NOMBRE_SKILL.match(nombre):
        nombre = os.path.basename(os.path.dirname(ruta))  # como el importador: gana el nombre del directorio
    if not NOMBRE_SKILL.match(nombre):
        return None, "nombre fuera de la regla del catálogo"
    if nombre in snap.skills:
        return None, "ya está en el catálogo"
    desc, cuerpo = una_linea(fm["description"])[:DESC_MAX], cuerpo.strip() + "\n"
    if len(cuerpo.encode("utf-8")) > CUERPO_MAX:
        return None, "cuerpo demasiado grande"
    if SECRETO.search(desc) or SECRETO.search(cuerpo):
        return None, "con pinta de secreto: no se registra"
    origen_url = f"https://github.com/{repo}/blob/{rama or 'HEAD'}/{ruta}"
    texto = _skill_md(nombre, desc, "externa", cuerpo, origen_url)
    errores, _ = validar_texto(texto, nombre, None)
    if errores:
        return None, "descartada: " + "; ".join(errores)
    return (nombre, origen_url, texto), None


@mcp.tool()
@_uso("query")
def skill_buscar(tema: str, limite: int = 3) -> str:
    """Busca skills externas sobre un tema que el catálogo no cubre (API pública de GitHub: primero
    los repos de skills reconocidos, luego la búsqueda general) y las registra como candidatas con
    `origen: externa` y `origen_url`, cada una en su PR de borrador. No instala ni ejecuta nada de lo
    encontrado: cada PR se decide como las de skill_propose. limite: 1 a 5 candidatas."""
    tema = " ".join((tema or "").split())
    if not tema or len(tema) > TEMA_MAX:
        return f"error tema_invalido: texto libre, hasta {TEMA_MAX} caracteres"
    limite = min(max(limite, 1), CANDIDATAS_MAX)
    snap = _catalogo()
    if snap is None:
        return "error catalogo_no_cargado"
    try:
        hits = _gh.buscar_skills(tema, limite, RECONOCIDOS)
    except BusquedaNoDisponible:
        return "error busqueda_no_disponible"
    salidas, candidatas, nombres = [], [], set()
    for repo, ruta, rama in hits:
        cand, motivo = _candidata_externa(snap, _gh, repo, ruta, rama)
        if cand is None:
            salidas.append(f"- {os.path.basename(os.path.dirname(ruta)) or ruta} — {motivo}")
            continue
        if cand[0] in nombres:  # dos hits con el mismo nombre irían a la misma rama de propuesta
            salidas.append(f"- {cand[0]} — repetido en esta búsqueda")
            continue
        nombres.add(cand[0])
        candidatas.append(cand)
    if not candidatas:
        return "\n".join(salidas + ["sin resultados"]) if salidas else "sin resultados"
    salida = ["busqueda:github"] + salidas
    if not _gh.puede_escribir():
        for nombre, origen_url, _ in candidatas:
            salida.append(f"- {nombre} · candidata · {origen_url}")
        salida.append("aviso: sin_credencial_de_escritura: candidatas no registradas")
        return "\n".join(salida)
    for nombre, origen_url, texto in candidatas:
        if not _cuota_libre():
            salida.append(f"aviso: limite_propuestas: {PROPUESTAS_HORA} por hora; el resto sin registrar")
            break
        try:
            url = _gh.proponer(nombre, texto)
        except EscrituraNoDisponible:
            return "error propuesta_no_disponible"
        except httpx.HTTPError as e:
            salida.append(f"- {nombre} — propuesta fallida: {e}")
            continue
        _recientes.append(time.monotonic())
        salida.append(f"- {nombre} · candidata · {origen_url} — propuesta: {url}")
    return "\n".join(salida)


def _montar():
    gh = github.desde_entorno()
    raiz = os.environ.get("CATALOGO_DIR")
    if not raiz and not gh.repo:
        raise SystemExit("skills: falta CATALOGO_DIR (catálogo en disco, rutas separadas por `:`) o CATALOGO_REPO (owner/repo)")
    cargar = catalogo.desde_dir(raiz) if raiz else catalogo.desde_tarball(gh)
    url, clave = os.environ.get("LITELLM_URL"), os.environ.get("LITELLM_KEY")
    emb = indice.Embebedor(url, clave) if url and clave else None
    configurar(gh, catalogo.Catalogo(cargar), indice.Indice(emb))


def main():
    # httpx registra cada URL en INFO, y la redirección del tarball a codeload lleva un ?token= de corta vida
    logging.getLogger("httpx").setLevel(logging.WARNING)
    _montar()
    mcp.run()


if __name__ == "__main__":
    main()
