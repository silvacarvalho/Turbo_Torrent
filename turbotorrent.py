#!/usr/bin/env python3
"""
TurboTorrent - baixador de torrent focado em velocidade máxima.

Motor: libtorrent (o mesmo do qBittorrent/Deluge), com configurações
ajustadas para extrair o máximo de banda:
  * milhares de conexões simultâneas e abertura rápida de conexões
  * lista de trackers públicos atualizada automaticamente (mais peers)
  * DHT, PEX, LSD, UPnP e NAT-PMP ligados (mais peers / porta aberta)
  * TCP + uTP, fila de requisições grande, "end game" agressivo
  * cache/threads de disco aumentados para não gargalar no HD/SSD
  * retomada automática de downloads interrompidos

Uso:
  python turbotorrent.py "magnet:?xt=urn:btih:..."
  python turbotorrent.py arquivo.torrent outro.torrent -o D:\\Downloads
  python turbotorrent.py            (retoma os downloads pendentes ou pede um link)
"""

import argparse
import os
import sys
import time
import urllib.request
import warnings
from pathlib import Path

warnings.filterwarnings("ignore", category=DeprecationWarning)

try:
    import libtorrent as lt
except ImportError:
    sys.exit("libtorrent não instalado. Rode:  pip install libtorrent")

APP_DIR = Path(__file__).resolve().parent
STATE_DIR = APP_DIR / ".estado"
RESUME_DIR = STATE_DIR / "resume"
SESSION_FILE = STATE_DIR / "sessao.dat"
TRACKERS_CACHE = STATE_DIR / "trackers.txt"
TRACKERS_URL = "https://raw.githubusercontent.com/ngosang/trackerslist/master/trackers_best.txt"
DEFAULT_SAVE = Path.home() / "Downloads" / "TurboTorrent"

FALLBACK_TRACKERS = [
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.demonii.com:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://exodus.desync.com:6969/announce",
    "udp://explodie.org:6969/announce",
    "udp://tracker.dler.org:6969/announce",
    "udp://tracker.tiny-vps.com:6969/announce",
    "udp://tracker.openbittorrent.com:6969/announce",
    "udp://opentracker.io:6969/announce",
]

ESTADOS = {
    "checking_files": "verificando",
    "downloading_metadata": "metadados",
    "downloading": "baixando",
    "finished": "concluído",
    "seeding": "semeando",
    "checking_resume_data": "verificando",
    "allocating": "alocando",
}


# --------------------------------------------------------------------------- #
# Utilidades
# --------------------------------------------------------------------------- #
def fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024:
            return f"{n:6.1f} {unit}"
        n /= 1024
    return f"{n:6.1f} PB"


def fmt_eta(seg: float) -> str:
    if seg <= 0 or seg == float("inf"):
        return "--:--"
    seg = int(seg)
    h, r = divmod(seg, 3600)
    m, s = divmod(r, 60)
    if h >= 100:
        return f"{h // 24}d"
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def barra(p: float, largura: int = 28) -> str:
    cheio = int(p * largura)
    return "█" * cheio + "░" * (largura - cheio)


def info_hash(obj) -> str:
    """Hash em hex de um torrent_handle/torrent_status (compatível v1/v2)."""
    try:
        return str(obj.info_hashes.get_best())  # torrent_status (2.x)
    except AttributeError:
        pass
    try:
        return str(obj.info_hashes().get_best())  # torrent_handle (2.x)
    except AttributeError:
        return str(obj.info_hash())


def carregar_trackers() -> list[str]:
    """Baixa a lista de melhores trackers públicos (com cache e fallback)."""
    trackers: list[str] = []
    try:
        req = urllib.request.Request(TRACKERS_URL, headers={"User-Agent": "TurboTorrent"})
        with urllib.request.urlopen(req, timeout=6) as r:
            texto = r.read().decode("utf-8", "ignore")
        trackers = [t.strip() for t in texto.splitlines() if t.strip()]
        if trackers:
            TRACKERS_CACHE.write_text("\n".join(trackers), encoding="utf-8")
    except Exception:
        if TRACKERS_CACHE.exists():
            trackers = TRACKERS_CACHE.read_text(encoding="utf-8").split()
    # mescla com o fallback sem duplicar, preservando a ordem
    vistos, final = set(), []
    for t in trackers + FALLBACK_TRACKERS:
        if t not in vistos:
            vistos.add(t)
            final.append(t)
    return final


