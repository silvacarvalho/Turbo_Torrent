"""
TurboTorrent - busca de torrents na internet.

Consulta várias fontes públicas ao mesmo tempo, junta os resultados repetidos
(mesmo info-hash), descarta o que não corresponde ao termo buscado e devolve a
lista pronta para a interface: link magnet, seeds, tamanho, qualidade e idioma.
Cada resultado também traz "grupo" (obra + temporada/episódio, lidos do nome),
que a interface usa para juntar as várias versões do mesmo filme ou episódio,
e a resposta traz "obras", o resumo de cada obra para buscar gênero e
classificação indicativa (metadados.py).

Fontes (nenhuma exige cadastro ou chave):
  Knaben        meta-busca que indexa Pirate Bay, 1337x, Nyaa, YTS e outros
  torrents-csv  índice aberto de torrents, com seeds atualizados
  Nyaa          anime, música e livros japoneses (RSS)
  YTS           filmes (API oficial)

Teste isolado:  python busca.py "big buck bunny" [categoria]
"""

from __future__ import annotations

import base64
import html
import json
import re
import socket
import string
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime
from email.utils import parsedate_to_datetime
from threading import Lock

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
TIMEOUT = 12           # segundos por requisição
PRAZO_TOTAL = 15       # segundos para a busca inteira (fontes lentas ficam de fora)
MAX_RESULTADOS = 300
CACHE_TTL = 300        # repetir a mesma busca em até 5 min não consulta a rede de novo

CATEGORIAS = ("tudo", "filme", "serie", "anime", "musica", "programa", "jogo", "livro", "outro")

TRACKERS = [
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.demonii.com:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://exodus.desync.com:6969/announce",
    "udp://explodie.org:6969/announce",
]
MAX_TRACKERS = 15


# --------------------------------------------------------------------------- #
# Rede
# --------------------------------------------------------------------------- #
def _get(url: str, dados: bytes | None = None, cabecalhos: dict | None = None) -> bytes:
    h = {"User-Agent": UA, "Accept": "*/*"}
    h.update(cabecalhos or {})
    req = urllib.request.Request(url, data=dados, headers=h)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return r.read(8 * 1024 * 1024)


def _json(url: str, corpo: dict | None = None):
    if corpo is None:
        bruto = _get(url, cabecalhos={"Accept": "application/json"})
    else:
        bruto = _get(url, json.dumps(corpo).encode("utf-8"),
                     {"Accept": "application/json", "Content-Type": "application/json"})
    return json.loads(bruto.decode("utf-8", "replace"))


def _msg_erro(e: BaseException) -> str:
    if isinstance(e, urllib.error.HTTPError):
        return f"o site respondeu com erro {e.code}"
    if isinstance(e, (socket.timeout, TimeoutError)):
        return "tempo esgotado"
    if isinstance(e, urllib.error.URLError):
        if isinstance(e.reason, (socket.timeout, TimeoutError)):
            return "tempo esgotado"
        return "site inacessível (sem conexão ou bloqueado pela operadora)"
    if isinstance(e, (ValueError, ET.ParseError)):
        return "resposta inválida do site"
    return str(e) or e.__class__.__name__


# --------------------------------------------------------------------------- #
# Info-hash e magnet
# --------------------------------------------------------------------------- #
def _hash(valor) -> str | None:
    """Normaliza um info-hash (hex de 40 ou base32 de 32 caracteres) para hex minúsculo."""
    v = str(valor or "").strip()
    if re.fullmatch(r"[0-9a-fA-F]{40}", v):
        return v.lower()
    if re.fullmatch(r"[A-Za-z2-7]{32}", v):
        try:
            return base64.b32decode(v.upper()).hex()
        except Exception:
            return None
    return None


def _hash_do_magnet(magnet: str | None) -> str | None:
    m = re.search(r"urn:btih:([0-9A-Za-z]+)", magnet or "")
    return _hash(m.group(1)) if m else None


def _trackers_do_magnet(magnet: str | None) -> list[str]:
    if not magnet:
        return []
    try:
        return urllib.parse.parse_qs(urllib.parse.urlsplit(magnet).query).get("tr", [])
    except Exception:
        return []


def montar_magnet(ih: str, nome: str, trackers=()) -> str:
    vistos, lista = set(), []
    for t in [*TRACKERS, *trackers]:
        if t and t not in vistos and len(lista) < MAX_TRACKERS:
            vistos.add(t)
            lista.append(t)
    partes = [f"xt=urn:btih:{ih}", "dn=" + urllib.parse.quote(nome or ih, safe="")]
    partes += ["tr=" + urllib.parse.quote(t, safe="") for t in lista]
    return "magnet:?" + "&".join(partes)


# --------------------------------------------------------------------------- #
# Análise do nome: relevância, categoria, qualidade, idioma
# --------------------------------------------------------------------------- #
def _norm(s: str) -> str:
    """minúsculas, sem acentos, só letras/números separados por espaço."""
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def _tokens_busca(termo: str) -> list[str]:
    return [t for t in _norm(termo).split() if len(t) > 1 or t.isdigit()]


def _relevancia(tokens: list[str], nome: str) -> float:
    """Fração das palavras buscadas presentes no nome (1.0 = todas)."""
    if not tokens:
        return 1.0
    n = _norm(nome)
    palavras, junto = set(n.split()), n.replace(" ", "")
    if "".join(tokens) in junto:          # "spider man" casa com "Spiderman"
        return 1.0
    achou = sum(1 for t in tokens if t in palavras or (len(t) >= 3 and t in junto))
    return achou / len(tokens)


