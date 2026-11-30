#!/usr/bin/env python3
"""genera_publico — el árbol del catálogo público (SC-6781), generado desde este repo. No publica nada.

    tools/genera_publico.py <destino> [--tag T] [--anterior DIR --desde TAG]

Escribe en <destino> (vacío o inexistente) un marketplace de Claude Code con un plugin, `catalogo`, que trae las skills
de `publico/skills.txt` y el servidor MCP (`skills_mcp/`) que las busca y carga; `publico/plantilla/` pone LICENSE,
README y el resto. Mismo repo → mismo árbol, byte a byte (la versión del plugin es la huella de sus ficheros).
SC-6842: también `docs/catalog.json`, los datos del explorador web (`docs/index.html`, GitHub Pages): el frontmatter de
cada skill, el tag y, con `--anterior` (el árbol publicado antes, tag `--desde`), las novedades. Nada de uso.

Aborta, sin dejar nada a medias, si una línea del árbol trae algo de esta instalación (lista `FUERA` y cualquier IP o
correo que no esté en `ADMITIDO`), si una skill de la lista no existe o no se puede redistribuir, o si el árbol no
valida. Lo que sale: SKILL.md y apoyo de cada skill (sin `evaluaciones/`), `_fuentes.yaml` con solo las fuentes que
usan sus fichas, y `skills_mcp/` sin cambios.
"""
import argparse
import glob
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile

import yaml

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RAIZ)
from skills_mcp.catalogo import es_apoyo  # noqa: E402
from skills_mcp.formato import parsear_frontmatter, validar_texto  # noqa: E402

PLUGIN = "catalogo"
REPO = "pocharlies-org/skills-catalog"
INSTALAR = [f"claude plugin marketplace add {REPO}", f"claude plugin install {PLUGIN}@skills-catalog"]
# Lo que no sale nunca. Vacía en skills-catalog-cloud: la lista de la instalación de origen no se publica, y esta
# imagen no genera ningún árbol (el panel solo importa el módulo; con CATALOGO_JSON sirve un catalog.json ya hecho).
FUERA = ()
TICKET = re.compile(r"\b(?:SC|DGX|INFRA|SKIRM|OWU|ACC|MOLT)-\d+\b")
IP = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
CORREO = re.compile(r"\b[\w.+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}\b", re.I)
# Excepciones exactas: el nombre de la organización que publica, solo o con uno de sus repos públicos, como palabra
# entera — nunca un prefijo (SC-6781 cierra así el agujero que security señaló en un generador anterior, que quitaba
# la excepción con replace). hermes-agent: la ficha de humanizer viene de ese fork público (MIT).
ADMITIDO = re.compile(r"(?<![\w.-])pocharlies-org(?:/(?:skills-catalog|hermes-agent))?(?![\w.-]|/)", re.I)
IP_ADMITIDA = ("0.0.0.0", "127.0.0.1")
# Nombres de paquete con versión (`gsap@3.14.2`) que casan con la forma de un correo: no lo son
PAQUETE = re.compile(r"^[\w.-]+@\d")


def _palabra(t):
    """La cadena como palabra: pegada a letras o números no cuenta (`dgx2` sí, `paseos` no); a un guion o una barra, sí."""
    return re.compile(r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9])", re.I)


_FUERA = [(t, _palabra(t)) for t in FUERA]


def lista():
    with open(os.path.join(RAIZ, "publico", "skills.txt"), encoding="utf-8") as f:
        return [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]


def de_casa(texto, con_tickets=True):
    """Las líneas de `texto` que traen algo de esta instalación: [(n, motivo)]. `con_tickets=False` en el código del MCP:
    sus comentarios citan la clave del cambio (trazabilidad), que sin el Jira privado no dice nada."""
    malas = []
    for n, linea in enumerate(texto.splitlines(), 1):
        limpia = ADMITIDO.sub(lambda m: "\0" * len(m.group(0)), linea)
        motivos = [t for t, rx in _FUERA if rx.search(limpia)]
        motivos += [m.group(0) for m in TICKET.finditer(limpia)] if con_tickets else []
        motivos += [m.group(0) for m in IP.finditer(limpia) if m.group(0) not in IP_ADMITIDA]
        motivos += [m.group(0) for m in CORREO.finditer(limpia) if not PAQUETE.match(m.group(0))]
        if motivos:
            malas.append((n, ", ".join(sorted(set(motivos)))))
    return malas


