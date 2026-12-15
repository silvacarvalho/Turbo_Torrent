"""
Motor do TurboTorrent: sessão libtorrent em segundo plano, com retomada,
configurações persistentes e operações de gerenciamento usadas pela interface.
"""

import base64
import json
import os
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import libtorrent as lt

import hashlib

from stream import FonteLocal, FonteTorrent, Streamer, tipo_midia
from turbotorrent import (
    APP_DIR,
    DEFAULT_SAVE,
    carregar_trackers,
    configuracoes,
    info_hash,
)

# TURBOTORRENT_ESTADO permite usar outra pasta de estado (ex.: testes isolados)
STATE_DIR = Path(os.environ.get("TURBOTORRENT_ESTADO") or APP_DIR / ".estado" / "gui")
RESUME_DIR = STATE_DIR / "resume"
CONFIG_FILE = STATE_DIR / "config.json"
SESSION_FILE = STATE_DIR / "sessao.dat"

CONFIG_PADRAO = {
    "pasta": str(DEFAULT_SAVE),
    "limite_download": 0,   # KB/s, 0 = ilimitado
    "limite_upload": 0,     # KB/s, 0 = ilimitado
    "conexoes": 2000,
    "simultaneos": 5,
    "porta": 6881,
    "semear": True,         # continuar semeando após concluir
    "trackers_extras": True,
}

PRIORIDADES = {"pular": 0, "baixa": 1, "normal": 4, "alta": 7}


