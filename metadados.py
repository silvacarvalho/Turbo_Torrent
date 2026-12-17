"""
TurboTorrent - gênero e classificação indicativa das obras encontradas na busca online.

Os sites de torrent não informam gênero nem classificação etária. Por isso cada obra
que a busca agrupou (busca.py) é procurada pelo título em catálogos abertos:

  Cinemeta   catálogo público do Stremio, com dados do IMDb. Acha o código IMDb pelo
             título, inclusive pelo título alternativo (ex. "Tropa de Elite"), e traz
             os gêneros. Sem cadastro.
  Wikidata   classificação indicativa brasileira (ClassInd) por código IMDb. Sem ela,
             usa a americana (MPA) convertida numa estimativa. O serviço de consultas da
             Wikidata aceita poucas consultas por minuto, por isso a tabela inteira fica
             salva em dados/classificacao.json e é renovada no máximo uma vez por mês.

A Wikidata quase não tem classificação de séries: para elas, em geral, só o gênero.

Também monta a lista de títulos sem busca digitada (explorar), filtrada por gênero,
classificação, ano e/ou lançamento: os mais populares do catálogo Cinemeta, com a
classificação da mesma tabela. "Lançamento" é o que estreou nos últimos 12 meses
(para séries, a estreia da primeira temporada).

Teste isolado:       python metadados.py "duna" [categoria]
Lista de títulos:    python metadados.py --explorar filme Ação 16
                     python metadados.py --explorar filme 1990-1999
                     python metadados.py --explorar serie lancamentos
Renovar a tabela:    python metadados.py --atualizar
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import date, timedelta
from itertools import zip_longest
from pathlib import Path

import busca

APP_DIR = Path(__file__).resolve().parent
ARQ_TABELA = APP_DIR / "dados" / "classificacao.json"        # vem com o programa
PASTA_ESTADO = Path(os.environ.get("TURBOTORRENT_ESTADO") or APP_DIR / ".estado")
ARQ_TABELA_NOVA = PASTA_ESTADO / "classificacao.json"        # renovação automática
ARQ_CACHE = PASTA_ESTADO / "metadados.json"

CINEMETA = "https://v3-cinemeta.strem.io"
WIKIDATA_SPARQL = "https://query.wikidata.org/sparql"
# a Wikidata pede um User-Agent que identifique o programa
UA_WIKIDATA = "TurboTorrent/1.0 (cliente de torrent para Windows; Python urllib)"

TIMEOUT = 8                  # segundos por requisição
PRAZO_TOTAL = 12             # segundos para uma leva de obras (o que faltar fica para a próxima)
MAX_OBRAS = 60
TTL_BUSCA = 15 * 86400       # resultados de busca por título guardados por 15 dias
TTL_META = 60 * 86400        # gêneros de um código IMDb guardados por 60 dias
IDADE_TABELA = 30 * 86400    # tabela de classificação renovada depois de 30 dias
MAX_CACHE = 5000

RE_IMDB = re.compile(r"tt\d{5,10}")
RE_PAIS = re.compile(r"\s*[(\[]?\b(?:us|usa|uk|au|ca|nz)[)\]]?$", re.I)   # "The Office US"

CLASSES = ("L", "10", "12", "14", "16", "18")
# itens da Wikidata para cada classificação indicativa (propriedade P3216)
CLASSIND_QID = {"Q26678731": "L", "Q26678732": "10", "Q26678733": "12",
                "Q26678734": "14", "Q26678735": "16", "Q26678736": "18"}
# estimativa a partir da classificação americana: entre os filmes que têm as duas
# (python metadados.py --atualizar mostra a comparação), a menor classificação
# indicativa que cobre uns 3/4 deles. Ex.: PG-13 -> 12 em 55%, 14 ou menos em 95%
MPA_PARA_CLASSIND = {"G": "L", "GP": "10", "PG": "10", "M/PG": "10", "M": "10",
                     "PG-13": "14", "R": "16", "NC-17": "18", "X": "18"}
ORDEM_MPA = ("G", "GP", "PG", "M/PG", "M", "PG-13", "R", "NC-17", "X")

# gêneros do IMDb (em inglês no Cinemeta) -> português
GENEROS = {
    "action": "Ação", "adventure": "Aventura", "animation": "Animação", "biography": "Biografia",
    "comedy": "Comédia", "crime": "Crime", "documentary": "Documentário", "drama": "Drama",
    "family": "Família", "fantasy": "Fantasia", "film-noir": "Noir", "game-show": "Game show",
    "history": "História", "horror": "Terror", "music": "Música", "musical": "Musical",
    "mystery": "Mistério", "news": "Jornalismo", "reality-tv": "Reality show", "romance": "Romance",
    "sci-fi": "Ficção científica", "science fiction": "Ficção científica", "short": "Curta-metragem",
    "sport": "Esporte", "talk-show": "Talk show", "thriller": "Suspense", "war": "Guerra",
    "western": "Faroeste", "adult": "Adulto",
}

# lista de títulos (explorar): gêneros que os catálogos "Popular" do Cinemeta aceitam
_GEN_FILMES = ("Action", "Adventure", "Animation", "Biography", "Comedy", "Crime", "Documentary", "Drama",
               "Family", "Fantasy", "History", "Horror", "Mystery", "Romance", "Sci-Fi", "Sport",
               "Thriller", "War", "Western")
GENEROS_CATALOGO = {"movie": _GEN_FILMES, "series": _GEN_FILMES + ("Reality-TV", "Talk-Show", "Game-Show")}
CATALOGO_TTL = 6 * 3600      # páginas do catálogo guardadas na memória por 6 h
EXP_ALVO = 40                # títulos que bastam para uma página da lista
EXP_RODADAS = 4              # páginas (de 50) lidas de cada catálogo por pedido, no máximo
EXP_PRAZO = 15               # segundos por pedido
# ano e lançamento são filtrados aqui (o catálogo não filtra), então lê bem mais páginas
EXP_RODADAS_PERIODO = 5
EXP_PARALELO = 8             # páginas pedidas de uma vez nesses filtros (divididas entre os catálogos)
EXP_PRAZO_PARCIAL = 5        # com algum título achado, não insiste além disso
DIAS_LANCAMENTO = 365


# --------------------------------------------------------------------------- #
# Rede e cache
# --------------------------------------------------------------------------- #
def _json(url: str, cabecalhos: dict | None = None, timeout: float = TIMEOUT):
    h = {"User-Agent": busca.UA, "Accept": "application/json"}
    h.update(cabecalhos or {})
    with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
        return json.loads(r.read(32 * 1024 * 1024).decode("utf-8", "replace"))


_FALTA = object()
_lock = threading.Lock()
_lock_arquivo = threading.Lock()
_cache: dict[str, dict] = {"busca": {}, "meta": {}}
_estado = {"cache_lido": False, "cache_sujo": False, "renovacao_tentada": False}


def _carregar_cache() -> None:
    with _lock:
        if _estado["cache_lido"]:
            return
        _estado["cache_lido"] = True
        try:
            d = json.loads(ARQ_CACHE.read_text("utf-8"))
        except (OSError, ValueError):
            return
        agora = time.time()
        for secao, ttl in (("busca", TTL_BUSCA), ("meta", TTL_META)):
            itens = d.get(secao) if isinstance(d, dict) else None
            if isinstance(itens, dict):
                _cache[secao] = {k: v for k, v in itens.items()
                                 if isinstance(v, list) and len(v) == 2 and agora - v[0] < ttl}


def _do_cache(secao: str, chave: str, ttl: float):
    with _lock:
        v = _cache[secao].get(chave)
    return v[1] if v and time.time() - v[0] < ttl else _FALTA


def _guardar(secao: str, chave: str, valor) -> None:
    with _lock:
        _cache[secao][chave] = [time.time(), valor]
        _estado["cache_sujo"] = True


def _salvar_cache() -> None:
    with _lock:
        if not _estado["cache_sujo"]:
            return
        _estado["cache_sujo"] = False
        for secao, itens in _cache.items():   # mantém só os mais recentes
            if len(itens) > MAX_CACHE:
                _cache[secao] = dict(sorted(itens.items(), key=lambda kv: kv[1][0])[-MAX_CACHE:])
        texto = json.dumps(_cache, ensure_ascii=False, separators=(",", ":"))
    with _lock_arquivo:
        try:
            PASTA_ESTADO.mkdir(parents=True, exist_ok=True)
            tmp = ARQ_CACHE.with_suffix(".tmp")
            tmp.write_text(texto, "utf-8")
            os.replace(tmp, ARQ_CACHE)
        except OSError:
            pass


# --------------------------------------------------------------------------- #
# Cinemeta: título -> código IMDb -> gêneros
# --------------------------------------------------------------------------- #
def _chave(titulo: str) -> str:
    """'Rick & Morty' e 'Rick and Morty' viram a mesma chave."""
    return busca._chave(re.sub(r"\s&\s", " and ", titulo or ""))


def _ano_de(texto) -> int | None:
    m = re.match(r"\s*(\d{4})", str(texto or ""))
    return int(m.group(1)) if m else None


def _cine_busca(tipo: str, titulo: str) -> list[dict]:
    chave = f"{tipo}|{_chave(titulo)}"
    v = _do_cache("busca", chave, TTL_BUSCA)
    if v is not _FALTA:
        return v
    d = _json(f"{CINEMETA}/catalog/{tipo}/top/search={urllib.parse.quote(titulo, safe='')}.json")
    cands = []
    for m in (d.get("metas") or [])[:10]:
        imdb = str(m.get("imdb_id") or m.get("id") or "")
        if RE_IMDB.fullmatch(imdb) and m.get("name"):
            cands.append({"imdb": imdb, "nome": str(m["name"]), "ano": _ano_de(m.get("releaseInfo"))})
    _guardar("busca", chave, cands)
    return cands


def _data_de(texto) -> str:
    """"2026-07-17T00:00:00.000Z" -> "2026-07-17" ("" se não for uma data)."""
    m = re.match(r"\d{4}-\d{2}-\d{2}", str(texto or ""))
    return m.group(0) if m else ""


def _cine_meta(tipo: str, imdb: str) -> dict:
    v = _do_cache("meta", f"{tipo}|{imdb}", TTL_META)
    if v is not _FALTA and "lancado" in v:   # guardados por versões antigas não têm a data
        return v
    m = _json(f"{CINEMETA}/meta/{tipo}/{imdb}.json").get("meta") or {}
    generos = m.get("genres") or m.get("genre") or []
    info = {"nome": str(m.get("name") or ""), "ano": _ano_de(m.get("releaseInfo") or m.get("year")),
            "lancado": _data_de(m.get("released")),
            "generos": [str(g) for g in generos if g][:6] if isinstance(generos, list) else []}
    _guardar("meta", f"{tipo}|{imdb}", info)
    return info


def _yts_generos(imdb: str) -> list[str]:
    """Gêneros do filme no YTS. O Cinemeta às vezes traz um só (Batman Begins: só "Crime")."""
    v = _do_cache("meta", f"yts|{imdb}", TTL_META)
    if v is not _FALTA:
        return v
    d = _json(f"{busca.YTS_URLS[0]}?" + urllib.parse.urlencode({"query_term": imdb, "limit": 1}))
    filmes = (d.get("data") or {}).get("movies") or []
    generos = [str(g) for g in filmes[0].get("genres") or [] if g] if filmes and filmes[0].get("imdb_code") == imdb else []
    _guardar("meta", f"yts|{imdb}", generos)
    return generos


def _escolher(cands: list[dict], titulos: list[str], chaves: set[str], ano: int | None,
              serie: bool, estrito: bool) -> list[dict]:
    """Candidatos do catálogo que correspondem à obra, do mais provável para o menos."""
    perto = (lambda c: c["ano"] and ano and abs(c["ano"] - ano) <= 1)
    exatos = [c for c in cands if _chave(c["nome"]) in chaves]
    if ano:
        bons = [c for c in exatos if perto(c)]
        if bons:
            return bons
        if not serie or estrito:
            # filme: o ano tem de bater. Com ano igual, o 1º resultado vale mesmo com outro
            # nome, porque a busca do catálogo também procura nos títulos alternativos
            return [cands[0]] if not estrito and cands and perto(cands[0]) else []
    if exatos or not serie or not cands:
        return exatos
    # série com outro nome no catálogo ("Sousou no Frieren" -> "Frieren: Beyond Journey's End"):
    # aceita o 1º resultado se um nome contém o outro ou se têm uma palavra em comum
    c, k = cands[0], _chave(cands[0]["nome"])
    contem = any(min(len(k), len(ch)) >= 5 and (k in ch or ch in k) for ch in chaves)
    palavras = {p for t in titulos for p in busca._norm(t).split() if len(p) >= 4 and not p.isdigit()}
    return [c] if contem or palavras & set(busca._norm(c["nome"]).split()) else []


def _resolver(obra: dict, categoria: str) -> tuple[str | None, str | None]:
    """(código IMDb, tipo no catálogo) da obra, ou (None, None)."""
    if obra["imdb"]:
        return obra["imdb"], "movie"
    serie = obra["serie"]
    titulos = [obra["titulo"], *obra["apelidos"]][:3]
    chaves = {k for t in titulos for k in (_chave(t), _chave(RE_PAIS.sub("", t))) if k}
    tentativas = [("series" if serie else "movie", t, False) for t in titulos]
    if not serie and obra["ano"]:   # minissérie baixada como filme ("Chernobyl 2019 1080p")
        tentativas.append(("series", obra["titulo"], True))
    anime = obra["anime"] or categoria == "anime"
    for tipo, titulo, estrito in tentativas:
        bons = _escolher(_cine_busca(tipo, titulo), titulos, chaves, obra["ano"], tipo == "series", estrito)
        if not bons:
            continue
        if anime and len(bons) > 1:   # "One Piece": o anime, não a série com atores
            for c in bons[:3]:
                if "Animation" in _cine_meta(tipo, c["imdb"])["generos"]:
                    return c["imdb"], tipo
        return bons[0]["imdb"], tipo
    return None, None


def _genero_pt(g: str) -> str:
    return GENEROS.get(g.strip().lower(), g.strip())


# --------------------------------------------------------------------------- #
# Classificação indicativa (tabela da Wikidata)
# --------------------------------------------------------------------------- #
_lock_tabela = threading.Lock()
_tabela: dict = {}


def _ler_tabela(arq: Path) -> dict | None:
    try:
        d = json.loads(arq.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) and isinstance(d.get("classind"), dict) else None


def _tabela_atual() -> dict:
    """{"gerado_em", "classind": {imdb: "14"}, "mpa": {imdb: "R"}} da tabela mais nova."""
    with _lock_tabela:
        if not _tabela:
            opcoes = [t for t in (_ler_tabela(ARQ_TABELA), _ler_tabela(ARQ_TABELA_NOVA)) if t]
            t = max(opcoes, key=lambda t: t.get("gerado_em") or 0, default={})
            _tabela.update(gerado_em=t.get("gerado_em") or 0,
                           classind={i: c for c, ids in (t.get("classind") or {}).items() for i in ids},
                           mpa={i: c for c, ids in (t.get("mpa") or {}).items() for i in ids})
        return _tabela


def _classificacao(imdb: str, generos: list[str]) -> tuple[str | None, bool, str]:
    """(classificação, é estimativa?, de onde veio)."""
    t = _tabela_atual()
    if imdb in t["classind"]:
        return t["classind"][imdb], False, "Classificação indicativa oficial (ClassInd)"
    mpa = t["mpa"].get(imdb)
    if mpa in MPA_PARA_CLASSIND:
        return MPA_PARA_CLASSIND[mpa], True, f"Estimada pela classificação americana ({mpa})"
    if "Adult" in generos:
        return "18", True, "Estimada: conteúdo adulto"
    return None, False, ""


def gerar_tabela() -> dict:
    """Baixa da Wikidata a classificação indicativa e a americana de todos os títulos com código IMDb."""
    consulta = """SELECT ?imdb ?ci ?mpa WHERE {
      { ?x wdt:P3216 ?ci } UNION { ?x wdt:P1657 ?v . ?v rdfs:label ?mpa FILTER(LANG(?mpa) = "en") }
      ?x wdt:P345 ?imdb .
    }"""
    url = WIKIDATA_SPARQL + "?" + urllib.parse.urlencode({"format": "json", "query": consulta})
    d = _json(url, {"User-Agent": UA_WIKIDATA, "Accept": "application/sparql-results+json"}, timeout=120)
    classind: dict[str, str] = {}
    mpa: dict[str, str] = {}
    for b in d["results"]["bindings"]:
        imdb = b["imdb"]["value"]
        if not RE_IMDB.fullmatch(imdb):
            continue
        if "ci" in b:
            c = CLASSIND_QID.get(b["ci"]["value"].rsplit("/", 1)[-1])
            if c and (imdb not in classind or CLASSES.index(c) > CLASSES.index(classind[imdb])):
                classind[imdb] = c     # com mais de uma, fica a mais restritiva
        elif "mpa" in b:
            m = b["mpa"]["value"].strip().upper().replace("RATED ", "")
            if m in ORDEM_MPA and (imdb not in mpa or ORDEM_MPA.index(m) > ORDEM_MPA.index(mpa[imdb])):
                mpa[imdb] = m
    if len(classind) < 1000:
        raise ValueError(f"tabela incompleta ({len(classind)} títulos com classificação indicativa)")
    agrupar = (lambda d, ordem: {c: sorted(i for i, v in d.items() if v == c) for c in ordem if c in d.values()})
    return {"gerado_em": int(time.time()), "fonte": "Wikidata: P3216 (ClassInd) e P1657 (MPA), por P345 (IMDb)",
            "classind": agrupar(classind, CLASSES),
            "mpa": agrupar({i: m for i, m in mpa.items() if i not in classind}, ORDEM_MPA),
            "_comparacao": _comparar(classind, mpa)}


def _comparar(classind: dict, mpa: dict) -> dict:
    """Para cada classificação americana, quantos filmes caem em cada classificação indicativa."""
    r: dict[str, dict] = {}
    for i, m in mpa.items():
        if i in classind:
            r.setdefault(m, {}).setdefault(classind[i], 0)
            r[m][classind[i]] += 1
    return r


def salvar_tabela(t: dict, arq: Path) -> None:
    t = {k: v for k, v in t.items() if not k.startswith("_")}
    arq.parent.mkdir(parents=True, exist_ok=True)
    tmp = arq.with_suffix(".tmp")
    linhas = [f'  "gerado_em": {t["gerado_em"]},', f'  "fonte": {json.dumps(t["fonte"])},']
    for secao in ("classind", "mpa"):   # uma classificação por linha: o arquivo fica legível
        grupos = ",\n".join(f"    {json.dumps(c)}: {json.dumps(ids)}" for c, ids in t[secao].items())
        linhas.append(f'  "{secao}": {{\n{grupos}\n  }}' + ("," if secao == "classind" else ""))
    tmp.write_text("{\n" + "\n".join(linhas) + "\n}\n", "utf-8")
    os.replace(tmp, arq)


def _renovar_tabela_se_antiga() -> None:
    with _lock:
        if _estado["renovacao_tentada"] or time.time() - _tabela_atual()["gerado_em"] < IDADE_TABELA:
            return
        _estado["renovacao_tentada"] = True

    def tarefa():
        try:
            salvar_tabela(gerar_tabela(), ARQ_TABELA_NOVA)
        except Exception:  # noqa: BLE001 - sem rede ou Wikidata fora do ar: fica a tabela atual
            return
        with _lock_tabela:
            _tabela.clear()     # relê na próxima consulta

    threading.Thread(target=tarefa, name="tabela-classificacao", daemon=True).start()


# --------------------------------------------------------------------------- #
# Consulta
# --------------------------------------------------------------------------- #
def _validar(o) -> dict | None:
    """Obra recebida da interface (o resumo que busca.buscar devolveu)."""
    if not isinstance(o, dict):
        return None
    oid = str(o.get("id") or "")[:300]
    titulo = " ".join(str(o.get("titulo") or "").split())[:150]
    if not oid or not titulo:
        return None
    ano = o.get("ano")
    ano = int(ano) if isinstance(ano, (int, float)) and 1900 <= ano <= 2100 else None
    imdb = str(o.get("imdb") or "")
    apelidos = o.get("apelidos") if isinstance(o.get("apelidos"), list) else []
    return {"id": oid, "titulo": titulo, "ano": ano, "serie": bool(o.get("serie")), "anime": bool(o.get("anime")),
            "imdb": imdb if RE_IMDB.fullmatch(imdb) else "",
            "apelidos": [" ".join(a.split())[:150] for a in apelidos if isinstance(a, str) and a.strip()][:2]}


def _info_obra(obra: dict, categoria: str) -> dict | None:
    imdb, tipo = _resolver(obra, categoria)
    if not imdb:
        return None
    m = _cine_meta(tipo, imdb)
    # código que veio do YTS: o YTS lista algumas minisséries como filme, e o catálogo
    # responde com outro título quando a série é pedida como filme. O ano denuncia
    if obra["imdb"] and obra["ano"] and not (m["ano"] and abs(m["ano"] - obra["ano"]) <= 1):
        s = _cine_meta("series", imdb)
        if s["ano"] and abs(s["ano"] - obra["ano"]) <= 1:
            m, tipo = s, "series"
    generos_en = list(m["generos"])
    if tipo == "movie" and len(generos_en) < 3:
        try:
            generos_en += [g for g in _yts_generos(imdb) if g not in generos_en]
        except Exception:  # noqa: BLE001 - YTS fora do ar: fica com os gêneros do Cinemeta
            pass
    classif, estimada, origem = _classificacao(imdb, generos_en)
    generos = list(dict.fromkeys(_genero_pt(g) for g in generos_en))
    return {"imdb": imdb, "nome": m["nome"], "ano": m["ano"], "lancado": m["lancado"], "generos": generos,
            "classificacao": classif, "estimada": estimada, "origem": origem}


def obter(obras: list, categoria: str = "tudo") -> dict:
    """Gênero, classificação, ano e data de estreia de cada obra.

    Devolve {"obras": {id: info ou None (não achada)}, "pendentes": n, "erro": texto}.
    Obras que não ficaram prontas no prazo (ou cuja consulta falhou) não aparecem em
    "obras": a interface pode pedir de novo depois."""
    lista = [o for o in map(_validar, obras or []) if o][:MAX_OBRAS]
    _carregar_cache()
    pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="metadados")
    futuros = [(o["id"], pool.submit(_info_obra, o, categoria)) for o in lista]
    wait([f for _, f in futuros], timeout=PRAZO_TOTAL)
    pool.shutdown(wait=False, cancel_futures=True)

    resultado, pendentes, erro = {}, 0, None
    for oid, f in futuros:
        if not f.done():
            pendentes += 1
        elif f.exception() is not None:
            pendentes += 1
            erro = erro or busca._msg_erro(f.exception())
        else:
            resultado[oid] = f.result()
    _salvar_cache()
    _renovar_tabela_se_antiga()
    return {"obras": resultado, "pendentes": pendentes, "erro": None if resultado else erro}


# --------------------------------------------------------------------------- #
# Explorar: lista de títulos por gênero e classificação, sem busca digitada
# --------------------------------------------------------------------------- #
_cache_catalogo: dict[str, tuple[float, tuple]] = {}


def generos_explorar() -> dict:
    """Gêneros (em português) que a lista de títulos oferece em cada categoria."""
    pt = {tipo: [_genero_pt(g) for g in gs] for tipo, gs in GENEROS_CATALOGO.items()}
    return {"tudo": list(dict.fromkeys(pt["movie"] + pt["series"])), "filme": pt["movie"], "serie": pt["series"],
            "anime": [g for g in pt["movie"] if g != _genero_pt("Animation")]}


def _titulo_catalogo(m: dict, tipo: str, genero: str | None) -> dict | None:
    imdb = str(m.get("imdb_id") or m.get("id") or "")
    if not RE_IMDB.fullmatch(imdb) or not m.get("name"):
        return None
    gens = m.get("genres") or m.get("genre") or []
    gens = [str(g) for g in gens if g][:6] if isinstance(gens, list) else []
    if genero and genero not in gens:   # veio do catálogo deste gênero
        gens.insert(0, genero)
    classif, estimada, origem = _classificacao(imdb, gens)
    ano = str(m.get("releaseInfo") or m.get("year") or "")[:12]
    nota = str(m.get("imdbRating") or "")
    poster = str(m.get("poster") or "")
    return {"imdb": imdb, "tipo": "serie" if tipo == "series" else "filme", "nome": str(m["name"])[:200],
            "ano": ano, "ano_ini": _ano_de(ano), "lancado": _data_de(m.get("released")), "generos": list(dict.fromkeys(_genero_pt(g) for g in gens)),
            "classificacao": classif, "estimada": estimada, "origem": origem,
            "nota": nota if re.fullmatch(r"\d{1,2}(\.\d)?", nota) else "",
            "poster": poster if poster.startswith("https://") else "",
            "descricao": " ".join(str(m.get("description") or "").split())[:500],
            # anime = animação japonesa. O Japão tem de ser o 1º país: nos filmes da Pixar e da
            # Disney ele também aparece, depois dos Estados Unidos
            "anime": "Animation" in gens and str(m.get("country") or "").startswith("Japan")}


def _catalogo(tipo: str, genero: str | None, skip: int) -> tuple[list[dict], int | None]:
    """Uma página do catálogo "Popular" -> (títulos, skip da próxima página ou None no fim)."""
    extra = "&".join(p for p in (f"genre={urllib.parse.quote(genero)}" if genero else "",
                                 f"skip={skip}" if skip else "") if p)
    url = f"{CINEMETA}/catalog/{tipo}/top{'/' + extra if extra else ''}.json"
    with _lock:
        v = _cache_catalogo.get(url)
    if v and time.time() - v[0] < CATALOGO_TTL:
        return v[1]
    d = _json(url)
    metas = [m for m in d.get("metas") or [] if isinstance(m, dict)]
    r = ([t for t in (_titulo_catalogo(m, tipo, genero) for m in metas) if t],
         skip + len(metas) if metas and d.get("hasMore") else None)
    with _lock:
        if len(_cache_catalogo) > 400:
            _cache_catalogo.clear()
        _cache_catalogo[url] = (time.time(), r)
    return r


def _fontes_explorar(categoria: str, generos: list[str]) -> list[tuple[str, str | None]]:
    """Catálogos a percorrer: (tipo, gênero em inglês ou None = todos)."""
    if categoria == "anime":    # anime = animação japonesa; os gêneros são filtrados depois
        return [("series", "Animation"), ("movie", "Animation")]
    tipos = {"filme": ["movie"], "serie": ["series"]}.get(categoria, ["movie", "series"])
    fontes = []
    for tipo in tipos:
        do_pt = {_genero_pt(g): g for g in GENEROS_CATALOGO[tipo]}
        fontes += [(tipo, do_pt[g]) for g in generos if g in do_pt] if generos else [(tipo, None)]
    return fontes


def _intervalo_anos(anos) -> tuple[int, int]:
    """[de, até] da interface -> (de, até), com os dois limites preenchidos."""
    v = [a if isinstance(a, int) and 1900 <= a <= 2100 else None for a in (list(anos or []) + [None, None])[:2]]
    de, ate = v[0] or 0, v[1] or 9999
    return (de, ate) if de <= ate else (ate, de)


def explorar(categoria: str = "tudo", generos=None, classes=None, cursor=None,
             anos=None, lancamentos: bool = False) -> dict:
    """Títulos mais populares de um ou mais gêneros (qualquer um deles) e/ou classificações.

    classes: "L", "10" ... "18", e "?" para os sem classificação conhecida.
    anos: [de, até], qualquer um dos dois pode ser None.
    lancamentos: só o que estreou nos últimos 12 meses.
    cursor: o "cursor" da resposta anterior, para continuar a lista (None = do começo).
    Devolve {"titulos": [...], "cursor": {...} ou None no fim, "erro": texto ou None}."""
    categoria = categoria if categoria in ("tudo", "filme", "serie", "anime") else "tudo"
    generos = [g for g in (generos or []) if isinstance(g, str)][:12]
    classes = {c for c in (classes or []) if c in CLASSES or c == "?"}
    fontes = _fontes_explorar(categoria, generos)
    de, ate = _intervalo_anos(anos)
    por_ano = (de, ate) != (0, 9999)
    hoje = date.today()
    estreia_min, estreia_max = (hoje - timedelta(days=DIAS_LANCAMENTO)).isoformat(), hoje.isoformat()
    rodadas = EXP_RODADAS_PERIODO if por_ano or lancamentos else EXP_RODADAS
    cursor = cursor if isinstance(cursor, dict) else {}
    pos: dict[str, int | None] = {}
    for tipo, gen in fontes:
        k = f"{tipo}|{gen or ''}"
        v = cursor.get(k) if cursor else 0     # catálogo fora do cursor = já chegou ao fim
        pos[k] = v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 100_000 else None
    alvo = {f"{t}|{g or ''}": (t, g) for t, g in fontes}

    def passa(t: dict) -> bool:
        if categoria == "anime" and not (t["anime"] and (not generos or set(generos) & set(t["generos"]))):
            return False
        if por_ano and not (t["ano_ini"] and de <= t["ano_ini"] <= ate):
            return False
        if lancamentos and not estreia_min <= t["lancado"] <= estreia_max:
            return False
        return not classes or (t["classificacao"] or "?") in classes

    titulos, vistos, erro, falharam = [], set(), None, set()
    inicio = time.time()
    pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="explorar")
    try:
        for _ in range(rodadas):
            ativas = [k for k, p in pos.items() if p is not None and k not in falharam]
            gasto = time.time() - inicio
            if not ativas or len(titulos) >= EXP_ALVO or gasto > EXP_PRAZO or (titulos and gasto > EXP_PRAZO_PARCIAL):
                break
            # páginas têm 50 títulos: dá para pedir as seguintes sem esperar a anterior
            n = max(1, EXP_PARALELO // len(ativas)) if por_ano or lancamentos else 1
            futuros = {k: [pool.submit(_catalogo, *alvo[k], pos[k] + 50 * i) for i in range(n)] for k in ativas}
            paginas = []
            for k, lote in futuros.items():
                itens = []
                for f in lote:
                    try:
                        pagina, prox = f.result(timeout=max(1.0, EXP_PRAZO + 2 - (time.time() - inicio)))
                    except Exception as e:  # noqa: BLE001 - fica para o próximo pedido
                        falharam.add(k)
                        erro = erro or busca._msg_erro(e)
                        break
                    itens += pagina
                    pos[k] = prox
                    if prox is None:    # fim do catálogo
                        break
                paginas.append(itens)
            # intercala os catálogos: o 1º de cada um, depois o 2º de cada um...
            for linha in zip_longest(*paginas):
                for t in linha:
                    if t and t["imdb"] not in vistos and passa(t):
                        vistos.add(t["imdb"])
                        titulos.append(t)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    _renovar_tabela_se_antiga()
    resto = {k: p for k, p in pos.items() if p is not None}
    return {"titulos": titulos, "cursor": resto or None, "erro": None if titulos else erro}


# --------------------------------------------------------------------------- #
# Linha de comando
# --------------------------------------------------------------------------- #
def _main():
    sys.stdout.reconfigure(encoding="utf-8")
    if len(sys.argv) < 2:
        print(__doc__)
        return
    if sys.argv[1] == "--atualizar":
        t = gerar_tabela()
        for m, dist in sorted(t["_comparacao"].items(), key=lambda kv: ORDEM_MPA.index(kv[0])):
            total = sum(dist.values())
            print(f"MPA {m:6} ({total:5} filmes) -> " + "  ".join(
                f"{c}: {dist.get(c, 0) * 100 // total}%" for c in CLASSES))
        salvar_tabela(t, ARQ_TABELA)
        print(f"{sum(map(len, t['classind'].values()))} títulos com classificação indicativa, "
              f"{sum(map(len, t['mpa'].values()))} só com a americana -> {ARQ_TABELA}")
        return
    if sys.argv[1] == "--explorar":
        args = sys.argv[2:]
        cat = args.pop(0) if args and args[0] in ("tudo", "filme", "serie", "anime") else "tudo"
        classes = [a.upper() for a in args if a.upper() in CLASSES or a == "?"]
        anos, lancamentos = None, "lancamentos" in args
        for a in args:
            if m := re.fullmatch(r"((?:19|20)\d\d)(?:-((?:19|20)\d\d))?", a):
                anos = [int(m.group(1)), int(m.group(2) or m.group(1))]
        generos = [a for a in args if a.upper() not in CLASSES and a not in ("?", "lancamentos")
                   and not a[:1].isdigit()]
        t0 = time.time()
        r = explorar(cat, generos, classes, anos=anos, lancamentos=lancamentos)
        print(f"{len(r['titulos'])} títulos, {time.time() - t0:.1f} s, cursor: {r['cursor']}, erro: {r['erro']}")
        for t in r["titulos"]:
            c = (t["classificacao"] or "-") + ("*" if t["estimada"] else "")
            print(f"[{c:>3}] {t['nome'][:45]:<45} {t['ano']:<10} {t['tipo']:<5} {'anime ' if t['anime'] else ''}"
                  f"{', '.join(t['generos'])}")
        return
    r = busca.buscar(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "tudo")
    t0 = time.time()
    m = obter(r["obras"], r["categoria"])
    print(f"{len(r['obras'])} obras, {time.time() - t0:.1f} s, pendentes: {m['pendentes']}, erro: {m['erro']}")
    for o in r["obras"]:
        i = m["obras"].get(o["id"], "?")
        if isinstance(i, dict):
            c = (i["classificacao"] or "-") + ("*" if i["estimada"] else "")
            desc = f"[{c:>3}] {', '.join(i['generos'])}  = {i['nome']} ({i['ano']}) {i['imdb']}"
        else:
            desc = "não achada" if i is None else "pendente"
        print(f"{o['seeds']:>6}  {o['titulo'][:40]:<40} {o['ano'] or '':<5} {desc}")


if __name__ == "__main__":
    _main()