def _copia_skill(nombre, destino):
    """Copia la skill (SKILL.md + apoyo, sin lo del catálogo) y devuelve su frontmatter."""
    origen = os.path.join(RAIZ, "skills", nombre)
    if not os.path.isfile(os.path.join(origen, "SKILL.md")):
        sys.exit(f"publico/skills.txt: {nombre} no existe en skills/")
    for r, dirs, fs in os.walk(origen):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for f in sorted(fs):
            rel = os.path.relpath(os.path.join(r, f), origen).replace(os.sep, "/")
            if rel != "SKILL.md" and not es_apoyo(rel) or os.path.islink(os.path.join(r, f)):
                continue
            if rel.endswith("LICENSE.txt"):
                with open(os.path.join(r, f), encoding="utf-8", errors="replace") as lic:
                    if "All rights reserved" in lic.read():
                        sys.exit(f"{nombre}/{rel}: licencia que no deja redistribuir")
            os.makedirs(os.path.dirname(os.path.join(destino, nombre, rel)), exist_ok=True)
            shutil.copyfile(os.path.join(r, f), os.path.join(destino, nombre, rel))
    with open(os.path.join(origen, "SKILL.md"), encoding="utf-8") as f:
        fm, _ = parsear_frontmatter(f.read())
    return fm


def _json(ruta, datos):
    os.makedirs(os.path.dirname(ruta), exist_ok=True)
    with open(ruta, "w", encoding="utf-8") as f:
        f.write(json.dumps(datos, ensure_ascii=False, indent=2) + "\n")


def ficha_web(fm, ramas):
    """Una skill tal como la enseña el explorador (SC-6842): solo su frontmatter. El enlace de una ficha lo compone la
    página con fuente + rama + ruta: escrito entero, `<org>/<repo>/blob/…` no pasaría `de_casa` (ADMITIDO es exacto)."""
    f = fm.get("fuente") or {}
    return {"name": fm["name"], "description": " ".join(str(fm["description"]).split()), "version": fm.get("version"),
            "temas": list(fm.get("temas") or []), "roles": list(fm.get("roles") or []), "estado": fm["estado"],
            "origen": fm["origen"], "tipo": "ficha" if f else "copia", "fuente": f.get("repo"), "rama": ramas.get(f.get("repo")),
            "ruta": f.get("ruta"), "url": fm.get("origen_url"), "por_defecto": fm.get("por_defecto")}


def catalogo_json(textos, fuentes, **cabecera):
    """Los datos del explorador de {nombre: SKILL.md}: lo comparten el árbol público y el panel privado (tools/panel.py).
    `cabecera` lleva repo/ref/base (de ahí el enlace a una copia), tag, instalar y novedades."""
    ramas = {x["repo"]: x["rama"] for x in fuentes}
    skills = [ficha_web(parsear_frontmatter(textos[n])[0], ramas) for n in sorted(textos)]
    return {**cabecera, "total": len(skills), "skills": skills}


def novedades(antes, ahora, desde):
    """Qué cambia de un tag a otro: {nombre: version} de cada lado."""
    return {"desde": desde, "nuevas": sorted(ahora.keys() - antes.keys()), "retiradas": sorted(antes.keys() - ahora.keys()),
            "actualizadas": [{"name": n, "de": antes[n], "a": ahora[n]} for n in sorted(ahora.keys() & antes.keys())
                             if antes[n] != ahora[n]]}


def _versiones(arbol):
    """{nombre: version} de las skills de un árbol público ya generado."""
    out = {}
    for p in glob.glob(os.path.join(arbol, "plugins", PLUGIN, "skills", "*", "SKILL.md")):
        with open(p, encoding="utf-8") as f:
            fm, _ = parsear_frontmatter(f.read())
        out[fm["name"]] = fm.get("version")
    return out