class Engine:
    def __init__(self):
        RESUME_DIR.mkdir(parents=True, exist_ok=True)
        self.config = dict(CONFIG_PADRAO)
        if CONFIG_FILE.exists():
            try:
                self.config.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
            except Exception:
                pass

        params = None
        if SESSION_FILE.exists():
            try:
                params = lt.read_session_params(SESSION_FILE.read_bytes())
            except Exception:
                params = None
        self.ses = lt.session(params) if params is not None else lt.session()
        self._aplicar_config()

        self.handles: dict[str, lt.torrent_handle] = {}
        self.ordem: list[str] = []
        self.eventos: deque = deque(maxlen=50)
        self._seq_evento = 0
        self.historico: deque = deque(maxlen=90)
        self.trackers: list[str] = []
        self._lock = threading.RLock()
        self._rodando = True
        self._removidos: set[str] = set()
        self._midia_cache: dict[str, bool] = {}
        self.locais: dict[str, Path] = {}  # vídeos do computador abertos no player
        self.stream = Streamer(self._fonte)

        threading.Thread(target=self._buscar_trackers, daemon=True).start()
        self._retomar()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    # ------------------------------------------------------------------ #
    # Configuração
    # ------------------------------------------------------------------ #
    def _aplicar_config(self):
        c = self.config
        args = SimpleNamespace(
            porta=int(c["porta"]),
            conexoes=int(c["conexoes"]),
            limite_upload=int(c["limite_upload"]),
            simultaneos=int(c["simultaneos"]),
        )
        conf = configuracoes(args)
        conf["download_rate_limit"] = int(c["limite_download"]) * 1024
        for k, v in conf.items():
            try:
                self.ses.apply_settings({k: v})
            except Exception:
                pass

    def salvar_config(self, novos: dict) -> dict:
        for k, v in novos.items():
            if k not in CONFIG_PADRAO:
                continue
            tipo = type(CONFIG_PADRAO[k])
            self.config[k] = (v in (True, "true", 1, "1")) if tipo is bool else tipo(v)
        CONFIG_FILE.write_text(json.dumps(self.config, indent=2, ensure_ascii=False), encoding="utf-8")
        self._aplicar_config()
        return self.config

    def _buscar_trackers(self):
        try:
            self.trackers = carregar_trackers()
        except Exception:
            self.trackers = []

    # ------------------------------------------------------------------ #
    # Eventos
    # ------------------------------------------------------------------ #
    def _evento(self, tipo: str, texto: str):
        self._seq_evento += 1
        self.eventos.append({"id": self._seq_evento, "tipo": tipo, "texto": texto, "hora": time.time()})

    # ------------------------------------------------------------------ #
    # Adicionar / retomar
    # ------------------------------------------------------------------ #
    def _retomar(self):
        arquivos = sorted(RESUME_DIR.glob("*.resume"), key=lambda p: p.stat().st_mtime)
        for arq in arquivos:
            try:
                atp = lt.read_resume_data(arq.read_bytes())
                self._adicionar_atp(atp)
            except Exception as e:
                self._evento("erro", f"Falha ao retomar {arq.stem[:12]}: {e}")

    def _adicionar_atp(self, atp) -> str:
        ih_prev = None
        try:
            if atp.ti is not None:
                ih_prev = str(atp.ti.info_hashes().get_best())
            else:
                ih_prev = str(atp.info_hashes.get_best())
        except Exception:
            pass
        with self._lock:
            if ih_prev and ih_prev in self.handles:
                raise ValueError("este torrent já está na lista")
            h = self.ses.add_torrent(atp)
            ih = info_hash(h)
            self.handles[ih] = h
            if ih not in self.ordem:
                self.ordem.append(ih)
            self._removidos.discard(ih)
        h.save_resume_data(lt.save_resume_flags_t.save_info_dict)
        return ih

    def _preparar(self, atp, pasta: str | None, privado: bool):
        atp.save_path = pasta or self.config["pasta"]
        Path(atp.save_path).mkdir(parents=True, exist_ok=True)
        if self.config["trackers_extras"] and not privado:
            existentes = set(atp.trackers)
            atp.trackers = list(atp.trackers) + [t for t in self.trackers if t not in existentes]
        atp.flags |= lt.torrent_flags.auto_managed
        return atp

    def adicionar_magnet(self, texto: str, pasta: str | None = None) -> dict:
        adicionados, erros = [], []
        for linha in texto.replace(",", "\n").split():
            linha = linha.strip().strip('"')
            if not linha:
                continue
            try:
                if linha.lower().startswith("magnet:"):
                    atp = lt.parse_magnet_uri(linha)
                elif len(linha) in (40, 64) and all(c in "0123456789abcdefABCDEF" for c in linha):
                    atp = lt.parse_magnet_uri(f"magnet:?xt=urn:btih:{linha}")
                else:
                    raise ValueError("não é um link magnet válido")
                self._adicionar_atp(self._preparar(atp, pasta, False))
                adicionados.append(atp.name or linha[:40])
            except Exception as e:
                erros.append(f"{linha[:50]}…: {e}")
        for n in adicionados:
            self._evento("info", f"Adicionado: {n}")
        return {"adicionados": len(adicionados), "erros": erros}

    def adicionar_arquivo(self, nome: str, conteudo_b64: str, pasta: str | None = None) -> dict:
        try:
            dados = base64.b64decode(conteudo_b64)
            ti = lt.torrent_info(lt.bdecode(dados))
            atp = lt.add_torrent_params()
            atp.ti = ti
            self._adicionar_atp(self._preparar(atp, pasta, ti.priv()))
            self._evento("info", f"Adicionado: {ti.name()}")
            return {"adicionados": 1, "erros": []}
        except Exception as e:
            return {"adicionados": 0, "erros": [f"{nome}: {e}"]}

    # ------------------------------------------------------------------ #
    # Ações
    # ------------------------------------------------------------------ #
    def _h(self, ih: str):
        h = self.handles.get(ih)
        if h is None or not h.is_valid():
            raise ValueError("torrent não encontrado")
        return h

    def pausar(self, ids: list[str]):
        for ih in ids:
            h = self._h(ih)
            h.unset_flags(lt.torrent_flags.auto_managed)
            h.pause()
            h.save_resume_data(lt.save_resume_flags_t.save_info_dict)

    def retomar(self, ids: list[str]):
        for ih in ids:
            h = self._h(ih)
            h.set_flags(lt.torrent_flags.auto_managed)
            h.resume()
            h.save_resume_data(lt.save_resume_flags_t.save_info_dict)

    def forcar_inicio(self, ih: str):
        h = self._h(ih)
        h.unset_flags(lt.torrent_flags.auto_managed)
        h.resume()

    def remover(self, ids: list[str], apagar_arquivos: bool):
        for ih in ids:
            h = self._h(ih)
            nome = h.status().name
            with self._lock:
                self._removidos.add(ih)
                self._midia_cache.pop(ih, None)
                self.handles.pop(ih, None)
                if ih in self.ordem:
                    self.ordem.remove(ih)
            if apagar_arquivos:
                self.ses.remove_torrent(h, lt.session.delete_files)
            else:
                self.ses.remove_torrent(h)
            (RESUME_DIR / f"{ih}.resume").unlink(missing_ok=True)
            self._evento("info", f"Removido{' (com arquivos)' if apagar_arquivos else ''}: {nome}")

    def verificar(self, ih: str):
        self._h(ih).force_recheck()

    def reanunciar(self, ih: str):
        h = self._h(ih)
        h.force_reannounce()
        h.force_dht_announce()

    def sequencial(self, ih: str, ativo: bool):
        h = self._h(ih)
        if ativo:
            h.set_flags(lt.torrent_flags.sequential_download)
        else:
            h.unset_flags(lt.torrent_flags.sequential_download)
        h.save_resume_data(lt.save_resume_flags_t.save_info_dict)

    def prioridade_arquivos(self, ih: str, indices: list[int], prioridade: str):
        h = self._h(ih)
        p = PRIORIDADES.get(prioridade, 4)
        prios = list(h.get_file_priorities())
        for i in indices:
            if 0 <= i < len(prios):
                prios[i] = p
        h.prioritize_files(prios)
        h.save_resume_data(lt.save_resume_flags_t.save_info_dict)

    def adicionar_tracker(self, ih: str, url: str):
        self._h(ih).add_tracker({"url": url.strip(), "tier": 0})

    def copiar_magnet(self, ih: str) -> str:
        return lt.make_magnet_uri(self._h(ih))

    def abrir_pasta(self, ih: str | None = None):
        if ih is None:
            alvo = Path(self.config["pasta"])
            alvo.mkdir(parents=True, exist_ok=True)
            os.startfile(alvo)
            return
        s = self._h(ih).status()
        alvo = Path(s.save_path) / s.name if s.name else Path(s.save_path)
        if alvo.is_file():
            subprocess.Popen(["explorer", "/select,", str(alvo)])
        elif alvo.is_dir():
            os.startfile(alvo)
        else:
            os.startfile(s.save_path)

    # ------------------------------------------------------------------ #
    # Estado para a interface
    # ------------------------------------------------------------------ #
    @staticmethod
    def _codigo_estado(s) -> str:
        if s.errc and s.errc.value():
            return "erro"
        nome = str(s.state).split(".")[-1]
        if nome in ("checking_files", "checking_resume_data"):
            return "verificando"
        if s.paused:
            if s.auto_managed:
                return "fila"
            return "concluido" if s.is_finished else "pausado"
        if nome == "downloading_metadata":
            return "metadados"
        if nome in ("seeding",) or (nome == "finished" and s.is_finished):
            return "semeando"
        return "baixando"

    def _resumo(self, ih: str, h) -> dict:
        s = h.status()
        restante = s.total_wanted - s.total_wanted_done
        eta = restante / s.download_payload_rate if s.download_payload_rate > 0 else -1
        return {
            "id": ih,
            "nome": s.name or ih[:16],
            "progresso": s.progress,
            "estado": self._codigo_estado(s),
            "down": s.download_payload_rate,
            "up": s.upload_payload_rate,
            "tamanho": s.total_wanted,
            "feito": s.total_wanted_done,
            "eta": eta,
            "peers": s.num_peers,
            "seeds": s.num_seeds,
            "disponiveis": s.list_peers,
            "enviado": s.all_time_upload,
            "baixado": s.all_time_download,
            "razao": s.all_time_upload / s.total_done if s.total_done else 0,
            "pasta": s.save_path,
            "erro": s.errc.message() if s.errc and s.errc.value() else "",
            "sequencial": bool(s.flags & lt.torrent_flags.sequential_download),
            "adicionado": s.added_time,
            "concluido_em": s.completed_time,
            "fila": s.queue_position,
            "midia": self._tem_midia(ih, h),
        }

    def _tem_midia(self, ih: str, h) -> bool:
        if ih in self._midia_cache:
            return self._midia_cache[ih]
        ti = h.torrent_file()
        if ti is None:
            return False  # sem metadados ainda; tenta de novo depois
        fs = ti.files()
        tem = any(tipo_midia(fs.file_path(i)) in ("video", "audio") for i in range(fs.num_files()))
        self._midia_cache[ih] = tem
        return tem

    # ------------------------------------------------------------------ #
    # Player
    # ------------------------------------------------------------------ #
    def _fonte(self, ident: str, indice: int):
        if ident.startswith("local-"):
            if ident not in self.locais:
                raise ValueError("arquivo local desconhecido")
            return FonteLocal(self.locais[ident])
        return FonteTorrent(self._h(ident), indice)

    def _registrar_local(self, caminho: Path) -> str:
        caminho = Path(caminho).resolve()
        ident = "local-" + hashlib.sha1(str(caminho).lower().encode("utf-8")).hexdigest()[:20]
        self.locais[ident] = caminho
        return ident

    def abrir_local(self, caminho: str) -> dict:
        c = Path(caminho)
        if not c.is_file():
            raise ValueError("arquivo não encontrado")
        if tipo_midia(c.name) not in ("video", "audio"):
            raise ValueError("este arquivo não parece ser um vídeo ou áudio")
        return {"id": self._registrar_local(c)}

    def midias(self, ident: str) -> dict:
        if ident.startswith("local-"):
            c = self.locais.get(ident)
            if c is None:
                raise ValueError("arquivo local desconhecido")
            legendas = []
            base = c.stem.lower()
            for irmao in sorted(c.parent.iterdir()):
                if irmao.suffix.lower() in (".srt", ".vtt") and irmao.stem.lower().startswith(base[:12]):
                    sid = self._registrar_local(irmao)
                    legendas.append({"i": 0, "nome": irmao.name, "url": self.stream.url(sid, 0, "s"), "tipo": "legenda"})
            return {"nome": c.parent.name, "local": True, "legendas": legendas,
                    "arquivos": [{"i": 0, "caminho": c.name, "nome": c.name, "tamanho": c.stat().st_size,
                                  "progresso": 1, "tipo": tipo_midia(c.name)}]}
        h = self._h(ident)
        ti = h.torrent_file()
        if ti is None:
            raise ValueError("aguarde: os metadados do torrent ainda estão sendo baixados")
        fs = ti.files()
        try:
            progresso = h.file_progress(flags=lt.torrent_handle.piece_granularity)
        except Exception:
            progresso = h.file_progress()
        arquivos, legendas = [], []
        for i in range(fs.num_files()):
            caminho = fs.file_path(i)
            tipo = tipo_midia(caminho)
            if not tipo:
                continue
            tam = fs.file_size(i)
            item = {"i": i, "caminho": caminho, "nome": Path(caminho).name, "tamanho": tam,
                    "progresso": (progresso[i] / tam) if tam else 1, "tipo": tipo}
            if tipo == "legenda":
                item["url"] = self.stream.url(ident, i, "s")
                legendas.append(item)
            else:
                arquivos.append(item)
        arquivos.sort(key=lambda a: a["caminho"].lower())
        return {"nome": h.status().name, "local": False, "arquivos": arquivos, "legendas": legendas}

    def preparar_reproducao(self, ident: str, indice: int) -> dict:
        urls = {"url": self.stream.url(ident, indice, "m"), "turl": self.stream.url(ident, indice, "t"),
                "eurl": self.stream.url(ident, indice, "e")}
        if ident.startswith("local-"):
            c = self._fonte(ident, indice).caminho
            return {**urls, "nome": c.name, "tipo": tipo_midia(c.name)}
        h = self._h(ident)
        ti = h.torrent_file()
        if ti is None:
            raise ValueError("aguarde: os metadados do torrent ainda estão sendo baixados")
        prios = list(h.get_file_priorities())
        if 0 <= indice < len(prios) and prios[indice] < 4:
            prios[indice] = 4  # se o arquivo estava marcado para pular, volta a baixar
            h.prioritize_files(prios)
        s = h.status()
        if s.paused and not s.is_finished:
            self.retomar([ident])
            self._evento("info", "Torrent retomado para reproduzir")
        caminho = ti.files().file_path(indice)
        return {**urls, "nome": Path(caminho).name, "tipo": tipo_midia(caminho)}

    def analisar(self, ident: str, indice: int) -> dict:
        return self.stream.analisar(ident, indice)

    def ponto_de_corte(self, ident: str, indice: int, t: float) -> dict:
        return {"t": self.stream.ponto_de_corte(ident, indice, float(t))}

    def abrir_arquivo(self, ident: str, indice: int):
        caminho = self._fonte(ident, indice).caminho
        if not caminho.exists():
            raise ValueError("o arquivo ainda não existe no disco")
        os.startfile(caminho)

    def estado(self) -> dict:
        with self._lock:
            itens = [(ih, self.handles[ih]) for ih in self.ordem if ih in self.handles]
        torrents = []
        for ih, h in itens:
            if h.is_valid():
                try:
                    torrents.append(self._resumo(ih, h))
                except Exception:
                    pass
        try:
            dht = self.ses.status().dht_nodes
        except Exception:
            dht = 0
        return {
            "torrents": torrents,
            "down": sum(t["down"] for t in torrents),
            "up": sum(t["up"] for t in torrents),
            "dht": dht,
            "historico": list(self.historico),
            "eventos": list(self.eventos),
            "config": self.config,
        }

    def detalhes(self, ih: str) -> dict:
        h = self._h(ih)
        base = self._resumo(ih, h)
        s = h.status()
        base.update({
            "hash": ih,
            "pecas": s.num_pieces,
            "disponibilidade": s.distributed_copies,
            "conexoes": s.num_connections,
            "comentario": "",
            "criado_por": "",
            "privado": False,
        })

        arquivos = []
        ti = h.torrent_file()
        if ti is not None:
            fs = ti.files()
            base.update({"comentario": ti.comment(), "criado_por": ti.creator(), "privado": ti.priv()})
            try:
                progresso = h.file_progress(flags=lt.torrent_handle.piece_granularity)
            except Exception:
                progresso = h.file_progress()
            prios = h.get_file_priorities()
            for i in range(min(fs.num_files(), 3000)):
                tam = fs.file_size(i)
                arquivos.append({
                    "i": i,
                    "caminho": fs.file_path(i),
                    "tamanho": tam,
                    "progresso": (progresso[i] / tam) if tam else 1,
                    "prioridade": prios[i] if i < len(prios) else 4,
                    "midia": tipo_midia(fs.file_path(i)),
                })

        peers = []
        for p in h.get_peer_info()[:300]:
            cliente = p.client.decode("utf-8", "replace") if isinstance(p.client, bytes) else str(p.client)
            peers.append({
                "ip": f"[{p.ip[0]}]:{p.ip[1]}" if ":" in p.ip[0] else f"{p.ip[0]}:{p.ip[1]}",
                "cliente": cliente or "?",
                "down": p.down_speed,
                "up": p.up_speed,
                "progresso": p.progress,
                "utp": bool(p.flags & lt.peer_info.utp_socket) if hasattr(lt.peer_info, "utp_socket") else False,
                "baixado": p.total_download,
            })
        peers.sort(key=lambda x: x["down"], reverse=True)

        trackers = []
        for t in h.trackers():
            ok = atualizando = False
            falha = ""
            seeds = leechers = -1
            try:
                for ep in t.get("endpoints", []):
                    for ihs in ep.get("info_hashes", []):
                        sc = ihs.get("scrape_complete", -1)
                        seeds = max(seeds, sc)
                        leechers = max(leechers, ihs.get("scrape_incomplete", -1))
                        if ihs.get("updating"):
                            atualizando = True
                        if ihs.get("fails", 0):
                            falha = falha or ihs.get("message", "") or "falhou"
                        elif ihs.get("start_sent") or sc >= 0:
                            ok = True
            except Exception:
                pass
            if ok or t.get("verified"):
                status = "funcionando"
            elif atualizando:
                status = "atualizando"
            elif falha:
                status = falha
            else:
                status = "aguardando"
            trackers.append({"url": t["url"], "tier": t.get("tier", 0), "status": status,
                             "seeds": seeds, "leechers": leechers})

        base.update({"arquivos": arquivos, "lista_peers": peers, "trackers": trackers})
        return base

    # ------------------------------------------------------------------ #
    # Loop de alertas
    # ------------------------------------------------------------------ #
    def _gravar_resume(self, a):
        ih = info_hash(a.handle)
        if ih in self._removidos:
            return
        (RESUME_DIR / f"{ih}.resume").write_bytes(lt.write_resume_data_buf(a.params))

    def _loop(self):
        ultimo_resume = time.time()
        while self._rodando:
            self.ses.wait_for_alert(1000)
            for a in self.ses.pop_alerts():
                try:
                    if isinstance(a, lt.save_resume_data_alert):
                        self._gravar_resume(a)
                    elif isinstance(a, lt.torrent_finished_alert):
                        s = a.handle.status()
                        # só avisa se realmente baixou algo nesta sessão
                        if s.total_payload_download > 0:
                            self._evento("ok", f"Download concluído: {s.name}")
                        if not self.config["semear"]:
                            a.handle.unset_flags(lt.torrent_flags.auto_managed)
                            a.handle.pause()
                        a.handle.save_resume_data(lt.save_resume_flags_t.save_info_dict)
                    elif isinstance(a, lt.metadata_received_alert):
                        a.handle.save_resume_data(lt.save_resume_flags_t.save_info_dict)
                    elif isinstance(a, (lt.torrent_error_alert, lt.file_error_alert)):
                        self._evento("erro", a.message())
                    elif isinstance(a, lt.listen_failed_alert):
                        self._evento("erro", f"Porta indisponível: {a.message()}")
                except Exception:
                    pass

            try:
                st = self.estado_rapido()
                self.historico.append(st)
            except Exception:
                pass

            if time.time() - ultimo_resume > 60:
                for h in list(self.handles.values()):
                    if h.is_valid() and h.need_save_resume_data():
                        h.save_resume_data(lt.save_resume_flags_t.save_info_dict)
                ultimo_resume = time.time()

    def estado_rapido(self):
        down = up = 0
        for h in list(self.handles.values()):
            if h.is_valid():
                s = h.status()
                down += s.download_payload_rate
                up += s.upload_payload_rate
        return [down, up]

    def encerrar(self):
        self._rodando = False
        self.stream.encerrar()
        self._thread.join(timeout=3)
        pendentes = 0
        for ih, h in list(self.handles.items()):
            if h.is_valid():
                h.save_resume_data(lt.save_resume_flags_t.save_info_dict)
                pendentes += 1
        limite = time.time() + 10
        while pendentes > 0 and time.time() < limite:
            self.ses.wait_for_alert(500)
            for a in self.ses.pop_alerts():
                if isinstance(a, lt.save_resume_data_alert):
                    self._gravar_resume(a)
                    pendentes -= 1
                elif isinstance(a, lt.save_resume_data_failed_alert):
                    pendentes -= 1
        try:
            SESSION_FILE.write_bytes(lt.write_session_params_buf(self.ses.session_state()))
        except Exception:
            pass
