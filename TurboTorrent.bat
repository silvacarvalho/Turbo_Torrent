@echo off
rem Abre a interface grafica do TurboTorrent (sem janela de console).
rem Arraste arquivos .torrent sobre este atalho para adiciona-los.
start "" pythonw "%~dp0app.py" %*