# --------------------------------------------------------------------------- #
# Configuração de alto desempenho
# --------------------------------------------------------------------------- #
def configuracoes(args) -> dict:
    cpu = os.cpu_count() or 4
    alertas = (
        lt.alert.category_t.error_notification
        | lt.alert.category_t.status_notification
        | lt.alert.category_t.storage_notification
    )
    return {
        "user_agent": f"TurboTorrent/1.0 libtorrent/{lt.__version__}",
        "listen_interfaces": f"0.0.0.0:{args.porta},[::]:{args.porta}",
        "alert_mask": int(alertas),

        # --- descoberta de peers: quanto mais, melhor -------------------- #
        "enable_dht": True,
        "enable_lsd": True,
        "enable_upnp": True,     # abre a porta no roteador automaticamente
        "enable_natpmp": True,
        "announce_to_all_trackers": True,
        "announce_to_all_tiers": True,
        "max_peerlist_size": 20000,
        "dht_upload_rate_limit": 64000,

        # --- conexões ---------------------------------------------------- #
        "connections_limit": args.conexoes,
        "connection_speed": 500,          # tentativas de conexão por segundo
        "torrent_connect_boost": 80,      # conexões imediatas ao iniciar
        "smooth_connects": False,
        "allow_multiple_connections_per_ip": True,
        "peer_connect_timeout": 7,
        "handshake_timeout": 7,
        "inactivity_timeout": 120,
        "max_failcount": 2,
        "min_reconnect_time": 20,
        "enable_outgoing_utp": True,
        "enable_incoming_utp": True,
        "enable_outgoing_tcp": True,
        "enable_incoming_tcp": True,
        "mixed_mode_algorithm": 1,        # peer_proportional: não estrangula TCP por causa do uTP

        # --- pipeline de requisições ------------------------------------ #
        "max_out_request_queue": 3000,
        "max_allowed_in_request_queue": 3000,
        "request_queue_time": 4,
        "whole_pieces_threshold": 10,
        "piece_timeout": 10,
        "request_timeout": 15,
        "strict_end_game_mode": False,    # pede os últimos blocos a vários peers
        "prioritize_partial_pieces": True,
        "send_buffer_watermark": 8 * 1024 * 1024,
        "send_buffer_low_watermark": 1 * 1024 * 1024,
        "send_buffer_watermark_factor": 150,
        "recv_socket_buffer_size": 4 * 1024 * 1024,
        "send_socket_buffer_size": 4 * 1024 * 1024,

        # --- tit-for-tat: upload saudável = peers mandam mais pra você ---- #
        "choking_algorithm": 2,           # rate_based_choker: ajusta slots sozinho
        "seed_choking_algorithm": 1,      # fastest_upload
        "unchoke_slots_limit": -1,
        "upload_rate_limit": args.limite_upload * 1024,
        "download_rate_limit": 0,         # sem limite
        "rate_limit_ip_overhead": False,

        # --- disco ------------------------------------------------------- #
        "aio_threads": max(4, cpu * 2),
        "hashing_threads": max(2, cpu // 2),
        "file_pool_size": 500,
        "max_queued_disk_bytes": 64 * 1024 * 1024,

        # --- fila de torrents ------------------------------------------- #
        "active_downloads": args.simultaneos,
        "active_seeds": 50,
        "active_limit": 200,
        "dont_count_slow_torrents": True,
        "auto_manage_startup": 30,
    }


def aplicar_configuracoes(ses: "lt.session", conf: dict) -> list[str]:
    """Aplica uma a uma, ignorando chaves que a versão do libtorrent não conhece."""
    ignoradas = []
    for k, v in conf.items():
        try:
            ses.apply_settings({k: v})
        except Exception:
            ignoradas.append(k)
    return ignoradas


# --------------------------------------------------------------------------- #
# Sessão
# --------------------------------------------------------------------------- #
def criar_sessao(args) -> "lt.session":
    params = None
    if SESSION_FILE.exists():
        try:
            params = lt.read_session_params(SESSION_FILE.read_bytes())
        except Exception:
            params = None
    ses = lt.session(params) if params is not None else lt.session()
    ignoradas = aplicar_configuracoes(ses, configuracoes(args))
    if ignoradas and args.verbose:
        print("Configurações não suportadas nesta versão:", ", ".join(ignoradas))
    return ses


def montar_params(fonte: str, pasta: Path, trackers: list[str]):
    fonte = fonte.strip().strip('"')
    if fonte.lower().startswith("magnet:"):
        atp = lt.parse_magnet_uri(fonte)
        privado = False
    elif len(fonte) in (40, 64) and all(c in "0123456789abcdefABCDEF" for c in fonte):
        atp = lt.parse_magnet_uri(f"magnet:?xt=urn:btih:{fonte}")
        privado = False
    else:
        caminho = Path(fonte)
        if not caminho.is_file():
            raise FileNotFoundError(f"arquivo não encontrado: {fonte}")
        atp = lt.add_torrent_params()
        atp.ti = lt.torrent_info(str(caminho))
        privado = atp.ti.priv()
    atp.save_path = str(pasta)
    # torrents privados não podem receber trackers públicos (regras do tracker)
    if not privado:
        atp.trackers = list(atp.trackers) + [t for t in trackers if t not in atp.trackers]
    return atp


def adicionar(ses, atp, handles: dict) -> None:
    try:
        h = ses.add_torrent(atp)
    except Exception as e:
        if "already" in str(e).lower() or "duplicate" in str(e).lower():
            return
        raise
    handles[info_hash(h)] = h


def salvar_resume(ses, handles: dict, remover: set) -> None:
    pendentes = 0
    for ih, h in handles.items():
        if ih in remover or not h.is_valid():
            continue
        try:
            h.save_resume_data(lt.save_resume_flags_t.save_info_dict)
            pendentes += 1
        except Exception:
            pass
    limite = time.time() + 10
    while pendentes > 0 and time.time() < limite:
        ses.wait_for_alert(500)
        for a in ses.pop_alerts():
            if isinstance(a, lt.save_resume_data_alert):
                dados = lt.write_resume_data_buf(a.params)
                (RESUME_DIR / f"{info_hash(a.handle)}.resume").write_bytes(dados)
                pendentes -= 1
            elif isinstance(a, lt.save_resume_data_failed_alert):
                pendentes -= 1
    try:
        SESSION_FILE.write_bytes(lt.write_session_params_buf(ses.session_state()))
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# Interface
# --------------------------------------------------------------------------- #
def desenhar(ses, handles: dict, log: list[str], inicio: float) -> None:
    linhas = []
    total_down = total_up = 0
    for h in list(handles.values()):
        if not h.is_valid():
            continue
        s = h.status()
        total_down += s.download_payload_rate
        total_up += s.upload_payload_rate
        nome = (s.name or info_hash(s)[:16])[:60]
        estado = ESTADOS.get(str(s.state).split(".")[-1], str(s.state))
        if s.paused and not s.auto_managed:
            estado = "pausado"
        elif s.paused:
            estado = "na fila"
        restante = s.total_wanted - s.total_wanted_done
        eta = restante / s.download_payload_rate if s.download_payload_rate > 0 else 0
        linhas.append(f" {nome}")
        linhas.append(
            f"   {barra(s.progress)} {s.progress * 100:5.1f}%  {estado:<11}"
            f" ↓{fmt_bytes(s.download_payload_rate)}/s ↑{fmt_bytes(s.upload_payload_rate)}/s"
        )
        linhas.append(
            f"   {fmt_bytes(s.total_wanted_done)} de {fmt_bytes(s.total_wanted)}"
            f"  peers {s.num_peers:4d} (seeds {s.num_seeds:4d})"
            f"  disponíveis {s.list_peers:5d}  ETA {fmt_eta(eta)}"
        )
        if s.errc and s.errc.value():
            linhas.append(f"   ERRO: {s.errc.message()}")
        linhas.append("")

    try:
        dht = ses.status().dht_nodes
    except Exception:
        dht = "?"
    decorrido = fmt_eta(time.time() - inicio)
    cab = (
        f" TurboTorrent  |  ↓ {fmt_bytes(total_down)}/s  ↑ {fmt_bytes(total_up)}/s"
        f"  |  DHT {dht} nós  |  {decorrido}  |  Ctrl+C para sair"
    )
    saida = ["\x1b[H\x1b[J", cab, " " + "─" * (len(cab) - 1), ""] + linhas
    if log:
        saida += [" Eventos:"] + [f"  • {m}" for m in log[-6:]]
    sys.stdout.write("\n".join(saida) + "\n")
    sys.stdout.flush()


# --------------------------------------------------------------------------- #
# Principal
# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description="Baixador de torrent focado em velocidade máxima.")
    ap.add_argument("fontes", nargs="*", help="links magnet, arquivos .torrent ou info-hashes")
    ap.add_argument("-o", "--pasta", default=str(DEFAULT_SAVE), help=f"pasta de destino (padrão: {DEFAULT_SAVE})")
    ap.add_argument("-s", "--semear", action="store_true", help="continuar semeando após concluir")
    ap.add_argument("-u", "--limite-upload", type=int, default=0, metavar="KB/s",
                    help="limita o upload (0 = ilimitado). Dica: se sua internet tem upload fraco, "
                         "limitar a ~80%% dele pode AUMENTAR a velocidade de download")
    ap.add_argument("-c", "--conexoes", type=int, default=2000, help="máximo de conexões (padrão 2000)")
    ap.add_argument("-n", "--simultaneos", type=int, default=5, help="downloads simultâneos (padrão 5)")
    ap.add_argument("-p", "--porta", type=int, default=6881, help="porta de escuta (padrão 6881)")
    ap.add_argument("--sem-trackers-extras", action="store_true", help="não adicionar trackers públicos")
    ap.add_argument("--tempo-max", type=int, default=0, metavar="SEG", help="encerrar após N segundos (0 = nunca)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    if os.name == "nt":
        os.system("")  # habilita cores/ANSI no console do Windows
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    RESUME_DIR.mkdir(parents=True, exist_ok=True)
    pasta = Path(args.pasta).expanduser().resolve()
    pasta.mkdir(parents=True, exist_ok=True)

    fontes = list(args.fontes)
    pendentes = list(RESUME_DIR.glob("*.resume"))
    if not fontes and not pendentes:
        link = input("Cole o link magnet ou caminho do .torrent: ").strip()
        if not link:
            return 1
        fontes = [link]

    print("Buscando lista de trackers rápidos...")
    trackers = [] if args.sem_trackers_extras else carregar_trackers()
    ses = criar_sessao(args)
    handles: dict = {}
    log: list[str] = []

    # retoma downloads anteriores
    for arq in pendentes:
        try:
            atp = lt.read_resume_data(arq.read_bytes())
            adicionar(ses, atp, handles)
        except Exception as e:
            log.append(f"falha ao retomar {arq.name}: {e}")
    if pendentes:
        log.append(f"{len(pendentes)} download(s) retomado(s)")

    for f in fontes:
        try:
            adicionar(ses, montar_params(f, pasta, trackers), handles)
        except Exception as e:
            log.append(f"não foi possível adicionar '{f[:60]}': {e}")

    if not handles:
        print("\n".join(log) or "Nada para baixar.")
        return 1

    log.append(f"salvando em: {pasta}")
    removidos: set = set()
    inicio = time.time()
    ultimo_resume = time.time()

    try:
        while True:
            ses.wait_for_alert(1000)
            for a in ses.pop_alerts():
                if isinstance(a, lt.torrent_finished_alert):
                    ih = info_hash(a.handle)
                    log.append(f"CONCLUÍDO: {a.handle.status().name}")
                    if not args.semear and ih in handles:
                        ses.remove_torrent(a.handle)
                        handles.pop(ih, None)
                        removidos.add(ih)
                        (RESUME_DIR / f"{ih}.resume").unlink(missing_ok=True)
                elif isinstance(a, lt.metadata_received_alert):
                    log.append(f"metadados recebidos: {a.handle.status().name}")
                    a.handle.save_resume_data(lt.save_resume_flags_t.save_info_dict)
                elif isinstance(a, lt.save_resume_data_alert):
                    ih = info_hash(a.handle)
                    if ih not in removidos:
                        (RESUME_DIR / f"{ih}.resume").write_bytes(lt.write_resume_data_buf(a.params))
                elif isinstance(a, (lt.torrent_error_alert, lt.file_error_alert,
                                    lt.listen_failed_alert)):
                    log.append(a.message())
                elif isinstance(a, lt.portmap_alert):
                    log.append("porta aberta no roteador (UPnP/NAT-PMP)")

            # checkpoint periódico para não perder progresso se o PC desligar
            if time.time() - ultimo_resume > 60:
                for h in handles.values():
                    if h.is_valid() and h.need_save_resume_data():
                        h.save_resume_data(lt.save_resume_flags_t.save_info_dict)
                ultimo_resume = time.time()

            desenhar(ses, handles, log, inicio)

            if not handles:
                print("\nTodos os downloads foram concluídos!")
                break
            if args.tempo_max and time.time() - inicio > args.tempo_max:
                log.append("tempo máximo atingido")
                break
    except KeyboardInterrupt:
        print("\nInterrompido. Salvando progresso para retomar depois...")

    salvar_resume(ses, handles, removidos)
    print("Progresso salvo. Rode o programa de novo para continuar.") if handles else None
    return 0


if __name__ == "__main__":
    sys.exit(main())