RE_EPISODIO = re.compile(r"\bs\d{1,2} ?e\d{1,3}\b|\b\d{1,2}x\d{2}\b")
RE_SERIE = re.compile(r"\bs\d{1,2}\b|\bseason\b|\btemporada\b|\bcomplete series\b|\bminiseries\b")
RE_VIDEO = re.compile(r"\b(2160p|1080p|1080i|720p|480p|4k|uhd|bluray|blu ray|bdrip|brrip|bdremux|remux|"
                      r"web dl|webdl|webrip|hdtv|dvdrip|dvdr|hdrip|x264|x265|h264|h265|h 264|h 265|hevc|"
                      r"xvid|10bit|hdcam|camrip|telesync|dublado|legendado)\b")
RE_MUSICA = re.compile(r"\b(flac|mp3|320kbps|discography|discografia|lossless|24bit|vinyl|album|ost)\b")
RE_JOGO = re.compile(r"\b(repack|fitgirl|dodi|elamigos|codex|plaza|skidrow|empress|tenoke|rune|gog|"
                     r"razor1911|flt|cpy|nsw|switch|ps4|ps5|xbox)\b")
RE_PROGRAMA = re.compile(r"\b(x64|x86|win64|win32|portable|apk|setup|macos|multilingual|activated)\b")
RE_LIVRO = re.compile(r"\b(epub|pdf|mobi|azw3|ebook|ebooks|cbr|cbz|audiobook)\b")
RE_ADULTO = re.compile(r"\b(xxx|porn|porno|onlyfans|brazzers|nsfw|hentai)\b")
# (".com" fica de fora: muitos nomes terminam com o site do uploader, ex. "WWW.SITE.COM")
RE_SUSPEITO = re.compile(r"\.(exe|scr|bat|cmd|lnk|msi|vbs|js|jar|pif)\s*$", re.I)


def _categoria_pelo_nome(n: str) -> str:
    if RE_EPISODIO.search(n) or RE_SERIE.search(n):
        return "serie"
    if RE_VIDEO.search(n):
        return "filme"
    if RE_LIVRO.search(n):
        return "livro"
    if RE_MUSICA.search(n):
        return "musica"
    if RE_JOGO.search(n):
        return "jogo"
    if RE_PROGRAMA.search(n):
        return "programa"
    return "outro"


def _qualidade(n: str) -> str:
    if re.search(r"\b(cam|hdcam|camrip|hdts|telesync|telecine)\b", n):
        return "CAM"
    if re.search(r"\b(2160p|4k|uhd)\b", n):
        return "4K"
    if re.search(r"\b1080[pi]\b", n):
        return "1080p"
    if re.search(r"\b720p\b", n):
        return "720p"
    if re.search(r"\b(480p|576p|360p|dvdrip|xvid)\b", n):
        return "SD"
    return ""


def _extras(n: str) -> list[str]:
    ex = []
    if re.search(r"\b(x265|h265|h 265|hevc)\b", n):
        ex.append("HEVC")
    if re.search(r"\b(hdr|hdr10|dv|dovi|dolby vision)\b", n):
        ex.append("HDR")
    if re.search(r"\bremux\b", n):
        ex.append("REMUX")
    return ex


def _idiomas(n: str) -> list[str]:
    tags = []
    if re.search(r"\b(dublad[oa]s?|nacional)\b", n):
        tags.append("Dublado")
    if re.search(r"\bdual\b", n):
        tags.append("Dual Áudio")
    if re.search(r"\blegendad[oa]s?\b", n):
        tags.append("Legendado")
    if not tags and re.search(r"\b(pt ?br|portugues|portuguese|brazilian)\b", n):
        tags.append("PT-BR")
    return tags


# idiomas como aparecem nos nomes (já normalizados por _norm)
AUDIOS = (
    ("Português", r"portugues[e]?|por|pt ?br|dublad[oa]|nacional"),
    ("Inglês", r"english|ingles|eng"),
    ("Japonês", r"japanese|japones|jpn|jap"),
    ("Espanhol", r"spanish|espanol|espanhol|spa|esp|latino|castellano"),
    ("Francês", r"french|truefrench|frances|fre|fra|vff"),
    ("Alemão", r"german|deutsch|ger|deu"),
    ("Italiano", r"italian|italiano|ita"),
    ("Russo", r"russian|rus"),
    ("Hindi", r"hindi|hin"),
    ("Tâmil", r"tamil|tam"),
    ("Télugo", r"telugu|tel"),
    ("Coreano", r"korean|kor"),
    ("Chinês", r"chinese|mandarin|chi"),
    ("Árabe", r"arabic|ara"),
)
_LINGUA = "(?:" + "|".join(p for _, p in AUDIOS) + ")"
# idiomas de legenda não contam como áudio: "Eng Sub", "POR ENG subs", "Subs Eng Fre"
RE_LEGENDA = re.compile(rf"\b(?:{_LINGUA} )+(?:hard ?|soft ?)?(?:e?subs?|subbed|subtitles?|legendas?)\b"
                        rf"|\b(?:e?subs?|subtitles?|legendas?)(?: {_LINGUA}\b)+")
# fim do título: os idiomas só valem depois daqui ("The Italian Job 1969 ..." não é áudio italiano)
RE_PARTE_TECNICA = re.compile(r"\b(?:19\d\d|20\d\d|s\d\d?(?:e\d+)?|2160p|1080p|720p|480p|dual|multi|"
                              r"web ?dl|web ?rip|blu ?ray|bd ?rip|hdtv|dvd ?rip|dublado)\b")


