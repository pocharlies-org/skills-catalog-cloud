"""Reglas del formato de una skill del catálogo (SC-6781): nombre, frontmatter, ficha y pinta de secreto.

Viven en el paquete del MCP para que el servidor no dependa de `tools/`; el validador, el importador y el resto de
`tools/` las importan de aquí. Una sola verdad para la CI, el importador y `skill_propose`.
"""
import re

import yaml

# Misma regla de nombre que libexec/skills-terceros.py (NOMBRE_SKILL).
NOMBRE_SKILL = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
# Bloque de extracción como ci/test_design_skills.py, pero luego se parsea (ajuste 2).
FRONTMATTER = re.compile(r"^---\n(.*?)\n---[ \t]*(?:\n|$)", re.S)
URL = re.compile(r"^(https?://|git@)")
KEBAB = re.compile(r"^[a-z0-9][a-z0-9-]*$")
ESTADOS = ("candidata", "verificada", "retirada")
ORIGENES = ("claude", "hermes", "externa")
POR_DEFECTO = ("claude",)
SHA256 = re.compile(r"^[0-9a-f]{64}$")
# Pinta de secreto: claves de API conocidas, bloques PEM y asignaciones literales de credenciales.
SECRETO = re.compile(
    r"(sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{30,}|xox[abp]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----|(?i:(?:password|passwd|api[_-]?key|secret|token)\s*[:=]\s*['\"][^'\"\s$<{]{12,}['\"]))")
DEL_CATALOGO = ("evaluaciones", "evals")  # veredictos y casos de evaluación: no son ficheros de la skill


def parsear_frontmatter(txt, con_cuerpo=False):
    """(dict_frontmatter, errores): parseo YAML obligatorio, no regex. Con `con_cuerpo`, el
    dict lleva además el texto tras el frontmatter en la clave interna `__cuerpo__`."""
    m = FRONTMATTER.match(txt)
    if not m:
        return None, ["sin frontmatter YAML (`---` al inicio)"]
    try:
        fm = yaml.safe_load(m.group(1))
    except yaml.YAMLError as e:
        return None, [f"frontmatter no parsea como YAML (el loader lo descartaría): {e}"]
    if not isinstance(fm, dict):
        return None, ["frontmatter no es un mapa"]
    if con_cuerpo:
        fm["__cuerpo__"] = txt[m.end():]
    return fm, []


def errores_fuente(fuente, fuentes):
    if not isinstance(fuente, dict):
        return ["fuente: debe ser un mapa repo/ruta/sha256"]
    errores = []
    repo, ruta, sha = fuente.get("repo"), fuente.get("ruta"), fuente.get("sha256")
    if not isinstance(sha, str) or not SHA256.match(sha):
        errores.append(f"fuente.sha256: {sha!r} no son 64 hex")
    if not isinstance(ruta, str) or not ruta or ruta.startswith("/") or ".." in ruta.split("/"):
        errores.append(f"fuente.ruta: {ruta!r} debe ser relativa y sin `..`")
        return errores
    casa = [(p, t) for r, p, t in fuentes if r == repo]
    if not casa:
        errores.append(f"fuente.repo: {repo!r} no está en skills/_fuentes.yaml")
    elif not any((ruta == p if t == "values" else ruta.startswith(p)) for p, t in casa):
        errores.append(f"fuente.ruta: {ruta!r} fuera de los prefijos de {repo} en _fuentes.yaml")
    elif any(t == "values" for p, t in casa if ruta == p) and not isinstance(fuente.get("clave"), str):
        errores.append("fuente.clave: obligatoria para una fuente de tipo values")
    excluir = fuente.get("excluir")  # SC-5062: globs relativos al directorio del SKILL.md que no se reparten
    if excluir is not None and not (isinstance(excluir, list) and excluir and all(isinstance(g, str) and g for g in excluir)):
        errores.append(f"fuente.excluir: {excluir!r} debe ser una lista de globs")
    return errores


