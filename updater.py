"""One-click update: compares the version with GitHub and runs the installer.

The installer (install.ps1) downloads the program again into the same
folder, installs new libraries and starts the app.  Settings, Gmail sign-in,
Bereiche and history live in %LOCALAPPDATA% and are not touched.
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from config import APP_VERSION

log = logging.getLogger(__name__)

BRANCH = "claude/great-brown-eyx5q1"
RAW = f"https://raw.githubusercontent.com/Aminehaouam/gmailpy/{BRANCH}/"
APP_DIR = Path(__file__).resolve().parent


def parse_version(text: str) -> tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", text)[:3])


def latest_version(timeout: float = 8.0) -> str | None:
    """The version on GitHub (None = no connection)."""
    try:
        # the query string gets past GitHub's few-minutes cache of the file
        request = urllib.request.Request(RAW + f"config.py?t={int(time.time())}", headers={"Cache-Control": "no-cache"})
        with urllib.request.urlopen(request, timeout=timeout) as res:
            text = res.read(200_000).decode("utf-8", "replace")
    except Exception as exc:                            # noqa: BLE001 - offline, blocked, ...
        log.info("Update check failed: %s", exc)
        return None
    match = re.search(r'^APP_VERSION\s*=\s*"([^"]+)"', text, re.MULTILINE)
    return match.group(1) if match else None


def can_update() -> tuple[bool, str]:
    """Only the installed program (Python + install.ps1) updates itself."""
    if getattr(sys, "frozen", False):
        return False, "This is the .exe version: download the new version from GitHub."
    if sys.platform != "win32":
        return False, "One-click update works on Windows."
    if (APP_DIR / ".git").exists():
        return False, "This folder is a Git checkout: update it with git pull."
    return True, ""


def check() -> dict:
    latest = latest_version()
    ok, why = can_update()
    return {"current": APP_VERSION, "latest": latest or "",
            "available": bool(latest) and parse_version(latest) > parse_version(APP_VERSION),
            "can": ok, "why": why, "offline": latest is None}


def start_update() -> None:
    """Opens a window that waits until this app has closed, installs the new
    version into this folder and starts it again."""
    ok, why = can_update()
    if not ok:
        raise RuntimeError(why)
    env = dict(os.environ, BEWERBUNG_UPDATE_DIR=str(APP_DIR), BEWERBUNG_UPDATE_PID=str(os.getpid()))
    command = ("[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; "
               f"irm {RAW}install.ps1 | iex")
    subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
                     env=env, cwd=str(APP_DIR.parent),
                     creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
    log.info("Update started (installer window)")