def _audios(n: str, categoria: str) -> tuple[list[str], bool]:
    """(idiomas de áudio informados no nome, é só o provável?). Os sites não informam as
    faixas do arquivo: só dá para saber o que o nome do torrent diz."""
    m = RE_PARTE_TECNICA.search(n, 1)
    if not m:
        return [], False
    tecnica = RE_LEGENDA.sub(" ", re.sub(r"\bin russian\b", " ", n[m.start():]))   # título de anime
    achados = [nome for nome, padrao in AUDIOS if re.search(rf"\b(?:{padrao})\b", tecnica)]
    dual = re.search(r"\bdual\b", n)
    if dual or re.search(r"\bmulti (?:audio|lang)", n) or len(achados) > 1:
        if achados:
            return achados, False
        if dual and categoria == "anime":   # nos animes, "Dual Audio" é japonês + inglês
            return ["Japonês", "Inglês"], True
    return [], False


def _data_iso(texto) -> int:
    try:
        return int(datetime.fromisoformat(str(texto).replace("Z", "+00:00")).timestamp())
    except Exception:
        return 0


def _tamanho_texto(texto: str) -> int:
    """'1.4 GiB' / '700 MB' -> bytes."""
    m = re.match(r"\s*([\d.,]+)\s*([KMGT]?)i?B", texto or "", re.I)
    if not m:
        return 0
    n = float(m.group(1).replace(",", ""))
    return int(n * 1024 ** "BKMGT".index((m.group(2) or "B").upper()))


def _int(v) -> int:
    try:
        return max(0, int(v or 0))
    except (TypeError, ValueError):
        return 0


def _item(*, ih, nome, tamanho=0, seeds=0, peers=0, data=0, categoria=None,
          origem="", via="", trackers=(), pagina="", imdb="") -> dict:
    nome = html.unescape(nome)   # alguns sites mandam "&ndash;", "&amp;"
    n = _norm(nome)
    cat = categoria
    if not cat or cat == "outro" or (cat == "filme" and RE_EPISODIO.search(n)):
        cat = _categoria_pelo_nome(n) if cat != "filme" else "serie"
    idiomas = _idiomas(n)
    audios, provaveis = _audios(_norm(re.sub(r"(?i)\+\s*(?=e?subs?\b)", " mais ", nome)), cat)   # "Esp-Eng+sub": são áudios
    return {
        "hash": ih,
        "nome": nome.strip(),
        "tamanho": _int(tamanho),
        "seeds": _int(seeds),
        "peers": _int(peers),
        "data": _int(data),
        "categoria": cat,
        "qualidade": _qualidade(n),
        "extras": _extras(n),
        "idiomas": idiomas,
        "pt": any(t != "Dual Áudio" for t in idiomas) or "Português" in audios,
        "audios": audios,
        "audios_provaveis": provaveis,
        "suspeito": bool(RE_SUSPEITO.search(nome.strip())) and cat in ("filme", "serie", "anime", "musica"),
        "fontes": [origem] if origem else [],
        "pagina": pagina if str(pagina).startswith(("https://", "http://")) else "",
        "_adulto": cat == "adulto" or bool(RE_ADULTO.search(n)),
        "_via": {via},
        "_trackers": list(trackers),
        "_imdb": imdb if re.fullmatch(r"tt\d{5,10}", str(imdb or "")) else "",
    }


# --------------------------------------------------------------------------- #
# Agrupamento: título da obra, temporada e episódio a partir do nome do torrent
# --------------------------------------------------------------------------- #
# "[SubsPlease] ", "【...】", "WWW.SITE.COM - " no começo do nome
RE_PREFIXO = re.compile(
    r"^\s*(?:(?:\[[^\]]*\]|【[^】]*】)\s*[-–|:]*\s*"
    r"|(?:www\s*\.\s*)?[a-z0-9-]+\s*\.\s*(?:com|net|org|to|tv|me|info|cc|io|ws|xyz|site|biz|vip|top|club|blog|li)"
    r"(?:\s*\.\s*br)?\s*[-–|:]+\s*)+", re.I)
RE_SE = re.compile(r"\bs(\d{1,2}) ?-? ?e(\d{1,4})(?: ?(?:-|~|&) ?e?(\d{1,4})\b|e(\d{1,4})\b)?", re.I)   # S01E02, S01E01-E03
RE_NX = re.compile(r"\b(\d{1,2})x(\d{2,3})\b", re.I)                                               # 1x02
# S01-S05, S01-5, S1+S2 (mas não "S2 - 03", que é temporada 2 episódio 3)
RE_TEMPS_S = re.compile(r"\bs(\d{1,2})((?:(?:-|~|\+)s?\d{1,2}\b| ?(?:-|~|&|\+|to) ?s\d{1,2}\b)+)", re.I)
RE_TEMP_PAL = re.compile(r"\b(?:seasons?|temporadas?|saisons?|staffel|series) ?(\d{1,2})"
                         r"(?: ?(?:-|~|a|à|to|e|&|and|\+) ?(\d{1,2}))?\b", re.I)                     # Season 1, Temporadas 1 a 5
