"""GitHub para el MCP `skills` (SC-1821): tarball del catálogo, cuerpos de fichas y sus ficheros de apoyo
(SC-4695), búsqueda de skills externas (SC-4383) y, si hay credencial de escritura, la propuesta como PR de
borrador. Host fijo; cada segmento de ruta va por quote().

Lecturas: ETag + TTL de 300 s, caché acotada a 300 entradas. Con GitHub caído se sirve lo cacheado
(aunque haya caducado); sin nada cacheado, FuenteNoDisponible. Los blobs son inmutables (su sha es su
contenido): caché sin TTL, acotada en bytes.
"""
import base64
import hashlib
import os
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from urllib.parse import quote

import httpx

API = "https://api.github.com"
TTL = 300
MAX_CACHE = 300
MAX_BLOBS = 32 * 1024 * 1024  # bytes de blobs en memoria por proceso (el puente lanza varios)
# sha256 por blob de git, en disco: el puente lanza un proceso por sesión y sin esto cada manifiesto de una ficha
# volvía a bajar todos sus blobs (brag, 289 ficheros: >60 s por sesión, SC-4697).
MEMO_SHA256 = os.environ.get("SKILLS_SHA256_MEMO", "/tmp/skills-sha256")
_SHA_GIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
CABECERAS = {"X-GitHub-Api-Version": "2022-11-28"}
# El tema no es sintaxis de búsqueda: se quedan solo palabras (letras, dígitos, espacios).
_PALABRAS = re.compile(r"[^\w\s]+", re.UNICODE)


class FuenteNoDisponible(Exception):
    pass


class EscrituraNoDisponible(Exception):
    pass


class BusquedaNoDisponible(Exception):
    pass


@dataclass
class _Entrada:
    cuando: float
    etag: str | None
    cuerpo: bytes


def _de_fichero(ruta):
    """Lee el token en cada uso: el de instalación que genera ESO caduca a la hora y se rota cada 30 min."""
    def leer():
        try:
            with open(ruta, encoding="utf-8") as f:
                return f.read().strip() or None
        except OSError:
            return None
    return leer


