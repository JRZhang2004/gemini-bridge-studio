#!/usr/bin/env python3
"""
Desktop Gemini Bridge (Portable) — Automate the official Windows Gemini desktop app
(%LOCALAPPDATA%\\Google\\Gemini\\Gemini.exe) via Windows UI Automation.
"""

import argparse
import ctypes
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pyperclip
import uiautomation as auto

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

GEMINI_EXE = os.environ.get(
    "GEMINI_DESKTOP_EXE",
    os.path.join(os.environ.get("LOCALAPPDATA", ""), "Google", "Gemini", "Gemini.exe"),
)
FOLDER_QUEUE_DIR = os.environ.get(
    "GEMINI_BRIDGE_ROOT",
    str(Path(__file__).resolve().parents[4]),
)
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000

SW_RESTORE = 9
SW_SHOW = 5

INPUT_NAMES = {"为 Gemini 输入提示", "Enter a prompt for Gemini", "Ask Gemini", "问问 Gemini"}
SEND_NAMES = {"发送", "发送消息", "提交", "Send", "Send message", "Submit"}
STOP_NAMES = {"停止回答", "停止生成", "停止", "Stop response", "Stop generating", "Stop"}
COPY_NAMES = {"复制", "复制回答", "Copy", "Copy response"}
NEW_CHAT_NAMES = {"发起新对话", "新对话", "New chat"}
OPEN_SIDEBAR_NAMES = {"打开边栏", "展开菜单", "主菜单", "Open sidebar", "Expand menu", "Main menu"}
SENTINEL = "__GEMINI_BRIDGE_CLIPBOARD_SENTINEL_9f3c2a__"


def log(msg: str) -> None:
    print(f"[gemini-bridge] {msg}", file=sys.stderr, flush=True)


def get_gemini_pids() -> List[int]:
    try:
        out = subprocess.check_output(
            ["tasklist", "/FI", "IMAGENAME eq Gemini.exe", "/FO", "CSV", "/NH"],
            text=True,
            errors="replace",
        )
    except Exception:
        return []
    pids: List[int] = []
    for line in out.strip().splitlines():
        if "Gemini.exe" in line:
            parts = [p.strip('"') for p in line.split(",")]
            if len(parts) >= 2 and parts[1].isdigit():
                pids.append(int(parts[1]))
    return pids


def find_gemini_window() -> Optional[auto.Control]:
    gemini_pids = set(get_gemini_pids())
    if not gemini_pids:
        return None
    root = auto.GetRootControl()
    candidates = []
    for w in root.GetChildren():
        try:
            cls = w.ClassName or ""
            if cls != "Chrome_WidgetWin_1" or w.ProcessId not in gemini_pids:
                continue
            name = w.Name or ""
            rect = w.BoundingRectangle
            area = max(0, rect.right - rect.left) * max(0, rect.bottom - rect.top)
            candidates.append((area, 1 if "gemini" in name.lower() else 0, w))
        except Exception:
            continue
    if not candidates:
        return None
    candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return candidates[0][2]


def bring_to_front(win: auto.Control) -> None:
    try:
        hwnd = win.NativeWindowHandle
        user32 = ctypes.windll.user32
        user32.ShowWindow(hwnd, SW_RESTORE if user32.IsIconic(hwnd) else SW_SHOW)
        fg = user32.GetForegroundWindow()
        if fg != hwnd:
            cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
            fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
            target_tid = user32.GetWindowThreadProcessId(hwnd, None)
            if fg_tid and fg_tid != cur_tid:
                user32.AttachThreadInput(cur_tid, fg_tid, True)
            if target_tid and target_tid != cur_tid:
                user32.AttachThreadInput(cur_tid, target_tid, True)
            try:
                user32.BringWindowToTop(hwnd)
                user32.SetForegroundWindow(hwnd)
            finally:
                if fg_tid and fg_tid != cur_tid:
                    user32.AttachThreadInput(cur_tid, fg_tid, False)
                if target_tid and target_tid != cur_tid:
                    user32.AttachThreadInput(cur_tid, target_tid, False)
        time.sleep(0.25)
    except Exception:
        try:
            win.SetFocus()
        except Exception:
            pass