RE_TEMP_ORD = re.compile(r"\b(\d{1,2}) ?(?:ª|º|a|o|st|nd|rd|th)? ?(?:temporada|season)\b", re.I)   # 1ª Temporada, 2nd Season
RE_S = re.compile(r"\bs(\d{1,2})(?:v\d)?\b", re.I)                                                  # S01, S01v2
RE_EP_PAL = re.compile(r"\b(?:ep|eps|episodes?|epis[oó]dios?)\.? ?(\d{1,4})(?: ?[-~] ?(\d{1,4}))?\b", re.I)  # EP1173
RE_EP_ANIME = re.compile(r" - (?!(?:19|20)\d\d\b)(\d{1,4})(?:v\d)?(?: ?[-~] ?(\d{1,4}))?(?=[\s\[(]|$)")  # "Título - 05"
RE_EP_LOTE = re.compile(r"[\[(](\d{1,3}) ?[-~] ?(\d{1,3})[\])]")                                    # "(01-10)"
RE_COMPLETA = re.compile(r"\b(?:(?:the )?complete series|s[eé]rie completa|all seasons|"
                         r"todas (?:as )?temporadas|complete collection)\b", re.I)
RE_COMPLETO = re.compile(r"\bcomplet[eao]\b", re.I)
RE_TEC = re.compile(r"\b(?:2160p|1080[pi]|720p|576p|480p|360p|4k|uhd|blu ?ray|bdrip|brrip|bdremux|remux|"
                    r"web ?-?dl|web ?-?rip|hdtv|dvdrip|dvdr|hdrip|hdtc|hd ?-?ts|[xh] ?26[45]|hevc|xvid|divx|"
                    r"10 ?-?bits?|hdr(?:10)?|hdcam|camrip|telesync|dublad[oa]s?|legendad[oa]s?|"
                    r"dual(?: ?-?audio)?|nacional|vostfr|multi ?-?subs?|repack|extended|unrated|remastered|"
                    r"imax|v ?\d+(?:\.\d+)+)\b", re.I)
RE_ANO = re.compile(r"(?<![\dx])((?:19[2-9]|20[0-3])\d)(?![\dx])", re.I)
RE_ANO_PAREN = re.compile(r"[\[(]((?:19[2-9]|20[0-3])\d)[\])]")
RE_CORTE = re.compile(r"[\[(]| \| | / ")
RE_CJK = re.compile(r"[☀-➿　-鿿가-힯＀-￯]")


def _chave(titulo: str) -> str:
    """'Spider-Man' e 'Spiderman' viram a mesma chave."""
    return _norm(titulo).replace(" ", "")


def _legivel(titulo: str) -> bool:
    """Falso para títulos vazios ou quase todos em ideogramas (ex. '★01月新番★')."""
    return bool(_chave(titulo)) and len(RE_CJK.findall(titulo)) < len(re.findall(r"[A-Za-z0-9]", titulo))


def _limpar(s: str) -> str:
    s = re.sub(r"(?<!\d)\.|\.(?!\d)", " ", s.replace("_", " "))   # "Dune.2021" -> "Dune 2021"; "5.1" fica
    return " ".join(s.split())


def _ano(s: str) -> tuple[int, int] | None:
    """(posição, ano) do lançamento. '1917 (2019)' -> 2019; 'Wonder Woman 1984 2020' -> 2020."""
    m = RE_ANO_PAREN.search(s)
    if m and m.start() > 0:
        return m.start(), int(m.group(1))
    anos = [(m.start(), int(m.group(1))) for m in RE_ANO.finditer(s) if m.start() > 0]
    if not anos:
        return None
    if len(anos) > 1 and not s[anos[0][0] + 4:anos[1][0]].strip(" ."):
        return anos[1]
    return anos[0]


def _cortar(s: str, serie: bool, anime: bool) -> str:
    """Título = o que vem antes da primeira marca técnica, de temporada ou de ano."""
    fim = len(s)
    regras = [RE_TEC, RE_CORTE, RE_SE, RE_NX, RE_TEMPS_S, RE_TEMP_PAL, RE_TEMP_ORD, RE_S, RE_EP_PAL, RE_COMPLETA]
    if anime:
        regras.append(RE_EP_ANIME)
    if serie:
        regras.append(RE_COMPLETO)
    for r in regras:
        for m in r.finditer(s):
            if m.start() > 0:
                fim = min(fim, m.start())
                break
    a = _ano(s)
    if a:
        fim = min(fim, a[0])
    return s[:fim].strip(" -–—:|,.+&'\"[]()【】★☆")