class GitHub:
    def __init__(self, repo, token=None, write_token=None, http=None, reloj=time.monotonic):
        # token y write_token: cadena fija (tests) o función sin argumentos que lo lee al vuelo
        self.repo = repo
        self._token = token if callable(token) else (lambda: token)
        self._write = write_token if callable(write_token) else (lambda: write_token)
        self.http = http or httpx.Client(base_url=API, timeout=20, follow_redirects=True)
        self._reloj = reloj
        self._cache = OrderedDict()
        self._arboles = {}  # (repo, rama) → (cuando, {ruta: (sha del blob, bytes)})
        self._blobs, self._bytes_blobs = OrderedDict(), 0

    def _h(self, token, accept="application/vnd.github+json"):
        h = {**CABECERAS, "Accept": accept}
        if token:
            h["Authorization"] = f"Bearer {token}"
        return h

    def _ruta(self, *segmentos):
        return "/" + "/".join(quote(p, safe="") for s in segmentos for p in s.split("/"))

    def tarball(self, rama):
        """Bytes del tarball de `rama`, pedido por sha de commit (SC-4775): codeload cachea el artefacto
        por la ruta con la que se pide — por nombre de rama puede servir el árbol previo al merge justo
        tras fusionar; el sha es inmutable, así la frescura la marcan el TTL del `Catalogo` y el `sha` de `skill_load`."""
        punta = self.http.get(self._ruta("repos", self.repo, "commits", rama), headers=self._h(self._token()))
        punta.raise_for_status()
        r = self.http.get(self._ruta("repos", self.repo, "tarball", punta.json()["sha"]),
                          headers=self._h(self._token()))
        r.raise_for_status()
        return r.content

    def fichero(self, repo, ruta, rama):
        """Bytes de `ruta` en `rama` del repo `repo` (contents raw, ETag y TTL). Con `rama` None
        GitHub sirve la punta por defecto (los hits de búsqueda no siempre traen `default_branch`)."""
        clave = (repo, ruta, rama)
        ent = self._cache.get(clave)
        if ent and self._reloj() - ent.cuando < TTL:
            return ent.cuerpo
        cab = self._h(self._token(), "application/vnd.github.raw")
        if ent and ent.etag:
            cab["If-None-Match"] = ent.etag
        try:
            r = self.http.get(self._ruta("repos", repo, "contents", ruta),
                              params={"ref": rama} if rama else None, headers=cab)
        except httpx.HTTPError:
            r = None
        if r is not None and r.status_code == 304 and ent:
            ent.cuando = self._reloj()
            return ent.cuerpo
        if r is None or r.status_code != 200:
            if ent:
                return ent.cuerpo
            raise FuenteNoDisponible(f"{repo}:{ruta}@{rama} no legible ({'transporte' if r is None else r.status_code})")
        self._cache[clave] = _Entrada(self._reloj(), r.headers.get("etag"), r.content)
        self._cache.move_to_end(clave)
        while len(self._cache) > MAX_CACHE:
            self._cache.popitem(last=False)
        return r.content

    def arbol(self, repo, rama):
        """{ruta: (sha del blob, bytes)} de los ficheros de `rama` (git trees recursivo, TTL; caído, el último)."""
        ent = self._arboles.get((repo, rama))
        if ent and self._reloj() - ent[0] < TTL:
            return ent[1]
        try:
            r = self.http.get(self._ruta("repos", repo, "git", "trees", rama),
                              params={"recursive": "1"}, headers=self._h(self._token()))
        except httpx.HTTPError:
            r = None
        if r is None or r.status_code != 200:
            if ent:
                return ent[1]
            raise FuenteNoDisponible(f"{repo}@{rama}: árbol no legible ({'transporte' if r is None else r.status_code})")
        rutas = {e["path"]: (e["sha"], e.get("size") or 0)
                 for e in (r.json() or {}).get("tree") or [] if e.get("type") == "blob"}
        self._arboles[(repo, rama)] = (self._reloj(), rutas)
        return rutas

    def blob(self, repo, sha):
        """Bytes del blob `sha` de `repo`."""
        if sha in self._blobs:
            self._blobs.move_to_end(sha)
            return self._blobs[sha]
        try:
            r = self.http.get(self._ruta("repos", repo, "git", "blobs", sha),
                              headers=self._h(self._token(), "application/vnd.github.raw"))
        except httpx.HTTPError:
            r = None
        if r is None or r.status_code != 200:
            raise FuenteNoDisponible(f"{repo}: blob {sha} no legible ({'transporte' if r is None else r.status_code})")
        self._blobs[sha], self._bytes_blobs = r.content, self._bytes_blobs + len(r.content)
        while self._bytes_blobs > MAX_BLOBS and len(self._blobs) > 1:
            self._bytes_blobs -= len(self._blobs.popitem(last=False)[1])
        return r.content

    def sha256(self, repo, sha):
        """sha256 del blob `sha`. El blob es inmutable: el resultado se guarda en disco y lo reusa cualquier proceso."""
        memo = os.path.join(MEMO_SHA256, sha) if _SHA_GIT.fullmatch(sha) else None
        if memo:
            try:
                with open(memo) as f:
                    guardado = f.read()
                if re.fullmatch(r"[0-9a-f]{64}", guardado):
                    return guardado
            except OSError:
                pass
        digest = hashlib.sha256(self.blob(repo, sha)).hexdigest()
        if memo:
            try:
                os.makedirs(MEMO_SHA256, exist_ok=True)
                with open(f"{memo}.{os.getpid()}", "w") as f:
                    f.write(digest)
                os.replace(f"{memo}.{os.getpid()}", memo)
            except OSError:
                pass  # sin disco se recalcula la próxima vez
        return digest

    def buscar_skills(self, tema, limite, reconocidos=()):
        """(repo, ruta, rama) de SKILL.md que casan con `tema` (SC-4383): primero los repos
        reconocidos (calificador `repo:`) y después GitHub entero, deduplicados y en ese orden.
        Solo la API pública de búsqueda; el tema entra como palabras, nunca como sintaxis de
        consulta. BusquedaNoDisponible si fallan todas las consultas."""
        palabras = " ".join(_PALABRAS.sub(" ", tema or "").split())[:100]
        if not palabras:
            return []
        consultas = [f"{' '.join(f'repo:{r}' for r in reconocidos)} filename:SKILL.md {palabras}".strip()]
        consultas.append(f"filename:SKILL.md {palabras}")
        vistos, out, fallos = set(), [], 0
        for q in consultas:
            r = self.http.get("/search/code", headers=self._h(self._token()),
                              params={"q": q, "per_page": limite})
            if r.status_code != 200:
                fallos += 1
                continue
            for it in (r.json() or {}).get("items") or []:
                repo = (it.get("repository") or {}).get("full_name")
                # la respuesta de búsqueda no siempre trae `default_branch`: None = la punta por defecto
                ruta, rama = it.get("path"), (it.get("repository") or {}).get("default_branch")
                if not repo or not isinstance(ruta, str):
                    continue
                if ruta != "SKILL.md" and not ruta.endswith("/SKILL.md"):
                    continue
                if (repo, ruta) not in vistos:
                    vistos.add((repo, ruta))
                    out.append((repo, ruta, rama))
        if fallos == len(consultas):
            raise BusquedaNoDisponible(f"las {len(consultas)} consultas de búsqueda fallaron")
        return out[:limite]

    def puede_escribir(self):
        return bool(self.repo and self._write())

    def proponer(self, nombre, contenido):
        """Rama `propuesta/<nombre>` con el SKILL.md y PR de borrador; devuelve la URL de la PR.
        Idempotente: una rama o una PR que ya existen se reutilizan."""
        token = self._write()
        if not token:
            raise EscrituraNoDisponible("falta la credencial de escritura (SC-3510)")
        h = self._h(token)
        rama, ruta = f"propuesta/{nombre}", f"skills/{nombre}/SKILL.md"
        base = self.http.get(self._ruta("repos", self.repo, "git", "ref", "heads", "main"), headers=h)
        base.raise_for_status()
        alta = self.http.post(self._ruta("repos", self.repo, "git", "refs"), headers=h,
                              json={"ref": f"refs/heads/{rama}", "sha": base.json()["object"]["sha"]})
        if alta.status_code not in (201, 422):  # 422: la rama ya existe; se reutiliza
            alta.raise_for_status()
        actual = self.http.get(self._ruta("repos", self.repo, "contents", ruta),
                               params={"ref": rama}, headers=h)
        if actual.status_code == 200:
            if base64.b64decode(actual.json()["content"]) != contenido.encode("utf-8"):
                self._escribir(h, ruta, rama, contenido, actual.json()["sha"])
        elif actual.status_code == 404:
            self._escribir(h, ruta, rama, contenido, None)
        else:
            actual.raise_for_status()
        dueno = self.repo.split("/")[0]
        abiertas = self.http.get(self._ruta("repos", self.repo, "pulls"), headers=h,
                                 params={"head": f"{dueno}:{rama}", "state": "open"})
        abiertas.raise_for_status()
        if abiertas.json():
            return abiertas.json()[0]["html_url"]
        pr = self.http.post(self._ruta("repos", self.repo, "pulls"), headers=h, json={
            "title": f"skill candidata: {nombre}", "head": rama, "base": "main", "draft": True,
            "body": "Propuesta de `skill_propose` (SC-1821). Candidata: al pasar la CI, el LLM local (`tooling`) "
                    "la fusiona salvo que rompa algo y deja su veredicto en un comentario (SC-6576). No se verifica sola.",
        })
        pr.raise_for_status()
        return pr.json()["html_url"]

    # Fusión de candidatas (SC-6576, `tools/fusionar_candidata.py`): con la misma credencial de escritura que abre
    # la PR. Solo lee, comenta, la pasa a ready y la fusiona: nunca hace push a la rama (eso volvería a disparar CI).
    def _api(self, metodo, *segmentos, accept="application/vnd.github+json", **kw):
        token = self._write()
        if not token:
            raise EscrituraNoDisponible("falta la credencial de escritura (SC-3510)")
        return self.http.request(metodo, self._ruta("repos", self.repo, *segmentos), headers=self._h(token, accept), **kw)

    def leer(self, *segmentos, **params):
        r = self._api("GET", *segmentos, params=params)
        r.raise_for_status()
        return r.json()

    def crudo(self, ruta, ref):
        """Texto de `ruta` en `ref`, o None si no existe."""
        r = self._api("GET", "contents", ruta, accept="application/vnd.github.raw", params={"ref": ref})
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.content.decode("utf-8", "replace")

    def comentar(self, n, cuerpo):
        self._api("POST", "issues", str(n), "comments", json={"body": cuerpo}).raise_for_status()

    def fusionar(self, pr):
        """Borrador → ready y squash del head que se revisó (si el head cambió, GitHub lo rechaza)."""
        h = self._h(self._write())
        if pr["draft"]:
            r = self.http.post("/graphql", headers=h, json={
                "query": "mutation($id:ID!){markPullRequestReadyForReview(input:{pullRequestId:$id}){clientMutationId}}",
                "variables": {"id": pr["node_id"]}})
            r.raise_for_status()
            if r.json().get("errors"):
                raise httpx.HTTPError(f"ready: {r.json()['errors']}")
        for intento in range(3):  # 405 = no fusionable *ahora*: otra fusión acaba de mover main, o el ready aún no cuajó
            r = self._api("PUT", "pulls", str(pr["number"]), "merge",
                          json={"merge_method": "squash", "sha": pr["head"]["sha"]})
            if r.status_code != 405 or intento == 2:
                break
            time.sleep(2)
        if r.status_code in (405, 409) and self.leer("pulls", str(pr["number"]))["merged"]:
            return  # otro Job del mismo head ya la fusionó
        if r.is_error:
            raise httpx.HTTPStatusError(f"merge {r.status_code}: {r.text[:200]}", request=r.request, response=r)

    def _escribir(self, h, ruta, rama, contenido, sha):
        cuerpo = {"message": f"skill candidata {ruta.split('/')[1]} (SC-1821)",
                  "content": base64.b64encode(contenido.encode("utf-8")).decode("ascii"), "branch": rama}
        if sha:
            cuerpo["sha"] = sha
        self.http.put(self._ruta("repos", self.repo, "contents", ruta), headers=h, json=cuerpo).raise_for_status()


def desde_entorno():
    return GitHub(
        repo=os.environ.get("CATALOGO_REPO"),  # SC-6781: sin repo por defecto; sin él no hay tarball ni propuestas
        token=_de_fichero(os.environ.get("GITHUB_TOKEN_FILE", "/var/run/secrets/github/token")),
        write_token=_de_fichero(os.environ.get("SKILLS_WRITE_TOKEN_FILE", "/var/run/secrets/github-write/token")),
    )
