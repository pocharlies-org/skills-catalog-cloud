"""Búsqueda de `skill_search` (SC-1821 §3): BM25 sobre el texto y coseno de embeddings bge-m3 por LiteLLM,
fundidos con RRF (k=60). Orden estable: (-puntuación redondeada a 6, nombre). Sin LiteLLM, solo texto.

Los embeddings se guardan en memoria por texto: un catálogo nuevo solo pide a LiteLLM los textos que
no había visto. Nada se persiste y ningún resultado lleva puntuaciones ni fechas.
"""
import math
import re
import sys
import unicodedata
from collections import Counter

import httpx

K_RRF = 60
LOTE = 64
TOKEN = re.compile(r"[a-z0-9]+")


def tokens(texto):
    sin_acentos = "".join(c for c in unicodedata.normalize("NFKD", texto.lower()) if not unicodedata.combining(c))
    return TOKEN.findall(sin_acentos)


def texto_de(skill):
    # SC-6712: `busqueda` es vocabulario del catálogo (p. ej. en español, para fichas cuya descripción viene en inglés
    # de su fuente); sin él, «rediseña la portada de la web» no encuentra las skills de diseño.
    return f"{skill.name}: {skill.description} [{' '.join(skill.temas)}] {' '.join(skill.busqueda)}"


def bm25(consulta, docs, k1=1.5, b=0.75):
    """Puntuación BM25 de cada documento (lista de listas de tokens) frente a la consulta."""
    n, media = len(docs), (sum(map(len, docs)) / len(docs)) or 1
    df = Counter(t for d in docs for t in set(d))
    q = set(consulta)
    out = []
    for d in docs:
        tf = Counter(d)
        s = 0.0
        for t in q & tf.keys():
            idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
            s += idf * tf[t] * (k1 + 1) / (tf[t] + k1 * (1 - b + b * len(d) / media))
        out.append(s)
    return out


def coseno(a, b):
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return sum(x * y for x, y in zip(a, b)) / (na * nb) if na and nb else 0.0


def orden(puntos):
    """Nombres de `puntos` (nombre → puntuación), mejor primero; empates por nombre."""
    return sorted(puntos, key=lambda n: (-round(puntos[n], 6), n))


def fundir(rankings):
    """RRF: suma 1/(k+posición) de cada lista en que aparece el nombre."""
    puntos = Counter()
    for r in rankings:
        for pos, n in enumerate(r, 1):
            puntos[n] += 1 / (K_RRF + pos)
    return puntos


class Embebedor:
    """bge-m3 a través de LiteLLM (`POST /v1/embeddings`)."""

    def __init__(self, url, clave, modelo="bge-m3", http=None):
        self.modelo = modelo
        self.http = http or httpx.Client(base_url=url, timeout=30, headers={"Authorization": f"Bearer {clave}"})

    def vectores(self, textos):
        out = []
        for i in range(0, len(textos), LOTE):
            r = self.http.post("/v1/embeddings", json={"model": self.modelo, "input": textos[i:i + LOTE]})
            r.raise_for_status()
            out += [d["embedding"] for d in sorted(r.json()["data"], key=lambda d: d["index"])]
        return out


class Indice:
    def __init__(self, embebedor=None):
        self.emb = embebedor
        self._vec = {}  # texto -> vector
        self._snap = None
        self._nombres, self._toks, self._vecs = [], [], None

    def _preparar(self, snap):
        if snap is self._snap:
            return
        self._snap = snap
        self._nombres = sorted(snap.skills)
        textos = [texto_de(snap.skills[n]) for n in self._nombres]
        self._toks = [tokens(t) for t in textos]
        self._vecs = None
        if self.emb:
            nuevos = sorted({t for t in textos if t not in self._vec})
            try:
                for t, v in zip(nuevos, self.emb.vectores(nuevos)):
                    self._vec[t] = v
                self._vecs = [self._vec[t] for t in textos]
            except (httpx.HTTPError, KeyError, ValueError) as e:
                print(f"indice: embeddings no disponibles, solo texto: {e}", file=sys.stderr)

    def buscar(self, snap, consulta):
        """(nombres ordenados por relevancia, modo): modo 'hibrida' o 'texto'."""
        self._preparar(snap)
        listas = [orden({n: s for n, s in zip(self._nombres, bm25(tokens(consulta), self._toks)) if s > 0})]
        modo = "texto"
        if self._vecs is not None:
            try:
                qv = self.emb.vectores([consulta])[0]
            except (httpx.HTTPError, KeyError, ValueError, IndexError) as e:
                print(f"indice: consulta sin embedding, solo texto: {e}", file=sys.stderr)
            else:
                listas.append(orden({n: coseno(qv, v) for n, v in zip(self._nombres, self._vecs)}))
                modo = "hibrida"
        return orden(fundir(listas)), modo
