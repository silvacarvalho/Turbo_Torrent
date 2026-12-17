"""
TurboTorrent - interface gráfica.

Abre uma janela nativa (Edge WebView2) com a interface em ui/index.html,
conectada ao motor libtorrent de engine.py.

Uso:
  python app.py                      abre a janela
  python app.py "magnet:?..." a.torrent   abre e já adiciona
  python app.py --minimizado         abre minimizado (usado ao iniciar com o Windows)
  python app.py --iniciar-com-windows on|off
"""

import base64
import functools
import sys
import warnings
import webbrowser
from pathlib import Path

warnings.filterwarnings("ignore", category=DeprecationWarning)

import webview  # noqa: E402

import busca  # noqa: E402
import metadados  # noqa: E402
from engine import Engine  # noqa: E402

UI = Path(__file__).resolve().parent / "ui" / "index.html"

# ---------------------------------------------------------------------- #
# Inicialização com o Windows (HKCU\...\Run — não exige administrador)
# ---------------------------------------------------------------------- #
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NOME = "TurboTorrent"


def comando_inicio() -> str:
    exe = Path(sys.executable)
    pythonw = exe.with_name("pythonw.exe")
    if pythonw.exists():
        exe = pythonw
    return f'"{exe}" "{Path(__file__).resolve()}" --minimizado'


def inicio_windows_ativo() -> bool:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, RUN_NOME)
            return True
    except OSError:
        return False


def definir_inicio_windows(ativo: bool) -> None:
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if ativo:
            winreg.SetValueEx(k, RUN_NOME, 0, winreg.REG_SZ, comando_inicio())
        else:
            try:
                winreg.DeleteValue(k, RUN_NOME)
            except FileNotFoundError:
                pass


def seguro(fn):
    """Converte exceções em {'erro': ...} para a interface exibir."""
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        try:
            r = fn(*a, **kw)
            return {"ok": True} if r is None else r
        except Exception as e:  # noqa: BLE001
            return {"erro": str(e)}
    return wrapper