def _estrutura(s: str, categoria: str, anime: bool) -> dict:
    """Temporada/episódio indicados no nome."""
    e = {"tipo": None, "t1": None, "t2": None, "e1": None, "e2": None}
    m = RE_SE.search(s) or RE_NX.search(s)
    if m:
        e1 = int(m.group(2))
        e2 = next((int(g) for g in m.groups()[2:] if g), None) if m.re is RE_SE else None
        e.update(tipo="episodio", t1=int(m.group(1)), e1=e1, e2=e2 if e2 and e2 > e1 else None)
        return e
    m = RE_TEMPS_S.search(s)
    if m:
        t1, t2 = int(m.group(1)), int(re.findall(r"\d{1,2}", m.group(2))[-1])
        e.update(tipo="temporadas" if t2 > t1 else "temporada", t1=t1, t2=t2 if t2 > t1 else None)
    else:
        m = RE_TEMP_PAL.search(s)
        if m:
            t1, t2 = int(m.group(1)), int(m.group(2) or 0)
            e.update(tipo="temporadas" if t2 > t1 else "temporada", t1=t1, t2=t2 if t2 > t1 else None)
        else:
            m = RE_TEMP_ORD.search(s) or RE_S.search(s)
            if m:
                e.update(tipo="temporada", t1=int(m.group(1)))
    if e["tipo"] in (None, "temporada"):
        # "EP1173", "Episode 5"; anime costuma numerar assim: "[Grupo] Título - 05" ou "Título S2 - 05"
        m = RE_EP_PAL.search(s)
        if not (m and m.start() > 0) and (anime or e["tipo"]):
            m = RE_EP_ANIME.search(s)
        if m and m.start() > 0:
            e1, e2 = int(m.group(1)), int(m.group(2) or 0)
            e.update(tipo="episodio", e1=e1, e2=e2 if e2 > e1 else None)
        elif (anime or e["tipo"]) and (m := RE_EP_LOTE.search(s)):
            e1, e2 = int(m.group(1)), int(m.group(2))
            if e2 > e1:
                e.update(tipo="episodio", e1=e1, e2=e2)
    if e["tipo"] is None and categoria in ("serie", "anime"):
        if RE_COMPLETA.search(s) or RE_COMPLETO.search(s):
            e["tipo"] = "completa"
    return e


def _analisar(nome: str, categoria: str) -> dict:
    sem_prefixo = RE_PREFIXO.sub("", nome)
    tinha_grupo = sem_prefixo != nome.lstrip()
    s = _limpar(sem_prefixo)
    anime = tinha_grupo or categoria in ("anime", "serie")
    # nome todo entre colchetes ("[Grupo][Título][29-38][1080p]"): lê a estrutura do nome sem colchetes
    est = _estrutura(s if _legivel(s) else _limpar(re.sub(r"[\[\]【】]", " ", nome)), categoria, anime)
    a = _ano(s)
    # sem temporada/episódio no nome mas com ano: é filme, mesmo que o site tenha classificado como série
    serie = est["tipo"] is not None or (categoria in ("serie", "anime") and not a)
    if serie and est["tipo"] is None:
        est["tipo"] = "outro"

    # títulos alternativos: "Sousou no Frieren | Frieren: Beyond..." ou "(Sousou no Frieren, Multi-Subs)"
    candidatos = [_cortar(p, serie, anime) for p in re.split(r" \| | / ", s)]
    candidatos += [_cortar(c.split(",")[0].strip(), serie, anime) for c in re.findall(r"\(([^()]*)\)", s)]
    titulo = _cortar(s, serie, anime)
    if not _legivel(titulo):  # título em ideogramas ou dentro de colchetes: usa o primeiro legível
        dentro = [_cortar(_limpar(c), serie, anime) for c in re.findall(r"[\[【]([^\]】]*)[\]】]", nome)]
        titulo = next((c for c in candidatos + dentro if _legivel(c)), "") or titulo or s[:60] or nome[:60]
    chave = _chave(titulo) or _chave(nome) or nome
    apelidos = {k for c in candidatos if (k := _chave(c)) and k != chave and len(k) >= 4 and not k.isdigit()}
    return {"titulo": " ".join(titulo.split()), "chave": chave, "apelidos": apelidos,
            "ano": a[1] if a else None, "serie": serie, **est}


def _parte(a: dict) -> dict:
    """Rótulos e ordem da parte (episódio, temporada...) dentro da obra."""
    tipo, t1, t2, e1, e2 = a["tipo"], a["t1"], a["t2"], a["e1"], a["e2"]
    nome_t = (lambda t: "Especiais" if t == 0 else f"Temporada {t}")
    eps = f"Episódios {e1} a {e2}" if e2 else f"Episódio {e1}"
    if tipo == "completa":
        return {"id": "C", "rotulo": "Série completa", "longa": "Série completa", "secao": None, "ordem": [0]}
    if tipo == "temporadas":
        r = f"Temporadas {t1} a {t2}"
        return {"id": f"T{t1}-{t2}", "rotulo": r, "longa": r, "secao": None, "ordem": [1, t1, t2]}
    if tipo == "temporada":
        return {"id": f"T{t1}", "rotulo": "Temporada completa", "longa": f"{nome_t(t1)} completa",
                "secao": nome_t(t1), "ordem": [2, t1, 0, 0, 0]}
    # pacotes de episódios ("Episódios 1 a 10") vêm antes dos episódios avulsos
    if tipo == "episodio" and t1 is not None:
        return {"id": f"T{t1}E{e1}-{e2 or ''}", "rotulo": eps, "longa": f"{nome_t(t1)} · {eps}",
                "secao": nome_t(t1), "ordem": [2, t1, 2 if e2 else 3, e1, e2 or 0]}
    if tipo == "episodio":
        return {"id": f"E{e1}-{e2 or ''}", "rotulo": eps, "longa": eps, "secao": "Episódios",
                "ordem": [3, 0, 2 if e2 else 3, e1, e2 or 0]}
    return {"id": "O", "rotulo": "Outros", "longa": "Outros", "secao": "Outros", "ordem": [4]}


