#!/usr/bin/env python3
"""
Gemini Folder Bridge — Auto Wake-Up Helper (UIA 精准唤醒助手)

监听 `outbox/LATEST_RESULT.md` 的更新：
  1. 检测到新结果落盘（带防半写入稳定性校验），提取 Task ID 与 Status
  2. 默认 `--auto-send`（兼容旧参数 `--auto-paste`）：
     调用 `desktop-gemini-bridge`（Windows UI Automation）检查桌面版 Gemini 状态：
       - 若 Gemini 正在生成回复，自动等待它生成结束，绝不打断
       - 精准定位 `ql-editor` 输入框粘贴唤醒语、点击「发送」并恢复原剪贴板
  3. `--clipboard-only` 模式：仅提示音 + 复制唤醒词到剪贴板，不操作窗口
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT_DIR = Path(__file__).resolve().parent
OUTBOX_DIR = ROOT_DIR / "outbox"
LATEST_FILE = OUTBOX_DIR / "LATEST_RESULT.md"

_BUNDLED_BRIDGE = ROOT_DIR / ".agents" / "skills" / "desktop-gemini-bridge" / "scripts" / "gemini_bridge.py"
_GLOBAL_BRIDGE = Path.home() / ".agents" / "skills" / "desktop-gemini-bridge" / "scripts" / "gemini_bridge.py"
DEFAULT_BRIDGE_SCRIPT = _BUNDLED_BRIDGE if _BUNDLED_BRIDGE.is_file() else _GLOBAL_BRIDGE


def resolve_bridge_python() -> str:
    env_py = os.environ.get("GEMINI_BRIDGE_PYTHON")
    if env_py and Path(env_py).is_file():
        return env_py
    venv_py = ROOT_DIR / ".venv" / "Scripts" / "python.exe"
    if venv_py.is_file():
        return str(venv_py)
    return sys.executable


def file_hash(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def wait_file_stable(p: Path, wait_s: float = 0.25) -> str:
    try:
        h1 = file_hash(p)
        time.sleep(wait_s)
        h2 = file_hash(p)
        return h2 if h1 == h2 else ""
    except Exception:
        return ""


def parse_summary(text: str) -> tuple[str, str]:
    tid = re.search(r"\*\*Task ID\*\*:\s*`([^`]+)`", text)
    if not tid:
        # Watcher Notice fallback: `# Watcher Notice: foo.json`
        notice = re.search(r"^#\s*Watcher Notice:\s*(.+)$", text, flags=re.MULTILINE)
        tid_val = notice.group(1).strip() if notice else "unknown"
    else:
        tid_val = tid.group(1).strip()
    status = re.search(r"\*\*Status\*\*:\s*(.+)", text)
    return (
        tid_val,
        status.group(1).strip() if status else "DONE",
    )


def json_quote(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def copy_to_clipboard(msg: str) -> None:
    if sys.platform == "win32":
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", f"Set-Clipboard -Value {json_quote(msg)}"],
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )


def beep() -> None:
    if sys.platform == "win32":
        try:
            import winsound

            winsound.Beep(880, 110)
            winsound.Beep(1175, 140)
        except Exception:
            pass


def run_bridge_cmd(bridge_py: str, bridge_script: Path, sub_args: list[str], timeout_s: int = 30) -> tuple[int, str, str]:
    cmd = [bridge_py, "-u", str(bridge_script), *sub_args]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0,
    )
    return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()


def wait_until_gemini_idle(bridge_py: str, bridge_script: Path, busy_timeout: float) -> dict:
    """Wait politely if desktop Gemini is currently generating a response."""
    deadline = time.time() + busy_timeout
    logged_wait = False
    last_status: dict = {}
    while time.time() < deadline:
        try:
            rc, out, _ = run_bridge_cmd(bridge_py, bridge_script, ["status"], timeout_s=20)
            if rc == 0 and out:
                last_status = json.loads(out)
                if not last_status.get("running"):
                    return last_status
                if not last_status.get("is_generating"):
                    return last_status
                if not logged_wait:
                    print("[WAKE] 桌面 Gemini 正在生成回答，等待其完成后再自动唤醒...", flush=True)
                    logged_wait = True
            else:
                return last_status
        except Exception as exc:
            print(f"[WAKE] 状态检测异常（继续尝试发送）: {exc}", flush=True)
            return last_status
        time.sleep(2.0)
    print(f"[WAKE] 等待桌面 Gemini 空闲超过 {int(busy_timeout)}s，跳过本次自动发送以免打断。", flush=True)
    return last_status


def uia_send_to_gemini(
    msg: str,
    bridge_py: str,
    bridge_script: Path,
    busy_timeout: float = 120.0,
    launch_if_closed: bool = False,
) -> tuple[bool, str]:
    if not bridge_script.is_file():
        return False, f"bridge script not found: {bridge_script}"

    status = wait_until_gemini_idle(bridge_py, bridge_script, busy_timeout)
    if status.get("running") is False and not launch_if_closed:
        return False, "桌面 Gemini 未运行（已复制唤醒语到剪贴板）"
    if status.get("is_generating"):
        return False, "桌面 Gemini 仍在生成中，跳过自动发送"

    try:
        rc, out, err = run_bridge_cmd(
            bridge_py,
            bridge_script,
            ["send", "--no-wait", "--prompt", msg],
            timeout_s=35,
        )
        if rc == 0:
            return True, "UIA 精准发送成功"
        detail = err or out or f"exit code {rc}"
        return False, detail.splitlines()[-1][:160]
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def handle_latest_result(
    bridge_py: str,
    bridge_script: Path,
    auto_send: bool,
    busy_timeout: float,
    launch_if_closed: bool,
    do_beep: bool,
) -> None:
    text = LATEST_FILE.read_text(encoding="utf-8", errors="replace")
    tid, status = parse_summary(text)
    wake_msg = f"看结果：任务 {tid} 已完成（{status}），请读取 outbox/LATEST_RESULT.md 继续下一步。"

    if do_beep:
        beep()

    print(f"[WAKE] 检测到新结果 -> Task={tid} | Status={status}", flush=True)

    if auto_send:
        ok, detail = uia_send_to_gemini(
            wake_msg,
            bridge_py=bridge_py,
            bridge_script=bridge_script,
            busy_timeout=busy_timeout,
            launch_if_closed=launch_if_closed,
        )
        if ok:
            print(f"[WAKE] 已自动唤醒桌面 Gemini ({detail})", flush=True)
        else:
            copy_to_clipboard(wake_msg)
            print(f"[WAKE] 自动发送未执行（{detail}），已回退复制到剪贴板。", flush=True)
    else:
        copy_to_clipboard(wake_msg)
        print("[WAKE] 剪贴板模式：已复制唤醒语，直接 Ctrl+V 即可。", flush=True)


def main() -> int:
    p = argparse.ArgumentParser(description="Watch outbox/LATEST_RESULT.md and wake Desktop Gemini via UIA")
    p.add_argument("--interval", type=float, default=1.5, help="Poll interval in seconds")
    p.add_argument(
        "--auto-send",
        "--auto-paste",
        dest="auto_send",
        action="store_true",
        help="Automatically send wake-up message into Desktop Gemini input box via UIA",
    )
    p.add_argument(
        "--clipboard-only",
        action="store_true",
        help="Only copy wake-up message to clipboard without touching Gemini window",
    )
    p.add_argument(
        "--launch-if-closed",
        action="store_true",
        help="Launch Desktop Gemini if it is not running when a result arrives",
    )
    p.add_argument("--busy-timeout", type=float, default=120.0, help="Max seconds to wait if Gemini is busy generating")
    p.add_argument("--no-beep", action="store_true", help="Disable Windows beep sound")
    p.add_argument("--bridge-script", default=str(DEFAULT_BRIDGE_SCRIPT), help="Path to gemini_bridge.py")
    p.add_argument("--once", action="store_true", help="Trigger once on the next change and exit")
    p.add_argument("--trigger-now", action="store_true", help="Immediately wake Gemini using current LATEST_RESULT.md and exit")
    args = p.parse_args()

    auto_send = args.auto_send and not args.clipboard_only
    bridge_py = resolve_bridge_python()
    bridge_script = Path(args.bridge_script)

    OUTBOX_DIR.mkdir(parents=True, exist_ok=True)
    last_hash = file_hash(LATEST_FILE) if LATEST_FILE.is_file() else ""

    print("=" * 56, flush=True)
    print("WAKE HELPER (桌面 Gemini UIA 唤醒器) STARTED", flush=True)
    print(f"  watching   : {LATEST_FILE}", flush=True)
    print(f"  mode       : {'UIA 自动发送' if auto_send else '仅复制剪贴板'}", flush=True)
    print(f"  bridge_py  : {bridge_py}", flush=True)
    print(f"  bridge_ok  : {bridge_script.is_file()}", flush=True)
    print("=" * 56, flush=True)

    if args.trigger_now:
        if not LATEST_FILE.is_file():
            print("[WAKE] outbox/LATEST_RESULT.md 不存在。", flush=True)
            return 1
        handle_latest_result(
            bridge_py=bridge_py,
            bridge_script=bridge_script,
            auto_send=auto_send,
            busy_timeout=args.busy_timeout,
            launch_if_closed=args.launch_if_closed,
            do_beep=not args.no_beep,
        )
        return 0

    try:
        while True:
            if LATEST_FILE.is_file():
                cur_hash = wait_file_stable(LATEST_FILE, wait_s=0.2)
                if cur_hash and cur_hash != last_hash:
                    last_hash = cur_hash
                    handle_latest_result(
                        bridge_py=bridge_py,
                        bridge_script=bridge_script,
                        auto_send=auto_send,
                        busy_timeout=args.busy_timeout,
                        launch_if_closed=args.launch_if_closed,
                        do_beep=not args.no_beep,
                    )
                    if args.once:
                        break
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\n[WAKE] Stopped.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
