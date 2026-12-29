@echo off
title Mes Pistes
cd /d "%~dp0"
"%~dp0..\venv-roformer\Scripts\python.exe" serveur.py %*
if errorlevel 1 pause
