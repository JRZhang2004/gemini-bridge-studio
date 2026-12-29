"""
Silent, single-instance launcher for Gemini Bridge Studio.
- Run via pythonw.exe (zero console window).
- Resolves Python interpreter and configured port dynamically (no hardcoded personal paths).
- If already running on the configured port, opens the UI immediately without spawning a duplicate.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
HOST = "127.0.0.1"


def _resolve_port() -> int:
    settings_path = ROOT_DIR / "state" / "settings.json"
    if settings_path.is_file():
        try:
            data = json.loads(settings_path.read_text(encoding="utf-8-sig"))
            return int(data.get("port") or 8765)
        except Exception:
            pass
    return 8765


def _resolve_python() -> str:
    env_py = os.environ.get("GEMINI_BRIDGE_PYTHON", "").strip()
    if env_py and os.path.isfile(env_py):
        return env_py
    venv_py = ROOT_DIR / ".venv" / "Scripts" / "python.exe"
    if venv_py.is_file():
        return str(venv_py)
    cur = Path(sys.executable)
    if cur.name.lower() == "pythonw.exe":
        sibling = cur.with_name("python.exe")
        if sibling.is_file():
            return str(sibling)
    return str(cur)


PORT = _resolve_port()
URL = f"http://{HOST}:{PORT}"
HEALTH_URL = f"{URL}/api/health"


def is_alive(timeout: float = 0.6) -> bool:
    try:
        with urllib.request.urlopen(HEALTH_URL, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def start_backend() -> None:
    py = _resolve_python()
    flags = (
        getattr(subprocess, "CREATE_NO_WINDOW", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | 0x01000000  # CREATE_BREAKAWAY_FROM_JOB
    )
    try:
        subprocess.Popen(
            [py, "-u", str(ROOT_DIR / "run_studio.py"), "--host", HOST, "--port", str(PORT)],
            cwd=str(ROOT_DIR),
            creationflags=flags,
        )
    except OSError:
        subprocess.Popen(
            [py, "-u", str(ROOT_DIR / "run_studio.py"), "--host", HOST, "--port", str(PORT)],
            cwd=str(ROOT_DIR),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )


def open_ui() -> None:
    if "--app" in sys.argv[1:]:
        local_app = os.environ.get("LOCALAPPDATA", "")
        prog_files = os.environ.get("ProgramFiles", r"C:\Program Files")
        prog_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        candidates = [
            os.path.join(prog_files, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(prog_x86, "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(local_app, "Google", "Chrome", "Application", "chrome.exe"),
            shutil.which("chrome") or "",
            shutil.which("msedge") or "",
        ]
        for candidate in candidates:
            if candidate and os.path.isfile(candidate):
                subprocess.Popen([candidate, f"--app={URL}"])
                return
    webbrowser.open(URL)


def main() -> int:
    if not is_alive():
        start_backend()
        for _ in range(30):
            time.sleep(0.3)
            if is_alive(timeout=0.8):
                break
    open_ui()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