class Api:
    """Métodos chamados pelo JavaScript via window.pywebview.api.*"""

    def __init__(self, engine: Engine):
        self._e = engine
        self._janela = None
        self._cheia = False

    @seguro
    def estado(self):
        return self._e.estado()

    @seguro
    def detalhes(self, ih):
        return self._e.detalhes(ih)

    @seguro
    def adicionar_magnet(self, texto, pasta=None):
        return self._e.adicionar_magnet(texto, pasta or None)

    @seguro
    def adicionar_arquivo(self, nome, b64, pasta=None):
        return self._e.adicionar_arquivo(nome, b64, pasta or None)

    @seguro
    def pausar(self, ids):
        self._e.pausar(ids)

    @seguro
    def retomar(self, ids):
        self._e.retomar(ids)

    @seguro
    def forcar_inicio(self, ih):
        self._e.forcar_inicio(ih)

    @seguro
    def pausar_tudo(self):
        self._e.pausar(list(self._e.handles))

    @seguro
    def retomar_tudo(self):
        self._e.retomar(list(self._e.handles))

    @seguro
    def remover(self, ids, apagar=False):
        self._e.remover(ids, bool(apagar))

    @seguro
    def verificar(self, ih):
        self._e.verificar(ih)

    @seguro
    def reanunciar(self, ih):
        self._e.reanunciar(ih)

    @seguro
    def sequencial(self, ih, ativo):
        self._e.sequencial(ih, bool(ativo))

    @seguro
    def prioridade_arquivos(self, ih, indices, prioridade):
        self._e.prioridade_arquivos(ih, [int(i) for i in indices], prioridade)

    @seguro
    def adicionar_tracker(self, ih, url):
        self._e.adicionar_tracker(ih, url)

    @seguro
    def copiar_magnet(self, ih):
        return {"magnet": self._e.copiar_magnet(ih)}

    @seguro
    def abrir_pasta(self, ih=None):
        self._e.abrir_pasta(ih)

    @seguro
    def midias(self, ih):
        return self._e.midias(ih)

    @seguro
    def preparar_reproducao(self, ih, indice):
        return self._e.preparar_reproducao(ih, int(indice))

    @seguro
    def abrir_arquivo(self, ih, indice):
        self._e.abrir_arquivo(ih, int(indice))

    @seguro
    def analisar(self, ident, indice):
        return self._e.analisar(ident, int(indice))

    @seguro
    def ponto_de_corte(self, ident, indice, t):
        return self._e.ponto_de_corte(ident, int(indice), float(t))

    @seguro
    def tela_cheia(self, ativar):
        """Tela cheia de verdade: a janela nativa ocupa o monitor inteiro (sem bordas/barra de tarefas)."""
        if bool(ativar) != self._cheia:
            self._janela.toggle_fullscreen()
            self._cheia = not self._cheia
        return {"ativo": self._cheia}

    @seguro
    def escolher_video(self):
        tipo = getattr(getattr(webview, "FileDialog", None), "OPEN", None)
        if tipo is None:
            tipo = webview.OPEN_DIALOG
        filtros = ("Vídeos e áudios (*.mp4;*.mkv;*.webm;*.mov;*.m4v;*.avi;*.ts;*.mp3;*.m4a;*.flac;*.ogg;*.opus;*.wav;*.ac3;*.mka)",
                   "Todos os arquivos (*.*)")
        r = self._janela.create_file_dialog(tipo, file_types=filtros)
        if not r:
            return {"id": None}
        return self._e.abrir_local(r[0] if isinstance(r, (list, tuple)) else r)

    @seguro
    def buscar_online(self, termo, categoria="tudo"):
        return busca.buscar(termo, categoria)

    @seguro
    def metadados_online(self, obras, categoria="tudo"):
        return metadados.obter(obras, categoria)

    @seguro
    def explorar_online(self, categoria="tudo", generos=None, classes=None, cursor=None,
                        anos=None, lancamentos=False):
        return metadados.explorar(categoria, generos, classes, cursor, anos, bool(lancamentos))

    @seguro
    def generos_online(self):
        return metadados.generos_explorar()

    @seguro
    def abrir_link(self, url):
        url = str(url or "")
        if not url.lower().startswith(("https://", "http://")):
            raise ValueError("link inválido")
        webbrowser.open(url)

    @seguro
    def salvar_config(self, novos):
        return self._e.salvar_config(novos)

    @seguro
    def inicio_windows(self):
        return {"ativo": inicio_windows_ativo()}

    @seguro
    def definir_inicio_windows(self, ativo):
        definir_inicio_windows(bool(ativo))

    @seguro
    def escolher_pasta(self, inicial=""):
        tipo = getattr(getattr(webview, "FileDialog", None), "FOLDER", None)
        if tipo is None:
            tipo = webview.FOLDER_DIALOG
        r = self._janela.create_file_dialog(tipo, directory=inicial or "")
        return {"pasta": r[0] if r else ""}


def main():
    if "--iniciar-com-windows" in sys.argv:
        i = sys.argv.index("--iniciar-com-windows")
        ativo = (sys.argv[i + 1] if len(sys.argv) > i + 1 else "on").lower() not in ("off", "0", "nao", "não")
        definir_inicio_windows(ativo)
        print("Iniciar com o Windows:", "ATIVADO" if inicio_windows_ativo() else "DESATIVADO")
        return

    engine = Engine()
    api = Api(engine)

    # fontes passadas na linha de comando (ou por associação de magnet/.torrent)
    for fonte in sys.argv[1:]:
        if fonte.lower().startswith("magnet:"):
            engine.adicionar_magnet(fonte)
        elif Path(fonte).is_file():
            engine.adicionar_arquivo(Path(fonte).name, base64.b64encode(Path(fonte).read_bytes()).decode())

    janela = webview.create_window(
        "TurboTorrent",
        str(UI),
        js_api=api,
        width=1320,
        height=820,
        min_size=(900, 560),
        background_color="#0b0d12",
        text_select=False,
        minimized="--minimizado" in sys.argv,
    )
    api._janela = janela
    try:
        webview.start(debug="--debug" in sys.argv)
    finally:
        engine.encerrar()


if __name__ == "__main__":
    main()