def _agrupar(itens: list[dict]) -> list[dict]:
    """Preenche it["grupo"]: a obra (filme/série) e a parte (temporada/episódio) de cada torrent.

    Devolve o resumo de cada obra (título, ano, títulos alternativos, código IMDb quando
    alguma fonte informa), da mais popular para a menos, para buscar gênero e
    classificação indicativa (metadados.py)."""
    analises = [_analisar(it["nome"], it["categoria"]) for it in itens]

    # "[Grupo] One Piece 1180": se a obra "One Piece" existe, o número final é o episódio
    series = {a["chave"] for a in analises if a["serie"]}
    for a in analises:
        m = re.fullmatch(r"(.*\D)\s+0*(\d{1,4})", a["titulo"]) if a["tipo"] == "outro" else None
        if m and _chave(m.group(1)) in series and not (1920 <= int(m.group(2)) <= 2039):
            a.update(chave=_chave(m.group(1)), tipo="episodio", e1=int(m.group(2)), titulo=m.group(1).strip())

    def chave_obra(a, chave=None):
        chave = chave or a["chave"]
        return f"s|{chave}" if a["serie"] else f"f|{chave}|{a['ano'] or ''}"

    obras = [chave_obra(a) for a in analises]
    # filme sem ano no nome entra no grupo do mesmo título se só existir um ano possível
    com_ano: dict[str, set] = {}
    for a, k in zip(analises, obras):
        if not a["serie"] and a["ano"]:
            com_ano.setdefault(a["chave"], set()).add(k)
    for i, a in enumerate(analises):
        if not a["serie"] and not a["ano"] and len(com_ano.get(a["chave"], ())) == 1:
            obras[i] = next(iter(com_ano[a["chave"]]))

    # títulos alternativos ligam obras: union-find
    pai = {k: k for k in obras}

    def raiz(k):
        while pai[k] != k:
            pai[k] = pai[pai[k]]
            k = pai[k]
        return k

    for a, k in zip(analises, obras):
        for apelido in a["apelidos"]:
            k2 = chave_obra(a, apelido)
            if k2 in pai and raiz(k2) != raiz(k):
                pai[raiz(k2)] = raiz(k)

    # nome exibido: o do torrent com mais seeds, preferindo sem ideogramas e com grafia normal
    melhor: dict[str, tuple] = {}
    for it, a, k in zip(itens, analises, obras):
        r = raiz(k)
        t = a["titulo"]
        nota = (not RE_CJK.search(t), t != t.upper() and t != t.lower(), it["seeds"])
        if r not in melhor or nota > melhor[r][0]:
            melhor[r] = (nota, a)
    resumo: dict[str, dict] = {}
    for it, a, k in zip(itens, analises, obras):
        r = raiz(k)
        titulo = melhor[r][1]["titulo"]
        if titulo == titulo.upper() or titulo == titulo.lower():
            titulo = string.capwords(titulo)
        ano = r.split("|")[2] if r.startswith("f|") else ""
        o = resumo.get(r)
        if o is None:
            o = resumo[r] = {"id": r, "titulo": titulo, "ano": int(ano) if ano else None, "serie": a["serie"],
                             "seeds": 0, "_titulos": {}, "_anos": {}, "_imdb": {}, "_anime": 0, "_n": 0}
        o["seeds"] = max(o["seeds"], it["seeds"])
        o["_n"] += 1
        o["_anime"] += it["categoria"] == "anime"
        o["_titulos"].setdefault(a["chave"], a["titulo"])
        if a["ano"]:
            o["_anos"][a["ano"]] = o["_anos"].get(a["ano"], 0) + 1
        if it.get("_imdb"):
            o["_imdb"][it["_imdb"]] = o["_imdb"].get(it["_imdb"], 0) + 1
        if ano:
            titulo += f" ({ano})"
        p = _parte(a) if a["serie"] else {"id": "", "rotulo": titulo, "longa": titulo, "secao": None, "ordem": [0]}
        it["grupo"] = {"obra_id": r, "obra": titulo, "serie": a["serie"], "parte_id": p["id"],
                       "parte": p["rotulo"], "parte_longa": p["longa"], "secao": p["secao"], "ordem": p["ordem"]}

    mais_comum = (lambda d: max(d, key=d.get) if d else None)
    for o in resumo.values():
        principal = _chave(o["titulo"])
        o["apelidos"] = [t for ch, t in o.pop("_titulos").items() if ch != principal and _legivel(t)][:3]
        anos = o.pop("_anos")
        if o["serie"]:   # ano de estreia, quando o nome traz ("Breaking Bad (2008) S01")
            o["ano"] = mais_comum(anos)
        o["imdb"] = mais_comum(o.pop("_imdb")) or ""
        o["anime"] = o.pop("_anime") * 2 > o.pop("_n")
    return sorted(resumo.values(), key=lambda o: -o["seeds"])


# --------------------------------------------------------------------------- #
# Fontes — cada uma devolve uma lista de itens, ou None se não se aplica à categoria
# --------------------------------------------------------------------------- #
KNABEN_CATS = {"filme": [3000000], "serie": [2000000], "anime": [6000000], "musica": [1000000],
               "programa": [4000000, 8000000], "jogo": [4001000, 7000000], "livro": [9000000]}


def _categoria_knaben(texto: str) -> str | None:
    t = (texto or "").lower()
    if t.startswith(("pc / games", "games", "console")):
        return "jogo"
    for prefixo, cat in (("movies", "filme"), ("tv", "serie"), ("anime", "anime"), ("audio", "musica"),
                         ("music", "musica"), ("pc", "programa"), ("mobile", "programa"),
                         ("books", "livro"), ("xxx", "adulto")):
        if t.startswith(prefixo):
            return cat
    return "outro" if t else None