def validar_texto(txt, nombre_dir, roles_validos, fuentes=(), vocab_temas=None):
    """Errores de una skill dada como texto (lo que usa `skills_mcp/` para validar una propuesta)."""
    fm, errores = parsear_frontmatter(txt, con_cuerpo=True)
    if fm is None:
        return errores, None
    cuerpo = fm.pop("__cuerpo__")
    fuente = fm.get("fuente")
    if fuente is not None:
        errores.extend(errores_fuente(fuente, fuentes))
        if cuerpo.strip():
            errores.append("ficha con `fuente`: el cuerpo debe ir vacío (lo sirve la fuente)")
        if fm.get("origen_url") is not None:
            errores.append("fuente y origen_url a la vez: sobra una")
    elif not cuerpo.strip():
        errores.append("cuerpo vacío sin `fuente`")
    nombre = fm.get("name")
    if not isinstance(nombre, str) or not NOMBRE_SKILL.match(nombre or ""):
        errores.append(f"name: {nombre!r} no cumple ^[a-z0-9][a-z0-9._-]{{0,63}}$")
    elif nombre != nombre_dir:
        errores.append(f"name {nombre!r} != nombre del directorio {nombre_dir!r}")
    desc = fm.get("description")
    if not isinstance(desc, str) or not desc.strip():
        errores.append("description: falta o vacía")
    elif "\n" in desc:
        errores.append("description: debe ser de una línea")
    if fm.get("estado") not in ESTADOS:
        errores.append(f"estado: {fm.get('estado')!r} fuera de {'|'.join(ESTADOS)}")
    origen = fm.get("origen")
    if origen not in ORIGENES:
        errores.append(f"origen: {origen!r} fuera de {'|'.join(ORIGENES)}")
    version = fm.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        errores.append(f"version: {version!r} no es entero >= 1")
    for campo in ("temas", "roles", "busqueda"):
        if campo in fm:
            v = fm[campo]
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                errores.append(f"{campo}: debe ser lista de cadenas")
            elif campo == "temas" and not all(KEBAB.match(x) for x in v):
                errores.append("temas: ítems fuera de kebab-case")
            elif campo == "temas" and vocab_temas is not None:
                fuera = sorted({x for x in v if x not in vocab_temas})
                if fuera:
                    errores.append(f"temas: fuera del vocabulario de _temas.yaml {fuera}")
            elif campo == "roles" and roles_validos is not None:
                malos = [x for x in v if x not in roles_validos]
                if malos:
                    errores.append(f"roles: fuera de roles.json {malos}")
    url = fm.get("origen_url")
    if url is not None and (not isinstance(url, str) or not URL.match(url)):
        errores.append(f"origen_url: {url!r} no es https?://… ni git@…")
    if origen == "externa" and url is None and fuente is None:
        # una ficha externa no lleva origen_url: su `fuente` ya dice el repo de donde viene (SC-3601)
        errores.append("origen_url: obligatoria con origen: externa (salvo ficha con fuente)")
    if "por_defecto" in fm and fm["por_defecto"] not in POR_DEFECTO:
        errores.append(f"por_defecto: {fm['por_defecto']!r} fuera de {'|'.join(POR_DEFECTO)}")
    perfil = fm.get("perfil")
    if perfil is not None and origen != "hermes":
        errores.append("perfil: solo válido con origen: hermes")
    elif perfil is not None and not (isinstance(perfil, str) and perfil or (
            isinstance(perfil, list) and perfil and all(isinstance(x, str) and x for x in perfil))):
        errores.append("perfil: debe ser un nombre de perfil o una lista de ellos")
    if origen == "hermes" and perfil is None and fuente is None:
        errores.append("perfil: obligatorio con origen: hermes (salvo ficha con fuente)")
    return errores, fm


def partir(txt):
    """(frontmatter dict, cuerpo) o (None, motivo)."""
    m = FRONTMATTER.match(txt)
    if not m:
        return None, "sin frontmatter"
    try:
        fm = yaml.safe_load(m.group(1))
    except yaml.YAMLError:
        return None, "frontmatter no parsea como YAML (el loader ya la descarta)"
    if not isinstance(fm, dict):
        return None, "frontmatter no es un mapa"
    return fm, txt[m.end():]


def cuerpo_de_ficha(crudo, fuente):
    """Texto que sirve `skill_load` de una ficha: el fichero de la fuente tal cual (su sha256 es
    `fuente.sha256`). Lo usan el importador y el MCP; ValueError si no tiene frontmatter ni cuerpo."""
    txt = crudo.decode("utf-8", "replace")
    m = FRONTMATTER.match(txt)
    if not m or not txt[m.end():].strip():
        raise ValueError(f"{fuente['repo']}:{fuente['ruta']} sin frontmatter o sin cuerpo")
    return txt


def una_linea(s):
    return " ".join(str(s or "").split())
