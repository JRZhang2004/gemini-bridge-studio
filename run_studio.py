#!/usr/bin/env python3
"""Top-level launcher for Gemini Bridge Studio v1.0."""

from __future__ import annotations

import argparse
import sys
import threading
import time
import webbrowser
from pathlib import Path

from aiohttp import web

from app import __version__
from app.agy_integration import get_agy_integration_status, install_agy_integration
from app.config import SettingsManager
from app.server import create_app

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def _open_browser_delayed(url: str, delay_s: float = 1.0) -> None:
    def _worker() -> None:
        time.sleep(delay_s)
        try:
            webbrowser.open(url)
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True).start()


def main() -> int:
    root_dir = Path(__file__).resolve().parent
    default_port = int(SettingsManager(root_dir).get().get("port", 8765))

    parser = argparse.ArgumentParser(description="Gemini Bridge Studio v1.0 Server")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=default_port, help=f"Bind port (default: {default_port})")
    parser.add_argument("--no-autostart", action="store_true", help="Start HTTP server without auto-starting watcher/executor")
    parser.add_argument("--no-agy-sync", action="store_true", help="Skip automatic Antigravity (agy) global rule & hook registration")
    parser.add_argument("--open-browser", action="store_true", help="Open the Web UI in default browser after startup")
    args = parser.parse_args()

    agy_note = "skipped (--no-agy-sync)"
    if not args.no_agy_sync:
        try:
            st = get_agy_integration_status(root_dir, port=args.port)
            if st.get("agy_detected"):
                if not st.get("fully_synced"):
                    res = install_agy_integration(root_dir, port=args.port, python_exe=sys.executable)
                    agy_note = "synced (GEMINI.md + SessionStart hook)" if res.get("ok") else "sync failed"
                else:
                    agy_note = "already synced"
            else:
                agy_note = "agy not detected (skipped)"
        except Exception as exc:
            agy_note = f"sync warning: {exc}"

    url = f"http://{args.host}:{args.port}"
    print("=" * 60, flush=True)
    print(f"  Gemini Bridge Studio v{__version__}", flush=True)
    print(f"  URL       : {url}", flush=True)
    print(f"  Root      : {root_dir}", flush=True)
    print(f"  Autostart : {not args.no_autostart}", flush=True)
    print(f"  Agy Sync  : {agy_note}", flush=True)
    print("=" * 60, flush=True)

    if args.open_browser:
        _open_browser_delayed(url, delay_s=1.0)

    app = create_app(root_dir=root_dir, autostart=not args.no_autostart)
    web.run_app(app, host=args.host, port=args.port, print=None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
