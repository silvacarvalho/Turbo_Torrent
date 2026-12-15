"""
Servidor de streaming do TurboTorrent.

Rotas (todas exigem o token aleatório da sessão e escutam só em 127.0.0.1):
  /m/<token>/<id>/<i>        bytes do arquivo, com suporte a Range (reprodução direta)
  /t/<token>/<id>/<i>?ss=&a= conversão em tempo real via FFmpeg: vídeo copiado sem
                             perdas + áudio convertido para AAC (ex.: E-AC3/DTS 5.1)
                             (vídeo HEVC/MPEG-4/10 bits etc. é recodificado para H.264,
                             na GPU se houver — o mesmo que o VLC faz para tocar tudo)
  /s/<token>/<id>/<i>        legenda .srt/.vtt externa convertida para WebVTT
  /e/<token>/<id>/<i>?s=     legenda embutida (MKV/MP4) extraída para WebVTT

Para torrents incompletos, os trechos pedidos são baixados com prioridade máxima
(set_piece_deadline) — dá para assistir enquanto baixa e pular para qualquer ponto.
"""

import json
import os
import re
import secrets
import select
import shutil
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

VIDEO = {".mp4", ".m4v", ".webm", ".mkv", ".mov", ".ogv", ".avi", ".wmv", ".ts", ".m2ts", ".flv", ".mpg", ".mpeg", ".3gp"}
AUDIO = {".mp3", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".flac", ".wav", ".wma", ".ac3", ".dts", ".mka"}
LEGENDA = {".srt", ".vtt"}
MIME = {
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/mp4", ".webm": "video/webm",
    ".mkv": "video/x-matroska", ".ogv": "video/ogg", ".avi": "video/x-msvideo", ".ts": "video/mp2t",
    ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac", ".ogg": "audio/ogg", ".oga": "audio/ogg",
    ".opus": "audio/ogg", ".flac": "audio/flac", ".wav": "audio/wav",
}
# o que o player interno (Chromium/WebView2) decodifica nativamente
VIDEO_OK = {"h264", "vp8", "vp9", "av1"}
AUDIO_OK = {"aac", "mp3", "opus", "vorbis", "flac", "pcm_s16le", "pcm_s24le", "pcm_f32le"}
AUDIO_COPIA_MP4 = {"aac", "mp3"}  # podem ir para o MP4 convertido sem reconverter
LEGENDA_TEXTO = {"subrip", "ass", "ssa", "webvtt", "mov_text", "text"}
CONTAINER_OK = ("mp4", "mov", "matroska", "webm", "mp3", "ogg", "flac", "wav")

# codificadores H.264 por hardware, em ordem de preferência (o primeiro que funcionar é usado)
CODIF_HW = ("h264_nvenc", "h264_amf", "h264_qsv")

# LUTs 3D de HDR → SDR (geradas na 1ª vez). O FFmpeg roda com cwd nesta pasta e recebe só o nome
# do arquivo: caminho absoluto do Windows ("C:") quebraria a sintaxe de filtros.
PASTA_LUT = Path(__file__).resolve().parent / ".estado" / "lut"
LUT_HDR = {"pq": "hdr_pq_v1.cube", "hlg": "hdr_hlg_v1.cube"}


