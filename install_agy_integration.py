#!/usr/bin/env python3
"""
Standalone CLI to install, inspect, or uninstall Antigravity (`agy`) global auto-integration
for Gemini Bridge Studio.

Usage:
  python install_agy_integration.py             # install / sync current repo path into ~/.gemini/config
  python install_agy_integration.py --status    # show current sync status
  python install_agy_integration.py --uninstall # cleanly remove marker block & hook group
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.agy_integration import (
    get_agy_integration_status,
    install_agy_integration,
    uninstall_agy_integration,
)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(description="Sync Gemini Bridge Studio into Antigravity (agy) global config")
    p.add_argument("--status", action="store_true", help="Inspect current integration status")
    p.add_argument("--uninstall", action="store_true", help="Remove global rule block and SessionStart hook")
    p.add_argument("--port", type=int, default=8765, help="Bridge Studio HTTP port (default 8765)")
    args = p.parse_args()

    if args.status:
        res = get_agy_integration_status(ROOT_DIR, port=args.port)
    elif args.uninstall:
        res = uninstall_agy_integration(ROOT_DIR, port=args.port)
    else:
        res = install_agy_integration(ROOT_DIR, port=args.port)

    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
