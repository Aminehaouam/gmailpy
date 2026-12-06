@echo off
REM Updates the program in this folder to the newest version from GitHub.
REM Settings, Gmail sign-in, Bereiche and history are kept.
REM (The app has the same thing built in: the Update button in the sidebar.)
cd /d "%~dp0"
set "BEWERBUNG_UPDATE_DIR=%~dp0."
powershell -NoProfile -ExecutionPolicy Bypass -Command "[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; irm https://raw.githubusercontent.com/Aminehaouam/gmailpy/claude/great-brown-eyx5q1/install.ps1 | iex"
if errorlevel 1 pause