def gerar_luts():
    """Gera as LUTs PQ/HLG (BT.2020) → SDR BT.709, com a curva Hable (a mesma do filtro tonemap)."""
    import math
    PASTA_LUT.mkdir(parents=True, exist_ok=True)
    pico, n = 1000.0, 33  # brilho de pico de masterização típico (nits); 1,0 linear = 100 nits

    def pq(e):
        m1, m2, c1, c2, c3 = 2610 / 16384, 2523 / 32, 3424 / 4096, 2413 / 128, 2392 / 128
        p = e ** (1 / m2)
        return (max(p - c1, 0) / (c2 - c3 * p)) ** (1 / m1) * 10000  # nits

    def hlg(e):
        a = 0.17883277
        b, c = 1 - 4 * a, 0.5 - a * math.log(4 * a)
        return e * e / 3 if e <= 0.5 else (math.exp((e - c) / a) + b) / 12  # luz de cena 0..1

    def hable(x):
        A, B, C, D, E, F = 0.15, 0.5, 0.1, 0.2, 0.02, 0.3
        return (x * (A * x + C * B) + D * E) / (x * (A * x + B) + D * F) - E / F

    def oetf709(v):
        return 4.5 * v if v < 0.018 else 1.099 * v ** 0.45 - 0.099

    M = ((1.6605, -0.5876, -0.0728), (-0.1246, 1.1329, -0.0083), (-0.0182, -0.1006, 1.1187))
    escala = hable(pico / 100)
    for nome, arq in LUT_HDR.items():
        destino = PASTA_LUT / arq
        if destino.is_file():
            continue
        linhas = [f"LUT_3D_SIZE {n}"]
        for bi in range(n):
            for gi in range(n):
                for ri in range(n):
                    rgb = [ri / (n - 1), gi / (n - 1), bi / (n - 1)]
                    if nome == "pq":
                        lin = [pq(v) / 100 for v in rgb]
                    else:  # HLG: OOTF de sistema (gama 1,2 num monitor de 1000 nits)
                        cena = [hlg(v) for v in rgb]
                        ys = 0.2627 * cena[0] + 0.6780 * cena[1] + 0.0593 * cena[2]
                        lin = [pico / 100 * (ys ** 0.2 if ys > 0 else 0) * v for v in cena]
                    lin = [max(0.0, sum(M[i][j] * lin[j] for j in range(3))) for i in range(3)]
                    sinal = max(lin)
                    if sinal > 0:
                        fator = hable(sinal) / escala / sinal  # mantém a proporção entre canais (sem desaturar)
                        lin = [v * fator for v in lin]
                    linhas.append(" ".join(f"{oetf709(min(1.0, v)):.6f}" for v in lin))
        tmp = destino.with_suffix(".tmp")
        tmp.write_text("\n".join(linhas) + "\n", encoding="ascii")
        tmp.replace(destino)


BLOCO = 256 * 1024
ESPERA_MAX = 300
SEM_JANELA = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW: não pisca console


def tipo_midia(caminho: str) -> str:
    ext = Path(caminho).suffix.lower()
    return "video" if ext in VIDEO else "audio" if ext in AUDIO else "legenda" if ext in LEGENDA else ""


def srt_para_vtt(texto: str) -> str:
    texto = texto.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if texto.startswith("WEBVTT"):
        return texto
    texto = re.sub(r"(\d{1,2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", texto)
    return "WEBVTT\n\n" + texto