def fonte_knaben(termo: str, categoria: str):
    corpo = {"search_type": "100%", "search_field": "title", "query": termo,
             "order_by": "seeders", "order_direction": "desc", "size": 150,
             "hide_unsafe": True, "hide_xxx": True}
    if categoria in KNABEN_CATS:
        corpo["categories"] = KNABEN_CATS[categoria]
    d = _json("https://api.knaben.org/v1", corpo)
    itens = []
    for h in d.get("hits") or []:
        magnet = h.get("magnetUrl")
        ih = _hash(h.get("hash")) or _hash_do_magnet(magnet)
        if not ih or not h.get("title"):
            continue
        itens.append(_item(
            ih=ih, nome=h["title"], tamanho=h.get("bytes"),
            seeds=max(_int(h.get("seeders")), _int(h.get("liveSeeders"))),
            peers=max(_int(h.get("peers")), _int(h.get("livePeers"))),
            data=_data_iso(h.get("date")), categoria=_categoria_knaben(h.get("category")),
            origem=h.get("tracker") or "Knaben", via="Knaben",
            trackers=_trackers_do_magnet(magnet), pagina=h.get("details") or ""))
    return itens


def fonte_torrents_csv(termo: str, categoria: str):
    d = _json("https://torrents-csv.com/service/search?" + urllib.parse.urlencode({"q": termo, "size": 100}))
    itens = []
    for t in d.get("torrents") or []:
        ih = _hash(t.get("infohash"))
        if ih and t.get("name"):
            itens.append(_item(ih=ih, nome=t["name"], tamanho=t.get("size_bytes"), seeds=t.get("seeders"),
                               peers=t.get("leechers"), data=t.get("created_unix"),
                               origem="torrents-csv", via="torrents-csv"))
    return itens


NYAA_CATS = {"tudo": "0_0", "anime": "1_0", "musica": "2_0", "livro": "3_0"}
NYAA_NS = {"nyaa": "https://nyaa.si/xmlns/nyaa"}


def _categoria_nyaa(texto: str) -> str:
    t = (texto or "").lower()
    for prefixo, cat in (("anime", "anime"), ("audio", "musica"), ("literature", "livro"),
                         ("software", "programa"), ("live action", "outro")):
        if t.startswith(prefixo):
            return cat
    return "outro"


def fonte_nyaa(termo: str, categoria: str):
    if categoria not in NYAA_CATS:
        return None
    url = "https://nyaa.si/?" + urllib.parse.urlencode(
        {"page": "rss", "q": termo, "c": NYAA_CATS[categoria], "f": 0, "s": "seeders", "o": "desc"})
    raiz = ET.fromstring(_get(url))
    itens = []
    for it in raiz.iter("item"):
        ih = _hash(it.findtext("nyaa:infoHash", namespaces=NYAA_NS))
        nome = it.findtext("title") or ""
        if not ih or not nome:
            continue
        try:
            data = int(parsedate_to_datetime(it.findtext("pubDate") or "").timestamp())
        except Exception:
            data = 0
        itens.append(_item(
            ih=ih, nome=nome, tamanho=_tamanho_texto(it.findtext("nyaa:size", namespaces=NYAA_NS)),
            seeds=it.findtext("nyaa:seeders", namespaces=NYAA_NS),
            peers=it.findtext("nyaa:leechers", namespaces=NYAA_NS), data=data,
            categoria=_categoria_nyaa(it.findtext("nyaa:category", namespaces=NYAA_NS)),
            origem="Nyaa.si", via="Nyaa", pagina=it.findtext("guid") or ""))
    return itens


# o YTS troca de domínio de tempos em tempos: tenta na ordem
YTS_URLS = ["https://movies-api.accel.li/api/v2/list_movies.json",
            "https://yts.lt/api/v2/list_movies.json",
            "https://yts.mx/api/v2/list_movies.json"]


def fonte_yts(termo: str, categoria: str):
    if categoria not in ("tudo", "filme"):
        return None
    q = urllib.parse.urlencode({"query_term": termo, "limit": 30, "sort_by": "download_count"})
    d, erro = None, None
    for base in YTS_URLS:
        try:
            d = _json(f"{base}?{q}")
            break
        except Exception as e:  # noqa: BLE001
            erro = e
    if d is None:
        raise erro
    itens = []
    for m in (d.get("data") or {}).get("movies") or []:
        titulo = m.get("title_long") or m.get("title") or ""
        for t in m.get("torrents") or []:
            ih = _hash(t.get("hash"))
            if not ih or not titulo:
                continue
            tipo = {"bluray": "BluRay", "web": "WEBRip"}.get(str(t.get("type", "")).lower(), t.get("type") or "")
            partes = [t.get("quality"), tipo, t.get("video_codec")]
            nome = titulo + "".join(f" [{p}]" for p in partes if p) + " [YTS]"
            itens.append(_item(ih=ih, nome=nome, tamanho=t.get("size_bytes"), seeds=t.get("seeds"),
                               peers=t.get("peers"), data=t.get("date_uploaded_unix"), categoria="filme",
                               origem="YTS", via="YTS", pagina=m.get("url") or "", imdb=m.get("imdb_code")))
    return itens


# ordem de prioridade ao juntar duplicados (o nome original da primeira fonte é mantido)
FONTES = [("Knaben", fonte_knaben), ("torrents-csv", fonte_torrents_csv),
          ("Nyaa", fonte_nyaa), ("YTS", fonte_yts)]


# --------------------------------------------------------------------------- #
# Busca
# --------------------------------------------------------------------------- #
_cache: dict = {}
_cache_lock = Lock()


