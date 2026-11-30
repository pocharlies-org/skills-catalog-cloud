"""Catálogo en memoria del MCP `skills` (SC-1821): las skills de `skills/`, sus ficheros de apoyo y el
texto de las fichas.

Dos fuentes de la misma forma: el tarball de la rama principal del repo (en producción, cada 300 s)
o directorios locales (`CATALOGO_DIR`: desarrollo, tests y el plugin público). Lo que no valida
`formato.validar_texto` (el mismo que la CI) no entra: la CI ya lo habría parado.

Ficheros de apoyo (SC-4695): lo que hay junto al SKILL.md (references/, scripts/, assets/…), como en la
especificación de agentskills.io. De una copia, del propio repo; de una ficha `arbol`, del directorio de
su SKILL.md en el repo de origen. Los veredictos y casos de evaluación son del catálogo, no de la skill.
"""
import fnmatch
import hashlib
import io
import os
import sys
import tarfile
import time
import posixpath
from dataclasses import dataclass, field

import yaml

from .formato import DEL_CATALOGO, cuerpo_de_ficha, parsear_frontmatter, validar_texto

TTL = 300


def es_apoyo(rel):
    """¿`rel` (ruta relativa al directorio de la skill) es un fichero de apoyo que se sirve?"""
    partes = rel.split("/")
    return rel != "SKILL.md" and partes[0] not in DEL_CATALOGO and not any(p.startswith(".") for p in partes)


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    estado: str
    temas: tuple
    fuente: dict | None  # ficha: {repo, ruta, clave?, sha256, excluir?}; None = copia viva en el repo
    texto: str  # SKILL.md entero de una copia; vacío en una ficha (lo sirve la fuente)
    ficheros: dict = field(default_factory=dict)  # copia: ruta relativa → bytes de cada fichero de apoyo
    busqueda: tuple = ()  # SC-6712: frases del catálogo (en español) que entran en el índice; el importador las conserva


@dataclass(frozen=True)
class Instantanea:
    skills: dict  # nombre -> Skill
    ramas: dict  # repo -> rama de skills/_fuentes.yaml

    def cuerpo(self, skill, gh):
        """(texto, ficha_desactualizada): el SKILL.md de la fuente, o el de la copia."""
        if skill.fuente is None:
            return skill.texto, False
        f = skill.fuente
        crudo = gh.fichero(f["repo"], f["ruta"], self.ramas[f["repo"]])
        if "clave" in f:  # fuente values: `skills.<nombre>` es una ruta dentro del YAML
            valor = yaml.safe_load(crudo)
            for k in f["clave"].split("."):
                valor = valor[k]
            crudo = valor.encode("utf-8")
        texto = cuerpo_de_ficha(crudo, f)
        return texto, hashlib.sha256(crudo).hexdigest() != f["sha256"]

    def apoyo(self, skill, gh):
        """{ruta relativa: (bytes, lector() → contenido, digest() → sha256 hex)} de los ficheros de apoyo. Ficha
        `arbol`: los del directorio de su SKILL.md en el repo de origen (tamaño del árbol, con TTL; contenido por blob y
        sha256 memorizado por blob, así el manifiesto no baja nada ya visto), menos lo que case con sus globs
        `fuente.excluir` (SC-5062: las demos pesadas del origen que el SKILL.md no usa); ficha `values`: ninguno."""
        if skill.fuente is None:
            return {r: (len(b), lambda b=b: b, lambda b=b: hashlib.sha256(b).hexdigest())
                    for r, b in skill.ficheros.items()}
        f = skill.fuente
        if "clave" in f:
            return {}
        repo, base = f["repo"], posixpath.dirname(f["ruta"])
        pref, excluir = (f"{base}/" if base else ""), f.get("excluir", ())
        return {rel: (tam, lambda sha=sha: gh.blob(repo, sha), lambda sha=sha: gh.sha256(repo, sha))
                for ruta, (sha, tam) in gh.arbol(repo, self.ramas[repo]).items()
                if ruta.startswith(pref) and ruta != f["ruta"] and es_apoyo(rel := ruta[len(pref):])
                and not any(fnmatch.fnmatchcase(rel, g) for g in excluir)}


def construir(textos, fuentes_txt, ficheros=None):
    """Instantánea desde {nombre_dir: SKILL.md}, el texto de `_fuentes.yaml` y {nombre_dir: {ruta: bytes}} de los
    ficheros de apoyo de las copias. Salta lo inválido."""
    fuentes = yaml.safe_load(fuentes_txt).get("fuentes") or []
    triples = [(f["repo"], f.get("prefijo") or "", f["tipo"]) for f in fuentes]  # prefijo vacío = raíz del repo
    skills = {}
    for nombre_dir, txt in textos.items():
        if validar_texto(txt, nombre_dir, None, triples)[0]:
            continue
        fm, _ = parsear_frontmatter(txt)
        skills[fm["name"]] = Skill(
            name=fm["name"], description=" ".join(fm["description"].split()), estado=fm["estado"],
            temas=tuple(fm.get("temas") or ()), busqueda=tuple(fm.get("busqueda") or ()),
            fuente=fm.get("fuente"), texto="" if fm.get("fuente") else txt,
            ficheros={} if fm.get("fuente") else (ficheros or {}).get(nombre_dir, {}),
        )
    return Instantanea(skills=skills, ramas={f["repo"]: f["rama"] for f in fuentes})