def ensure_gemini_window(launch_if_missing: bool = True, wait_timeout: float = 25.0) -> auto.Control:
    win = find_gemini_window()
    if win is None and launch_if_missing:
        if not os.path.exists(GEMINI_EXE):
            raise FileNotFoundError(f"Gemini executable not found: {GEMINI_EXE}")
        log(f"Launching {GEMINI_EXE} ...")
        flags = CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB
        try:
            subprocess.Popen([GEMINI_EXE], creationflags=flags)
        except OSError:
            subprocess.Popen([GEMINI_EXE])
        deadline = time.time() + wait_timeout
        while time.time() < deadline:
            time.sleep(1.0)
            win = find_gemini_window()
            if win is not None:
                rect = win.BoundingRectangle
                if (rect.right - rect.left) > 200 and (rect.bottom - rect.top) > 200:
                    time.sleep(2.0)
                    break
    if win is None:
        raise RuntimeError("Could not find or launch the desktop Gemini window.")
    return win


def rect_tuple(ctrl: auto.Control) -> Tuple[int, int, int, int]:
    try:
        r = ctrl.BoundingRectangle
        return (r.left, r.top, r.right, r.bottom)
    except Exception:
        return (0, 0, 0, 0)


def is_visible_rect(r: Tuple[int, int, int, int], min_size: int = 4) -> bool:
    return (r[2] - r[0]) >= min_size and (r[3] - r[1]) >= min_size


def scan_gemini_ui(win: auto.Control, max_nodes: int = 5000, timeout: float = 10.0) -> Dict[str, Any]:
    t0 = time.time()
    result: Dict[str, Any] = {
        "root_web_area": None,
        "title": "",
        "input_box": None,
        "send_buttons": [],
        "stop_buttons": [],
        "copy_buttons": [],
        "new_chat_controls": [],
        "open_sidebar_buttons": [],
        "model_button": None,
        "folder_button": None,
        "thinking_active": False,
        "thinking_done_count": 0,
        "permission_buttons": [],
        "all_buttons": [],
        "elapsed": 0.0,
        "walked": 0,
    }
    count = 0
    for ctrl, _ in auto.WalkControl(win, maxDepth=36):
        count += 1
        if count > max_nodes or (time.time() - t0) > timeout:
            break
        try:
            ct = ctrl.ControlTypeName
            name = (ctrl.Name or "").strip()
            aid = ctrl.AutomationId or ""
            cls = ctrl.ClassName or ""
            r = rect_tuple(ctrl)
        except Exception:
            continue

        if ct == "DocumentControl" and aid == "RootWebArea" and is_visible_rect(r, 100):
            result["root_web_area"] = ctrl
            result["title"] = name
        elif ct == "EditControl":
            if "ql-editor" in cls or name in INPUT_NAMES or "gemini" in name.lower():
                if result["input_box"] is None or is_visible_rect(r, 20):
                    result["input_box"] = ctrl
        elif ct == "ButtonControl":
            if is_visible_rect(r, 8):
                result["all_buttons"].append((name, cls, r, ctrl))
            if name in COPY_NAMES and is_visible_rect(r, 8):
                result["copy_buttons"].append((r, ctrl))
            elif name in STOP_NAMES and is_visible_rect(r, 8):
                result["stop_buttons"].append((r, ctrl))
            elif (name in SEND_NAMES or "send-button" in cls) and is_visible_rect(r, 8):
                if name not in STOP_NAMES and "stop" not in cls.lower():
                    result["send_buttons"].append((r, ctrl))
            elif "input-area-switch" in cls and is_visible_rect(r, 8):
                result["model_button"] = (name, r, ctrl)
            elif "folder-chip" in cls and is_visible_rect(r, 8):
                result["folder_button"] = (name, r, ctrl)
            elif "thinking-header" in cls:
                if "done" in cls.split():
                    result["thinking_done_count"] += 1
                else:
                    result["thinking_active"] = True
            elif name in OPEN_SIDEBAR_NAMES and aid != "btn-menu" and is_visible_rect(r, 8):
                result["open_sidebar_buttons"].append((name, r, ctrl))
            elif name in NEW_CHAT_NAMES and is_visible_rect(r, 8):
                result["new_chat_controls"].append((r, ctrl))
            elif any(k in name for k in ("允许", "批准", "Allow", "Approve", "Run command", "运行命令")) and is_visible_rect(r, 8):
                result["permission_buttons"].append((name, r, ctrl))
        elif ct in ("TextControl", "HyperlinkControl") and name in NEW_CHAT_NAMES and is_visible_rect(r, 8):
            result["new_chat_controls"].append((r, ctrl))

    result["elapsed"] = round(time.time() - t0, 2)
    result["walked"] = count
    return result


def scan_with_wakeup(win: auto.Control) -> Dict[str, Any]:
    ui = scan_gemini_ui(win)
    if ui["root_web_area"] is None or (ui["input_box"] is None and len(ui["all_buttons"]) < 6):
        time.sleep(1.0)
        ui = scan_gemini_ui(win)
    return ui