def _rodar(fn, termo, categoria):
    t0 = time.time()
    itens = fn(termo, categoria)
    return itens, int((time.time() - t0) * 1000)


def _unir(listas: list[list[dict]]) -> list[dict]:
    por_hash: dict[str, dict] = {}
    for lista in listas:
        for it in lista:
            atual = por_hash.get(it["hash"])
            if atual is None:
                por_hash[it["hash"]] = it
                continue
            atual["seeds"] = max(atual["seeds"], it["seeds"])
            atual["peers"] = max(atual["peers"], it["peers"])
            for campo in ("tamanho", "data", "pagina", "qualidade"):
                atual[campo] = atual[campo] or it[campo]
            if atual["categoria"] == "outro" and it["categoria"] != "outro":
                atual["categoria"] = it["categoria"]
            if it["audios"] and (not atual["audios"] or atual["audios_provaveis"] and not it["audios_provaveis"]):
                atual["audios"], atual["audios_provaveis"] = it["audios"], it["audios_provaveis"]
            atual["fontes"] += [f for f in it["fontes"] if f not in atual["fontes"]]
            atual["_via"] |= it["_via"]
            atual["_trackers"] += [t for t in it["_trackers"] if t not in atual["_trackers"]]
            atual["_adulto"] = atual["_adulto"] or it["_adulto"]
            atual["_imdb"] = atual["_imdb"] or it["_imdb"]
    return list(por_hash.values())


def buscar(termo: str, categoria: str = "tudo") -> dict:
    termo = " ".join(str(termo or "").split())[:200]
    if len(termo) < 2:
        raise ValueError("digite pelo menos 2 letras para buscar")
    if categoria not in CATEGORIAS:
        categoria = "tudo"

    chave = (_norm(termo), categoria)
    with _cache_lock:
        c = _cache.get(chave)
        if c and time.time() - c[0] < CACHE_TTL:
            return c[1]

    inicio = time.time()
    pool = ThreadPoolExecutor(max_workers=len(FONTES), thread_name_prefix="busca")
    futuros = [(nome, pool.submit(_rodar, fn, termo, categoria)) for nome, fn in FONTES]
    wait([f for _, f in futuros], timeout=PRAZO_TOTAL)
    pool.shutdown(wait=False, cancel_futures=True)

    listas, status = [], []
    for nome, fut in futuros:
        if not fut.done():
            status.append({"nome": nome, "erro": "tempo esgotado"})
        elif fut.exception() is not None:
            status.append({"nome": nome, "erro": _msg_erro(fut.exception())})
        else:
            itens, ms = fut.result()
            if itens is None:
                status.append({"nome": nome, "ignorada": True})
            else:
                listas.append(itens)
                status.append({"nome": nome, "ms": ms, "qtd": 0})

    itens = [it for it in _unir(listas) if not it["_adulto"]]
    if categoria != "tudo":
        itens = [it for it in itens if it["categoria"] == categoria]

    tokens = _tokens_busca(termo)
    for it in itens:
        it["_rel"] = _relevancia(tokens, it["nome"])
    completos = [it for it in itens if it["_rel"] >= 1]
    itens = completos or [it for it in itens if it["_rel"] >= 0.5]

    itens.sort(key=lambda it: (it["seeds"], it["peers"], it["data"]), reverse=True)
    itens = itens[:MAX_RESULTADOS]
    obras = _agrupar(itens)

    contagem: dict[str, int] = {}
    for it in itens:
        for via in it["_via"]:
            contagem[via] = contagem.get(via, 0) + 1
        it["magnet"] = montar_magnet(it["hash"], it["nome"], it["_trackers"])
        for k in [k for k in it if k.startswith("_")]:
            del it[k]
    for s in status:
        if "qtd" in s:
            s["qtd"] = contagem.get(s["nome"], 0)

    resultado = {
        "termo": termo,
        "categoria": categoria,
        "resultados": itens,
        "obras": obras,
        "fontes": status,
        "parcial": not all("ms" in s or s.get("ignorada") for s in status),
        "falhou": not any("ms" in s for s in status),
        "segundos": round(time.time() - inicio, 1),
    }
    if not resultado["falhou"]:
        with _cache_lock:
            if len(_cache) > 40:
                _cache.clear()
            _cache[chave] = (time.time(), resultado)
    return resultado


# --------------------------------------------------------------------------- #
# Teste pela linha de comando
# --------------------------------------------------------------------------- #
def _main():
    if len(sys.argv) < 2:
        print(__doc__)
        return
    r = buscar(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "tudo")
    for s in r["fontes"]:
        estado = "não se aplica" if s.get("ignorada") else s.get("erro") or f"{s['qtd']} resultados em {s['ms']} ms"
        print(f"  {s['nome']:<13} {estado}")
    print(f"{len(r['resultados'])} resultados em {r['segundos']} s\n")
    for it in r["resultados"][:25]:
        tags = " ".join([it["qualidade"], *it["extras"], *it["idiomas"], "SUSPEITO" if it["suspeito"] else ""]).strip()
        g = it["grupo"]
        grupo = g["obra"] + (f" / {g['parte_longa']}" if g["serie"] else "")
        print(f"{it['seeds']:>6} {it['peers']:>5} {it['tamanho'] / 2**30:6.2f} GB  {it['categoria']:<8} "
              f"{it['nome'][:70]:<70} [{tags}] {', '.join(it['fontes'])}  -> {grupo}")


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    _main()