def generar(destino, tag=None, anterior=None, desde=None):
    nombres = lista()
    if len(set(nombres)) != len(nombres):
        sys.exit("publico/skills.txt: nombres repetidos")
    tmp = tempfile.mkdtemp(prefix="catalogo-publico-")
    try:
        shutil.copytree(os.path.join(RAIZ, "publico", "plantilla"), tmp, dirs_exist_ok=True)
        plugin = os.path.join(tmp, "plugins", PLUGIN)
        d_skills = os.path.join(plugin, "skills")
        repos = set()
        for n in nombres:
            fm = _copia_skill(n, d_skills)
            if fm.get("estado") == "retirada":
                sys.exit(f"{n}: retirada en el catálogo, no se publica")
            if fm.get("fuente"):
                repos.add(fm["fuente"]["repo"])
        with open(os.path.join(RAIZ, "skills", "_fuentes.yaml"), encoding="utf-8") as f:
            fuentes = [x for x in yaml.safe_load(f)["fuentes"] if x["repo"] in repos]
        with open(os.path.join(d_skills, "_fuentes.yaml"), "w", encoding="utf-8") as f:
            f.write("# Repos de origen de las fichas (cuerpo vacío + `fuente`): el MCP sirve el SKILL.md de su rama.\n")
            yaml.safe_dump({"fuentes": fuentes}, f, sort_keys=False, allow_unicode=True)
        shutil.copytree(os.path.join(RAIZ, "skills_mcp"), os.path.join(plugin, "skills_mcp"),
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        triples = [(x["repo"], x.get("prefijo") or "", x["tipo"]) for x in fuentes]
        errores, textos = [], {}
        for n in nombres:
            with open(os.path.join(d_skills, n, "SKILL.md"), encoding="utf-8") as f:
                textos[n] = f.read()
            errores += [f"{n}: {e}" for e in validar_texto(textos[n], n, None, triples)[0]]
        huella = hashlib.sha256("".join(
            f"{os.path.relpath(p, plugin)}\t{hashlib.sha256(open(p, 'rb').read()).hexdigest()}\n"
            for p in sorted(os.path.join(r, f) for r, _, fs in os.walk(plugin) for f in fs)).encode()).hexdigest()[:12]
        nov = novedades(_versiones(anterior), _versiones(tmp), desde) if anterior else None
        _json(os.path.join(tmp, "docs", "catalog.json"), catalogo_json(
            textos, fuentes, tag=tag, repo=REPO, ref=tag or "main", base=f"plugins/{PLUGIN}/skills/", instalar=INSTALAR,
            novedades=nov))
        with open(os.path.join(plugin, ".claude-plugin", "plugin.json"), encoding="utf-8") as f:
            manifiesto = json.load(f)
        _json(os.path.join(plugin, ".claude-plugin", "plugin.json"), {**manifiesto, "version": f"0.1.0+{huella}"})
        for r, _, fs in os.walk(tmp):
            for f in fs:
                p = os.path.join(r, f)
                rel = os.path.relpath(p, tmp).replace(os.sep, "/")
                try:
                    with open(p, encoding="utf-8") as fh:
                        texto = fh.read()
                except UnicodeDecodeError:
                    continue  # binario (fuentes tipográficas): no tiene líneas que revisar
                errores += [f"{rel}:{n}: trae {m}" for n, m in de_casa(texto, not rel.startswith(f"plugins/{PLUGIN}/skills_mcp/"))]
        if errores:
            sys.exit("el árbol público no sale:\n" + "\n".join(errores))
        if os.path.exists(destino) and os.listdir(destino):
            sys.exit(f"{destino}: no está vacío")
        shutil.copytree(tmp, destino, dirs_exist_ok=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"{destino}: {len(nombres)} skills, {len(fuentes)} fuentes, plugin {PLUGIN} 0.1.0+{huella}")


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    a.add_argument("destino")
    a.add_argument("--tag")
    a.add_argument("--anterior", help="el árbol público anterior, para las novedades")
    a.add_argument("--desde", help="el tag de --anterior")
    x = a.parse_args()
    generar(x.destino, x.tag, x.anterior, x.desde)
