#!/usr/bin/env python3
"""
Gemini Folder Bridge — Watcher (监控器)

职责单一、轻量常驻，永不被重任务拖死：
  1. 每 1 秒扫描 `inbox/`（跳过隐藏文件与 `.tmp` 半写入文件）
  2. 双次校验文件大小稳定，确保桌面端 Gemini 已完整落盘
  3. 计算 SHA-256 去重，防止同一任务被重复执行
  4. 安全拦截：命中高危指令时直接写入 `outbox/` 并移入 `blocked/`
  5. 通过校验的任务原子移入 `queue/`，交给独立的 `executor.py` 执行
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent
INBOX_DIR = ROOT_DIR / "inbox"
QUEUE_DIR = ROOT_DIR / "queue"
OUTBOX_DIR = ROOT_DIR / "outbox"
BLOCKED_DIR = ROOT_DIR / "blocked"
STATE_DIR = ROOT_DIR / "state"
SEEN_FILE = STATE_DIR / "seen_hashes.json"

# 默认高危指令黑名单（大小写不敏感）
DANGEROUS_PATTERNS: list[tuple[str, str]] = [
    (r"\brm\s+-rf\s+(/|~|\*|[a-zA-Z]:\\)", "Recursive root/wildcard deletion"),
    (r"\bdel\s+/[sS]\s+/[qQ]\s+[a-zA-Z]:\\", "Force delete drive path"),
    (r"\bremove-item\b.*-recurse.*-force.*[a-zA-Z]:\\$", "Force recursive drive deletion"),
    (r"\bformat\s+[a-zA-Z]:", "Disk format command"),
    (r"\bdiskpart\b", "Disk partitioning command"),
    (r"\bshutdown\b|\breboot\b", "System power command"),
    (r"\breg\s+delete\b", "Registry deletion"),
    (r"\bgit\s+push\b.*--force", "Force git push"),
    (r"\bdrop\s+(database|table)\b", "Database drop statement"),
    (r"--mode\s+publish\b", "Production publish without manual confirmation"),
]


def ensure_dirs() -> None:
    for d in (INBOX_DIR, QUEUE_DIR, OUTBOX_DIR, BLOCKED_DIR, STATE_DIR):
        d.mkdir(parents=True, exist_ok=True)


def load_seen() -> set[str]:
    if not SEEN_FILE.is_file():
        return set()
    try:
        data = json.loads(SEEN_FILE.read_text(encoding="utf-8"))
        return set(data if isinstance(data, list) else [])
    except Exception:
        return set()


def save_seen(seen: set[str]) -> None:
    # Retain latest 500 hashes
    SEEN_FILE.write_text(json.dumps(sorted(seen)[-500:], indent=2), encoding="utf-8")


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def wait_file_stable(path: Path, wait_s: float = 0.25) -> bool:
    try:
        s1 = path.stat().st_size
        time.sleep(wait_s)
        s2 = path.stat().st_size
        return s1 == s2 and s2 > 0
    except FileNotFoundError:
        return False


def scan_dangerous(text: str) -> list[str]:
    hits: list[str] = []
    for pat, label in DANGEROUS_PATTERNS:
        if re.search(pat, text, flags=re.IGNORECASE):
            hits.append(f"{label} (`{pat}`)")
    return hits


def write_notice(task_name: str, status: str, reason: str) -> None:
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    stem = Path(task_name).stem
    md = "\n".join(
        [
            f"# Watcher Notice: {task_name}",
            "",
            f"- **Time**: {now}",
            f"- **Status**: {status}",
            f"- **Reason**: {reason}",
            "",
            "请人工检查任务内容，确认安全后再手动放行。",
            "",
        ]
    )
    (OUTBOX_DIR / f"{stem}_watcher.md").write_text(md, encoding="utf-8")
    (OUTBOX_DIR / "LATEST_RESULT.md").write_text(md, encoding="utf-8")


def check_and_enqueue(path: Path, seen: set[str], allow_duplicates: bool) -> None:
    if not wait_file_stable(path):
        return

    try:
        digest = file_sha256(path)
    except Exception:
        return

    if not allow_duplicates and digest in seen:
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        dst = BLOCKED_DIR / f"{stamp}_dup_{path.name}"
        shutil.move(str(path), str(dst))
        print(f"[WATCHER] SKIPPED duplicate: {path.name} -> {dst.name}", flush=True)
        write_notice(path.name, "⏭️ SKIPPED (DUPLICATE)", f"相同内容哈希 `{digest[:12]}` 已处理过，防止重复执行。")
        return

    try:
        content = path.read_text(encoding="utf-8-sig")
    except Exception as exc:
        print(f"[WATCHER] UNREADABLE: {path.name} ({exc})", flush=True)
        return

    # For JSON tasks, inspect command strings; for MD tasks, inspect full instructions
    inspect_text = content
    if path.suffix.lower() == ".json":
        try:
            spec: dict[str, Any] = json.loads(content)
            cmds = spec.get("commands") or []
            if isinstance(cmds, str):
                cmds = [cmds]
            inspect_text = "\n".join(str(c) for c in cmds)
        except Exception as exc:
            stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
            shutil.move(str(path), str(BLOCKED_DIR / f"{stamp}_badjson_{path.name}"))
            write_notice(path.name, "❌ BLOCKED (INVALID JSON)", f"JSON 解析失败: `{exc}`")
            print(f"[WATCHER] BLOCKED invalid JSON: {path.name}", flush=True)
            return

    hits = scan_dangerous(inspect_text)
    if hits:
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        dst = BLOCKED_DIR / f"{stamp}_blocked_{path.name}"
        shutil.move(str(path), str(dst))
        reason = "命中高危安全规则: " + "; ".join(hits)
        write_notice(path.name, "🛑 BLOCKED (SAFETY GUARD)", reason)
        print(f"[WATCHER] BLOCKED dangerous task: {path.name} | {reason}", flush=True)
        return

    # Safe -> push to queue/
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:18]
    dst = QUEUE_DIR / f"{stamp}_{path.name}"
    shutil.move(str(path), str(dst))
    seen.add(digest)
    save_seen(seen)
    print(f"[WATCHER] QUEUED -> {dst.name}", flush=True)


def main() -> int:
    p = argparse.ArgumentParser(description="Gemini Folder Bridge — Watcher (监控器)")
    p.add_argument("--interval", type=float, default=1.0, help="Poll interval in seconds")
    p.add_argument("--allow-duplicates", action="store_true", help="Allow re-running identical task files")
    p.add_argument("--once", action="store_true", help="Scan inbox once and exit")
    args = p.parse_args()

    ensure_dirs()
    seen = load_seen()
    print("=" * 56, flush=True)
    print("WATCHER (监控器) STARTED", flush=True)
    print(f"  inbox/   : {INBOX_DIR}", flush=True)
    print(f"  queue/   : {QUEUE_DIR}", flush=True)
    print(f"  blocked/ : {BLOCKED_DIR}", flush=True)
    print(f"  dedup    : {not args.allow_duplicates} ({len(seen)} seen)", flush=True)
    print("=" * 56, flush=True)

    try:
        while True:
            files = sorted(
                [
                    f for f in INBOX_DIR.iterdir()
                    if f.is_file()
                    and f.suffix.lower() in {".json", ".md"}
                    and not f.name.startswith(".")
                    and not f.name.endswith(".tmp")
                ],
                key=lambda f: f.stat().st_mtime,
            )
            for f in files:
                check_and_enqueue(f, seen, args.allow_duplicates)
            if args.once:
                break
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\n[WATCHER] Stopped.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