def click_control_safe(win: auto.Control, ctrl: auto.Control, prefer_invoke: bool = False) -> bool:
    if prefer_invoke:
        try:
            inv = ctrl.GetInvokePattern()
            if inv is not None:
                inv.Invoke()
                return True
        except Exception:
            pass
    bring_to_front(win)
    r = rect_tuple(ctrl)
    if is_visible_rect(r, 4):
        auto.Click((r[0] + r[2]) // 2, (r[1] + r[3]) // 2)
        return True
    try:
        ctrl.Click(simulateMove=False)
        return True
    except Exception:
        return False


def cmd_open(_args: argparse.Namespace) -> None:
    win = ensure_gemini_window(launch_if_missing=True)
    bring_to_front(win)
    ui = scan_with_wakeup(win)
    print(json.dumps({
        "ok": True,
        "title": ui["title"],
        "input_ready": ui["input_box"] is not None,
        "model": ui["model_button"][0] if ui["model_button"] else "",
        "connected_folders": ui["folder_button"][0] if ui["folder_button"] else "",
    }, ensure_ascii=False, indent=2))


def cmd_status(_args: argparse.Namespace) -> None:
    win = find_gemini_window()
    if win is None:
        print(json.dumps({"running": False, "pids": get_gemini_pids()}, ensure_ascii=False, indent=2))
        return
    ui = scan_with_wakeup(win)
    print(json.dumps({
        "running": True,
        "pids": get_gemini_pids(),
        "title": ui["title"],
        "input_ready": ui["input_box"] is not None,
        "is_generating": bool(ui["stop_buttons"]) or bool(ui["thinking_active"]),
        "stop_button_count": len(ui["stop_buttons"]),
        "thinking_active": ui["thinking_active"],
        "copy_button_count": len(ui["copy_buttons"]),
        "model": ui["model_button"][0] if ui["model_button"] else "",
        "connected_folders": ui["folder_button"][0] if ui["folder_button"] else "",
        "permission_prompts": [p[0] for p in ui["permission_buttons"]],
        "scan_seconds": ui["elapsed"],
    }, ensure_ascii=False, indent=2))


def extract_latest_reply(win: auto.Control) -> Tuple[str, str]:
    ui = scan_with_wakeup(win)
    copy_buttons = ui["copy_buttons"]
    try:
        prev_clip = pyperclip.paste()
    except Exception:
        prev_clip = ""

    if copy_buttons:
        sorted_cbs = sorted(enumerate(copy_buttons), key=lambda item: (item[1][0][3], item[0]))
        _, (_, copy_ctrl) = sorted_cbs[-1]
        try:
            pyperclip.copy(SENTINEL)
        except Exception:
            pass
        reply = ""
        try:
            inv = copy_ctrl.GetInvokePattern()
            if inv is not None:
                inv.Invoke()
                for _ in range(12):
                    time.sleep(0.15)
                    val = pyperclip.paste()
                    if val and val != SENTINEL:
                        reply = val
                        break
        except Exception:
            pass

        if not reply:
            bring_to_front(win)
            try:
                pyperclip.copy(SENTINEL)
            except Exception:
                pass
            ui2 = scan_gemini_ui(win)
            cbs = ui2["copy_buttons"]
            if cbs:
                cbs_sorted = sorted(enumerate(cbs), key=lambda item: (item[1][0][3], item[0]))
                r, _ = cbs_sorted[-1][1]
                auto.Click((r[0] + r[2]) // 2, (r[1] + r[3]) // 2)
                for _ in range(15):
                    time.sleep(0.15)
                    val = pyperclip.paste()
                    if val and val != SENTINEL:
                        reply = val
                        break
        try:
            pyperclip.copy(prev_clip)
        except Exception:
            pass
        if reply:
            return reply, "copy_button"

    win_r = rect_tuple(win)
    sidebar_x = win_r[0] + int((win_r[2] - win_r[0]) * 0.25)
    texts: List[str] = []
    if ui["root_web_area"] is not None:
        for ctrl, _ in auto.WalkControl(ui["root_web_area"], maxDepth=30):
            try:
                if ctrl.ControlTypeName == "TextControl":
                    r = rect_tuple(ctrl)
                    name = (ctrl.Name or "").strip()
                    if name and r[0] > sidebar_x and r[3] < win_r[3] - 180:
                        texts.append(name)
            except Exception:
                continue
    return "\n".join(texts), "uia_text_fallback"


def cmd_read(args: argparse.Namespace) -> None:
    win = ensure_gemini_window(launch_if_missing=False)
    reply, method = extract_latest_reply(win)
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(reply)
    if args.json:
        print(json.dumps({"ok": bool(reply), "method": method, "length": len(reply), "out": args.out or "", "reply": reply}, ensure_ascii=False, indent=2))
    else:
        print(reply)


def cmd_send(args: argparse.Namespace) -> None:
    if args.prompt_file:
        with open(args.prompt_file, "r", encoding="utf-8") as f:
            prompt = f.read()
    elif args.prompt is not None:
        prompt = args.prompt
    else:
        prompt = sys.stdin.read()
    prompt = prompt.strip()
    if not prompt:
        raise ValueError("Prompt is empty.")

    win = ensure_gemini_window(launch_if_missing=True)
    bring_to_front(win)
    ui_before = scan_with_wakeup(win)
    input_box = ui_before["input_box"]
    if input_box is None:
        raise RuntimeError("Could not locate Gemini prompt input box.")
    before_copy_count = len(ui_before["copy_buttons"])

    try:
        prev_clip = pyperclip.paste()
    except Exception:
        prev_clip = ""

    bring_to_front(win)
    r = rect_tuple(input_box)
    if not is_visible_rect(r, 10):
        raise RuntimeError(f"Input box has invalid rect: {r}")
    auto.Click(min(r[0] + 80, (r[0] + r[2]) // 2), (r[1] + r[3]) // 2)
    time.sleep(0.25)
    if not args.keep_draft:
        auto.SendKeys("{Ctrl}a{Back}")
        time.sleep(0.15)
    pyperclip.copy(prompt)
    time.sleep(0.1)
    auto.SendKeys("{Ctrl}v")
    time.sleep(0.45)
    try:
        pyperclip.copy(prev_clip)
    except Exception:
        pass

    ui_after = scan_gemini_ui(win)
    if ui_after["send_buttons"]:
        click_control_safe(win, ui_after["send_buttons"][-1][1], prefer_invoke=False)
    else:
        auto.SendKeys("{Enter}")

    if args.no_wait:
        print(json.dumps({"ok": True, "sent": True, "waited": False, "prompt_chars": len(prompt)}, ensure_ascii=False, indent=2))
        return

    t_start = time.time()
    saw_gen = False
    deadline = t_start + args.timeout
    idle_since: Optional[float] = None
    while time.time() < deadline:
        time.sleep(args.poll_interval)
        ui = scan_gemini_ui(win)
        is_gen = bool(ui["stop_buttons"]) or bool(ui["thinking_active"])
        cur_copy = len(ui["copy_buttons"])
        if is_gen:
            saw_gen = True
            idle_since = None
            continue
        elapsed = time.time() - t_start
        new_copy = cur_copy > before_copy_count
        if not saw_gen and not new_copy and elapsed < 12.0:
            continue
        if idle_since is None:
            idle_since = time.time()
        elif (time.time() - idle_since) >= args.stable_seconds:
            break

    time.sleep(0.8)
    reply, method = extract_latest_reply(win)
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(reply)
    if args.json:
        print(json.dumps({
            "ok": bool(reply),
            "sent": True,
            "waited": True,
            "elapsed_seconds": round(time.time() - t_start, 2),
            "method": method,
            "length": len(reply),
            "out": args.out or "",
            "reply": reply,
        }, ensure_ascii=False, indent=2))
    else:
        print(reply)


def main() -> None:
    parser = argparse.ArgumentParser(description="Automate desktop Google Gemini app via Windows UIA.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("open")
    sub.add_parser("status")

    p_read = sub.add_parser("read")
    p_read.add_argument("--out")
    p_read.add_argument("--json", action="store_true")

    p_send = sub.add_parser("send")
    p_send.add_argument("--prompt")
    p_send.add_argument("--prompt-file")
    p_send.add_argument("--keep-draft", action="store_true")
    p_send.add_argument("--no-wait", action="store_true")
    p_send.add_argument("--timeout", type=float, default=600.0)
    p_send.add_argument("--poll-interval", type=float, default=2.0)
    p_send.add_argument("--stable-seconds", type=float, default=3.0)
    p_send.add_argument("--out")
    p_send.add_argument("--json", action="store_true")

    args = parser.parse_args()
    {"open": cmd_open, "status": cmd_status, "read": cmd_read, "send": cmd_send}[args.cmd](args)


if __name__ == "__main__":
    main()