def decodificar(dados: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return dados.decode(enc)
        except UnicodeDecodeError:
            continue
    return dados.decode("utf-8", "replace")


def achar_programa(nome: str) -> str | None:
    """Procura ffmpeg/ffprobe no PATH e nos locais comuns do Windows (winget, C:\\ffmpeg)."""
    p = shutil.which(nome)
    if p:
        return p
    exe = f"{nome}.exe"
    winget = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet"
    candidatos = [winget / "Links" / exe, Path("C:/ffmpeg/bin") / exe,
                  Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "ffmpeg" / "bin" / exe]
    for c in candidatos:
        if c.is_file():
            return str(c)
    if (winget / "Packages").is_dir():
        for c in (winget / "Packages").glob(f"*FFmpeg*/**/bin/{exe}"):
            return str(c)
    return None


# --------------------------------------------------------------------------- #
# Fontes: de onde vêm os bytes (torrent em andamento ou arquivo local)
# --------------------------------------------------------------------------- #
class FonteLocal:
    def __init__(self, caminho: Path):
        self.caminho = Path(caminho)
        self.tamanho = self.caminho.stat().st_size

    def completo(self) -> bool:
        return True

    def garantir(self, ini, fim, cancelado) -> bool:
        return True


class FonteTorrent:
    def __init__(self, h, indice: int):
        ti = h.torrent_file()
        if ti is None:
            raise ValueError("metadados ainda não recebidos")
        fs = ti.files()
        if not 0 <= indice < fs.num_files():
            raise ValueError("arquivo inválido")
        self.h, self.ti = h, ti
        self.offset = fs.file_offset(indice)
        self.tamanho = fs.file_size(indice)
        self.caminho = Path(h.status().save_path) / fs.file_path(indice)

    def completo(self) -> bool:
        if self.tamanho == 0:
            return True
        pl = self.ti.piece_length()
        p0, p1 = self.offset // pl, (self.offset + self.tamanho - 1) // pl
        return all(self.h.have_piece(p) for p in range(p0, p1 + 1))

    def garantir(self, ini: int, fim: int, cancelado) -> bool:
        """Garante que os bytes [ini, fim) do arquivo estejam baixados."""
        h, ti = self.h, self.ti
        pl, n = ti.piece_length(), ti.num_pieces()
        a, b = self.offset + ini, self.offset + fim
        p0, p1 = a // pl, min((b - 1) // pl, n - 1)
        adiante = max(4, (12 * 1024 * 1024) // pl)  # pré-busca ~12 MB à frente

        falta = [p for p in range(p0, p1 + 1) if not h.have_piece(p)]
        if falta:
            limite = time.time() + ESPERA_MAX
            ultimo_prazo = 0.0
            while falta:
                if time.time() - ultimo_prazo > 2:
                    for k, p in enumerate(falta):
                        h.set_piece_deadline(p, k * 40)
                    ultimo_prazo = time.time()
                if cancelado() or time.time() > limite:
                    for p in falta:
                        h.reset_piece_deadline(p)
                    return False
                time.sleep(0.08)
                falta = [p for p in falta if not h.have_piece(p)]

        for k, p in enumerate(range(p1 + 1, min(p1 + 1 + adiante, n))):
            if not h.have_piece(p):
                h.set_piece_deadline(p, 800 + k * 150)
        return True


# --------------------------------------------------------------------------- #
class Streamer:
    def __init__(self, resolver):
        """resolver(id, indice) -> FonteLocal | FonteTorrent (levanta exceção se não existir)."""
        self._fonte = resolver
        self.token = secrets.token_urlsafe(18)
        self.ffmpeg = achar_programa("ffmpeg")
        self.ffprobe = achar_programa("ffprobe")
        self._analises: dict = {}
        self._cortes: dict = {}
        self._legendas_cache: dict = {}
        self._locks: dict = {}
        self._procs: set = set()
        self._codif = None
        self._codif_pronto = threading.Event()
        if self.ffmpeg:
            threading.Thread(target=self._detectar_codificador, daemon=True).start()
        else:
            self._codif_pronto.set()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), self._criar_handler())
        self.srv.daemon_threads = True
        self.porta = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def url(self, ident: str, indice: int, tipo: str = "m") -> str:
        return f"http://127.0.0.1:{self.porta}/{tipo}/{self.token}/{ident}/{indice}"

    def encerrar(self):
        for p in list(self._procs):
            try:
                p.kill()
            except Exception:
                pass
        try:
            self.srv.shutdown()
        except Exception:
            pass

    def _lock(self, chave):
        return self._locks.setdefault(chave, threading.Lock())

    def _entrada(self, ident: str, indice: int) -> str:
        """Arquivo completo: lê direto do disco (seek rápido). Incompleto: via HTTP (espera peças)."""
        f = self._fonte(ident, indice)
        return str(f.caminho) if f.completo() else self.url(ident, indice)

    def _rodar(self, cmd, timeout):
        return subprocess.run(cmd, capture_output=True, timeout=timeout, creationflags=SEM_JANELA,
                              stdin=subprocess.DEVNULL)

    # ------------------------------------------------------------------ #
    # Recodificação de vídeo (HEVC, MPEG-4, 10 bits... → H.264)
    # ------------------------------------------------------------------ #
    def _detectar_codificador(self):
        """Testa os codificadores de GPU uma vez (em segundo plano, ao abrir o app) e gera as LUTs HDR."""
        try:
            try:
                gerar_luts()
            except Exception:  # noqa: BLE001
                pass
            for nome in CODIF_HW:
                cmd = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-f", "lavfi",
                       "-i", "color=c=black:s=1280x720:r=24", "-frames:v", "3",
                       "-vf", "format=nv12" if nome == "h264_qsv" else "format=yuv420p",
                       "-c:v", nome, "-f", "null", "-"]
                try:
                    if self._rodar(cmd, 20).returncode == 0:
                        self._codif = nome
                        return
                except subprocess.TimeoutExpired:
                    pass
            self._codif = "libx264"
        finally:
            self._codif_pronto.set()

    def codificador(self) -> str:
        self._codif_pronto.wait(60)
        return self._codif or "libx264"

    def _args_recodificar(self, video: dict) -> list:
        """Argumentos do FFmpeg para gerar H.264 8 bits que o player interno toca."""
        cod = self.codificador()
        hw = cod != "libx264"
        forte = (os.cpu_count() or 2) >= 8
        hdr = video.get("hdr")
        if hdr and not (PASTA_LUT / LUT_HDR[hdr]).is_file():
            hdr = ""  # sem LUT (falha ao gravar?): toca mesmo assim, só com cores menos fiéis
        # limita a resolução para garantir tempo real (4K HEVC em CPU modesta não dá conta).
        # O tone-mapping HDR roda sempre na CPU, então pesa mais.
        if hdr:
            altura_max = 1080 if hw or forte else 540
        else:
            altura_max = 2160 if hw else (1080 if forte else 720)
        if hdr:
            # HDR (PQ/HLG) → SDR, senão as cores ficam lavadas. LUT 3D pré-calculada: ~5× mais
            # rápida que zscale+tonemap e com o mesmo resultado (curva Hable).
            filtros = [f"scale=-2:'min({altura_max},ih)':in_color_matrix=bt2020", "format=gbrp10le",
                       f"lut3d=file={LUT_HDR[hdr]}:interp=tetrahedral",
                       "scale=out_color_matrix=bt709:out_range=tv"]
        else:
            filtros = [f"scale=-2:'min({altura_max},ih)'"]
        filtros.append("format=nv12" if cod == "h264_qsv" else "format=yuv420p")
        args = ["-vf", ",".join(filtros), "-c:v", cod, "-bf", "0", "-g", "48"]
        if cod == "libx264":
            args += ["-preset", "ultrafast", "-tune", "zerolatency", "-crf", "21", "-profile:v", "high"]
        elif cod == "h264_nvenc":
            args += ["-preset", "p4", "-tune", "ll", "-rc", "vbr", "-cq", "21", "-b:v", "0", "-maxrate", "20M"]
        elif cod == "h264_amf":
            args += ["-usage", "lowlatency", "-quality", "balanced", "-rc", "vbr_peak", "-b:v", "8M",
                     "-maxrate", "20M"]
        else:  # qsv
            args += ["-preset", "faster", "-global_quality", "22", "-look_ahead", "0"]
        return args

    def descricao_recodificacao(self) -> str:
        cod = self.codificador()
        return {"h264_nvenc": "GPU NVIDIA", "h264_amf": "GPU AMD", "h264_qsv": "GPU Intel"}.get(cod, "CPU")

    # ------------------------------------------------------------------ #
    # Análise com ffprobe
    # ------------------------------------------------------------------ #
    def analisar(self, ident: str, indice: int) -> dict:
        chave = (ident, indice)
        if chave in self._analises:
            return self._analises[chave]
        fonte = self._fonte(ident, indice)
        ext = fonte.caminho.suffix.lower()
        if not self.ffprobe:
            r = {"ffmpeg": False, "duracao": 0, "audios": [], "legendas": [], "video": None,
                 "modo": "direto" if ext in (".mp4", ".m4v", ".webm", ".mkv", ".mov", ".mp3", ".m4a", ".ogg",
                                              ".oga", ".opus", ".flac", ".wav", ".aac") else "incompativel",
                 "motivo": "FFmpeg não encontrado — instale com:  winget install Gyan.FFmpeg"}
            return r
        with self._lock(("probe",) + chave):
            if chave in self._analises:
                return self._analises[chave]
            cmd = [self.ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams",
                   self._entrada(ident, indice)]
            p = self._rodar(cmd, 120)
            if p.returncode != 0:
                raise ValueError("não foi possível analisar o arquivo: " + p.stderr.decode("utf-8", "replace")[-200:])
            dados = json.loads(p.stdout or b"{}")
            r = self._decidir(dados, ext)
            r["ffmpeg"] = bool(self.ffmpeg)
            v = r.get("video")
            if v and v.get("recodificar"):
                if self.ffmpeg:
                    # como o VLC: decodifica o formato que o player não suporta e entrega H.264
                    r["modo"], r["motivo"] = "converter", ""
                    r["recodificar_em"] = self.descricao_recodificacao()
                else:
                    r["motivo"] += " Instale o FFmpeg para converter:  winget install Gyan.FFmpeg"
            self._analises[chave] = r
            return r

    @staticmethod
    def _decidir(dados: dict, ext: str) -> dict:
        fmt = dados.get("format", {})
        streams = dados.get("streams", [])
        try:
            duracao = float(fmt.get("duration") or 0)
        except ValueError:
            duracao = 0
        video = None
        audios, legendas = [], []
        for s in streams:
            tags = s.get("tags", {}) or {}
            tipo = s.get("codec_type")
            if tipo == "video" and not (s.get("disposition", {}) or {}).get("attached_pic") and video is None:
                video = {"idx": s["index"], "codec": s.get("codec_name", "?"), "pix_fmt": s.get("pix_fmt", ""),
                         "largura": s.get("width"), "altura": s.get("height"),
                         "hdr": {"smpte2084": "pq", "arib-std-b67": "hlg"}.get(s.get("color_transfer"), "")}
            elif tipo == "audio":
                audios.append({"idx": s["index"], "codec": s.get("codec_name", "?"), "canais": s.get("channels", 2),
                               "idioma": tags.get("language", ""), "titulo": tags.get("title", ""),
                               "ok": s.get("codec_name") in AUDIO_OK})
            elif tipo == "subtitle" and s.get("codec_name") in LEGENDA_TEXTO:
                legendas.append({"idx": s["index"], "codec": s.get("codec_name"), "idioma": tags.get("language", ""),
                                 "titulo": tags.get("title", ""),
                                 "forcada": bool((s.get("disposition", {}) or {}).get("forced"))})

        # faixa de áudio padrão: português, se houver; senão a primeira
        padrao = None
        for a in audios:
            if a["idioma"].lower() in ("por", "pt", "pt-br", "pob") or re.search(r"portug|brasil|pt-?br", a["titulo"], re.I):
                padrao = a["idx"]
                break
        if padrao is None and audios:
            padrao = audios[0]["idx"]

        container_ok = any(c in fmt.get("format_name", "") for c in CONTAINER_OK)
        motivo = ""
        if video:
            # H.264 de 10 bits ou 4:2:2/4:4:4 também não toca no Chromium
            fora_420 = video["codec"] == "h264" and video["pix_fmt"] not in ("yuv420p", "yuvj420p", "")
            video["recodificar"] = video["codec"] not in VIDEO_OK or fora_420
        if video and video["recodificar"]:
            modo = "incompativel"  # analisar() troca para "converter" se houver FFmpeg
            motivo = f"O vídeo está em {video['codec'].upper()}, que o player interno não decodifica."
        elif not video and not audios:
            modo, motivo = "incompativel", "Nenhuma faixa de vídeo ou áudio reconhecida."
        else:
            a_padrao = next((a for a in audios if a["idx"] == padrao), None)
            precisa = (a_padrao and not a_padrao["ok"]) or not container_ok or (audios and padrao != audios[0]["idx"])
            modo = "converter" if precisa else "direto"
        return {"duracao": duracao, "video": video, "audios": audios, "legendas": legendas,
                "padrao_audio": padrao, "modo": modo, "motivo": motivo,
                "formato": fmt.get("format_long_name", "")}

    def ponto_de_corte(self, ident: str, indice: int, t: float) -> float:
        """Onde o FFmpeg REALMENTE começa ao pular para t.

        O vídeo é copiado sem recodificar, então só pode começar num keyframe — e a busca
        do FFmpeg usa o índice do arquivo (no MKV, os "Cues"), que pode ter pontos a cada
        vários segundos. Perguntamos ao ffprobe onde essa mesma busca cai (primeiro pacote
        de vídeo após buscar t); a conversão começa exatamente ali, com áudio e vídeo juntos.
        """
        if t <= 0.5 or not self.ffmpeg:
            return 0.0
        return self._corte(ident, indice, t)[0]

    def _corte(self, ident: str, indice: int, t: float) -> tuple[float, float]:
        """(início real, atraso do vídeo) ao buscar t, medidos pelo próprio FFmpeg.

        - início real: pts do primeiro quadro que a busca devolve (no MKV, o ponto do índice ≤ t)
        - atraso do vídeo: pts − dts do primeiro quadro (vídeos com quadros B). O MP4 gerado não
          leva "edit list", então o player desenharia a imagem esse tanto depois do som; o áudio
          é atrasado na mesma medida para compensar.
        """
        chave = (ident, indice, round(t, 3))
        if chave in self._cortes:
            return self._cortes[chave]
        a = self.analisar(ident, indice)
        if not a.get("video") or a["video"].get("recodificar"):
            # sem vídeo, ou vídeo recodificado: a busca é exata e o H.264 gerado não tem quadros B
            return (t if t > 0.5 else 0.0, 0.0)
        busca = ["-noaccurate_seek", "-ss", f"{t:.3f}"] if t > 0.5 else []
        cmd = [self.ffmpeg, "-v", "error", "-nostdin", *busca, "-i", self._entrada(ident, indice), "-copyts",
               "-map", f"0:{a['video']['idx']}", "-c", "copy", "-frames:v", "1", "-f", "framecrc", "-"]
        r = (t if t > 0.5 else 0.0, 0.0)
        try:
            saida = self._rodar(cmd, 60).stdout.decode("utf-8", "ignore").splitlines()
            tb = next(l for l in saida if l.startswith("#tb 0:")).split(":")[1].strip()
            num, den = (int(x) for x in tb.split("/"))
            campos = [c.strip() for c in next(l for l in saida if l and not l.startswith("#")).split(",")]
            dts, pts = int(campos[1]), int(campos[2])
            inicio = pts * num / den
            r = (inicio if t > 0.5 else 0.0, max(0.0, (pts - dts) * num / den))
        except (subprocess.TimeoutExpired, StopIteration, ValueError, IndexError):
            pass
        self._cortes[chave] = r
        return r

    def extrair_legenda(self, ident: str, indice: int, idx: int) -> bytes:
        chave = (ident, indice, idx)
        if chave in self._legendas_cache:
            return self._legendas_cache[chave]
        fonte = self._fonte(ident, indice)
        if not fonte.completo():
            raise ValueError("legendas embutidas ficam disponíveis quando o arquivo terminar de baixar")
        with self._lock(("leg",) + chave):
            if chave not in self._legendas_cache:
                cmd = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(fonte.caminho),
                       "-map", f"0:{idx}", "-f", "webvtt", "pipe:1"]
                p = self._rodar(cmd, 300)
                if p.returncode != 0:
                    raise ValueError("falha ao extrair legenda")
                self._legendas_cache[chave] = p.stdout
        return self._legendas_cache[chave]

    # ------------------------------------------------------------------ #
    def _criar_handler(self):
        st = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _cliente_fechou(self) -> bool:
                try:
                    r, _, _ = select.select([self.connection], [], [], 0)
                    if r:
                        return self.connection.recv(1, socket.MSG_PEEK) == b""
                except OSError:
                    return True
                return False

            def _cors(self):
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Headers", "Range")
                self.send_header("Access-Control-Expose-Headers", "Content-Range, Content-Length, Accept-Ranges")

            def _erro(self, codigo: int, msg: str = ""):
                corpo = msg.encode("utf-8")
                self.send_response(codigo)
                self._cors()
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(corpo)))
                self.end_headers()
                self.wfile.write(corpo)

            def _texto(self, corpo: bytes, tipo="text/vtt; charset=utf-8"):
                self.send_response(200)
                self.send_header("Content-Type", tipo)
                self.send_header("Content-Length", str(len(corpo)))
                self._cors()
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(corpo)

            def do_OPTIONS(self):
                self.send_response(204)
                self._cors()
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_HEAD(self):
                self._rotear()

            def do_GET(self):
                self._rotear()

            def _rotear(self):
                u = urlsplit(self.path)
                partes = u.path.strip("/").split("/")
                if len(partes) != 4 or not secrets.compare_digest(partes[1], st.token):
                    return self._erro(404)
                tipo, _, ident, idx = partes
                q = parse_qs(u.query)
                try:
                    indice = int(idx)
                    fonte = st._fonte(ident, indice)
                except Exception:
                    return self._erro(404)
                try:
                    if tipo == "m":
                        return self._bytes(fonte)
                    if tipo == "t":
                        return self._converter(ident, indice, q)
                    if tipo == "s":
                        if not fonte.garantir(0, max(fonte.tamanho, 1), self._cliente_fechou):
                            return self._erro(504)
                        return self._texto(srt_para_vtt(decodificar(fonte.caminho.read_bytes())).encode("utf-8"))
                    if tipo == "e":
                        return self._texto(st.extrair_legenda(ident, indice, int(q.get("s", ["0"])[0])))
                except (ConnectionError, BrokenPipeError):
                    return
                except Exception as e:  # noqa: BLE001
                    try:
                        return self._erro(500, str(e))
                    except Exception:
                        return
                return self._erro(404)

            # --- bytes crus com Range ------------------------------------ #
            def _bytes(self, fonte):
                tam = fonte.tamanho
                ini, fim = 0, tam - 1
                rng = self.headers.get("Range")
                if rng:
                    m = re.match(r"bytes=(\d*)-(\d*)", rng.strip())
                    if m:
                        a, b = m.groups()
                        if a:
                            ini = int(a)
                            if b:
                                fim = min(int(b), tam - 1)
                        elif b:
                            ini = max(0, tam - int(b))
                if ini >= tam:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{tam}")
                    self._cors()
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                self.send_response(206 if rng else 200)
                self.send_header("Content-Type", MIME.get(fonte.caminho.suffix.lower(), "application/octet-stream"))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(fim - ini + 1))
                if rng:
                    self.send_header("Content-Range", f"bytes {ini}-{fim}/{tam}")
                self.send_header("Cache-Control", "no-store")
                self._cors()
                self.end_headers()
                if self.command == "HEAD":
                    return

                pos, f = ini, None
                try:
                    while pos <= fim:
                        n = min(BLOCO, fim - pos + 1)
                        if not fonte.garantir(pos, pos + n, self._cliente_fechou):
                            break
                        if f is None:
                            f = open(fonte.caminho, "rb")
                        f.seek(pos)
                        dados = f.read(n)
                        if not dados:
                            break
                        self.wfile.write(dados)
                        pos += len(dados)
                except (ConnectionError, OSError):
                    pass
                finally:
                    if f:
                        f.close()
                if pos <= fim:
                    self.close_connection = True

            # --- conversão em tempo real --------------------------------- #
            def _converter(self, ident, indice, q):
                if not st.ffmpeg:
                    return self._erro(501, "FFmpeg não encontrado")
                a = st.analisar(ident, indice)
                ss = max(0.0, float(q.get("ss", ["0"])[0] or 0))
                aidx = q.get("a", [None])[0]
                audio = next((x for x in a["audios"] if str(x["idx"]) == str(aidx)), None) \
                    or next((x for x in a["audios"] if x["idx"] == a.get("padrao_audio")), None)

                video = a.get("video")
                recod = bool(video and video.get("recodificar"))
                cmd = [st.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin"]
                # ss é o tempo PEDIDO pelo player (o mesmo passado a ponto_de_corte): a busca idêntica
                # cai no mesmo ponto do índice que o player usa como relógio.
                busca = round(ss, 3) if ss > 0.5 else 0.0
                _, atraso_video = st._corte(ident, indice, busca)
                if recod:
                    # decodificação por GPU quando existir (DXVA/D3D11); cai para CPU sozinho se não
                    cmd += ["-hwaccel", "auto", "-threads", "0"]
                if busca:
                    # vídeo copiado: -noaccurate_seek faz o áudio começar no MESMO ponto do índice que o
                    # vídeo (sem isso o FFmpeg corta o áudio no tempo exato e o vídeo começa segundos antes).
                    # vídeo recodificado: busca exata, os dois começam precisamente em ss.
                    cmd += ([] if recod else ["-noaccurate_seek"]) + ["-ss", f"{busca:.3f}"]
                cmd += ["-i", st._entrada(ident, indice)]
                if video:
                    cmd += ["-map", f"0:{video['idx']}"]
                    cmd += st._args_recodificar(video) if recod else ["-c:v", "copy"]
                if audio:
                    multi = (audio.get("canais") or 2) >= 6
                    cmd += ["-map", f"0:{audio['idx']}", "-c:a", "aac", "-b:a", "384k" if multi else "192k",
                            "-ac", "6" if multi else "2"]
                    if atraso_video >= 0.005:
                        # compensa o atraso da imagem (quadros B) para som e imagem ficarem alinhados
                        cmd += ["-af", f"adelay=delays={round(atraso_video * 1000)}:all=1"]
                cmd += ["-sn", "-dn", "-max_muxing_queue_size", "4096", "-f", "mp4",
                        "-movflags", "frag_keyframe+empty_moov+default_base_moof", "-frag_duration", "1000000",
                        "pipe:1"]

                self.send_response(200)
                self.send_header("Content-Type", "video/mp4" if a.get("video") else "audio/mp4")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self._cors()
                self.end_headers()
                self.close_connection = True
                if self.command == "HEAD":
                    return

                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                        stdin=subprocess.DEVNULL, creationflags=SEM_JANELA,
                                        cwd=str(PASTA_LUT) if recod and PASTA_LUT.is_dir() else None)
                st._procs.add(proc)

                # encerra o ffmpeg se o player desconectar (ex.: usuário pulou para outro ponto)
                def vigia():
                    while proc.poll() is None:
                        if self._cliente_fechou():
                            proc.kill()
                            return
                        time.sleep(0.5)
                threading.Thread(target=vigia, daemon=True).start()
                try:
                    while True:
                        dados = proc.stdout.read1(64 * 1024) if hasattr(proc.stdout, "read1") else proc.stdout.read(64 * 1024)
                        if not dados:
                            break
                        self.wfile.write(dados)
                except (ConnectionError, OSError):
                    pass
                finally:
                    proc.kill()
                    st._procs.discard(proc)

        return Handler