def _leer_dir(raiz):
    """(textos, ficheros, fuentes) de un checkout: `raiz` es la carpeta que contiene `skills/` o la propia `skills/`.
    Sin `_fuentes.yaml` no hay fichas (un catálogo solo de copias, como el de otra instalación)."""
    base = raiz if os.path.isdir(os.path.join(raiz, "skills")) else os.path.dirname(raiz.rstrip("/"))
    d_skills = os.path.join(base, "skills")
    textos, ficheros = {}, {}
    for n in sorted(os.listdir(d_skills)):
        d = os.path.join(d_skills, n)
        ruta = os.path.join(d, "SKILL.md")
        if n.startswith((".", "_")) or not os.path.isfile(ruta):
            continue
        with open(ruta, encoding="utf-8") as f:
            textos[n] = f.read()
        for r, _, fs in os.walk(d):
            for nombre in fs:
                p = os.path.join(r, nombre)
                rel = os.path.relpath(p, d).replace(os.sep, "/")
                if es_apoyo(rel) and os.path.isfile(p) and not os.path.islink(p):
                    with open(p, "rb") as f:
                        ficheros.setdefault(n, {})[rel] = f.read()
    try:
        with open(os.path.join(d_skills, "_fuentes.yaml"), encoding="utf-8") as f:
            fuentes = yaml.safe_load(f).get("fuentes") or []
    except FileNotFoundError:
        fuentes = []
    return textos, ficheros, fuentes


def desde_dir(raices):
    """Cargador sobre uno o varios checkouts locales (CATALOGO_DIR, rutas separadas por `:`). SC-6781: otra
    instalación suma su catálogo al público sin copiarlo; con dos skills del mismo nombre gana la de la ruta posterior."""
    def cargar():
        textos, ficheros, fuentes = {}, {}, {}
        for raiz in (r for r in raices.split(":") if r):
            t, f, fu = _leer_dir(raiz)
            for n in t:
                ficheros.pop(n, None)
            textos.update(t)
            ficheros.update(f)
            fuentes.update({x["repo"]: x for x in fu})
        return construir(textos, yaml.safe_dump({"fuentes": list(fuentes.values())}), ficheros)
    return cargar


def leer_tarball(datos):
    """(textos, texto de _fuentes.yaml, ficheros) del tarball de una rama; también lo lee el panel privado (SC-6842)."""
    textos, fuentes, ficheros = {}, None, {}
    with tarfile.open(fileobj=io.BytesIO(datos), mode="r:gz") as t:
        for m in t.getmembers():
            partes = m.name.split("/")  # <raiz>/skills/<nombre>/SKILL.md y <raiz>/skills/<nombre>/<ruta>
            if not m.isfile() or len(partes) < 3 or partes[1] != "skills":
                continue
            if len(partes) == 3 and partes[2] == "_fuentes.yaml":
                fuentes = t.extractfile(m).read().decode("utf-8")
            elif len(partes) >= 4 and not partes[2].startswith((".", "_")):
                rel = "/".join(partes[3:])
                if rel == "SKILL.md":
                    textos[partes[2]] = t.extractfile(m).read().decode("utf-8")
                elif es_apoyo(rel):
                    ficheros.setdefault(partes[2], {})[rel] = t.extractfile(m).read()
    return textos, fuentes, ficheros


def desde_tarball(gh, rama="main"):
    """Cargador sobre el tarball de la rama principal del catálogo (GitHub, en memoria)."""
    return lambda: construir(*leer_tarball(gh.tarball(rama)))


class Catalogo:
    """Última instantánea buena, recargada cada TTL. Si la recarga falla, sigue la anterior."""

    def __init__(self, cargar, reloj=time.monotonic):
        self._cargar, self._reloj = cargar, reloj
        self._snap, self._cuando, self._sha = None, None, None

    def actual(self, sha=None):
        """`sha`: el commit de main que el llamador ya ve (SC-6616, el regenerador de plugins tras su fetch). Uno que
        no se había anunciado recarga ya, una vez, sin esperar al TTL: main solo avanza, la recarga lo incluye.
        shortcut: no se comprueba que el sha sea de main; un llamador que invente shas fuerza recargas (acotar si pasa)."""
        if sha and sha != self._sha:
            self._sha, self._cuando = sha, None
        if self._cuando is None or self._reloj() - self._cuando >= TTL:
            self._cuando = self._reloj()
            try:
                self._snap = self._cargar()
            except Exception as e:  # GitHub caído o tarball roto: se sirve lo último bueno
                # solo el tipo: el texto de un error HTTP lleva la URL de codeload con su ?token=
                print(f"catalogo: recarga fallida ({type(e).__name__}), sigue la última buena", file=sys.stderr)
        return self._snap
