#!/usr/bin/env python3
"""
Gemini Folder Bridge — Visual Desktop Toolbar (Tkinter, Zero Dependencies)

一键启动/停止 `watcher.py`（监控器）与 `executor.py`（执行器），
实时显示 inbox / queue / done / blocked / failed 计数、运行日志与快捷测试按钮，
默认可置顶作为桌面悬浮工具栏使用，也适合直接录屏演示。
"""

from __future__ import annotations

import datetime as dt
import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import scrolledtext

ROOT_DIR = Path(__file__).resolve().parent
INBOX_DIR = ROOT_DIR / "inbox"
QUEUE_DIR = ROOT_DIR / "queue"
OUTBOX_DIR = ROOT_DIR / "outbox"
DONE_DIR = ROOT_DIR / "done"
FAILED_DIR = ROOT_DIR / "failed"
BLOCKED_DIR = ROOT_DIR / "blocked"

# Dark sleek palette
BG = "#0E1015"
CARD = "#171B24"
BORDER = "#262C3A"
TEXT = "#F4F5F7"
MUTED = "#8B93A7"
ACCENT = "#FF521B"
GREEN = "#22C55E"
RED = "#EF4444"
AMBER = "#F59E0B"
BLUE = "#3B82F6"


def ensure_dirs() -> None:
    for d in (INBOX_DIR, QUEUE_DIR, OUTBOX_DIR, DONE_DIR, FAILED_DIR, BLOCKED_DIR):
        d.mkdir(parents=True, exist_ok=True)


def count_files(folder: Path) -> int:
    if not folder.is_dir():
        return 0
    return sum(1 for p in folder.iterdir() if p.is_file() and not p.name.startswith("."))


class BridgeToolbar:
    def __init__(self, root: tk.Tk, autostart: bool = False) -> None:
        self.root = root
        self.root.title("Gemini Folder Bridge")
        self.root.configure(bg=BG)
        self.root.attributes("-topmost", True)
        self.root.resizable(True, False)

        self.watcher_proc: subprocess.Popen[str] | None = None
        self.executor_proc: subprocess.Popen[str] | None = None
        self.wake_proc: subprocess.Popen[str] | None = None
        self.log_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self.running = False
        self.log_expanded = True
        self.topmost_var = tk.BooleanVar(value=True)
        self.auto_wake_var = tk.BooleanVar(value=True)

        ensure_dirs()
        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        # Auto-start polling loop
        self._poll_logs()
        self._poll_status()
        if autostart:
            self.root.after(200, self._start_services)
        else:
            self._append_log("SYSTEM", "工具栏已就绪。点击「启动」开启监控器、执行器与桌面 Gemini 自动唤醒。")

    def _build_ui(self) -> None:
        # ── Top Toolbar Strip ─────────────────────────────────────────
        bar = tk.Frame(self.root, bg=CARD, highlightbackground=BORDER, highlightthickness=1, padx=14, pady=10)
        bar.pack(fill=tk.X, padx=10, pady=(10, 6))

        # Brand + Live Dots
        left = tk.Frame(bar, bg=CARD)
        left.pack(side=tk.LEFT)

        tk.Label(
            left, text="GEMINI BRIDGE", fg=ACCENT, bg=CARD,
            font=("Consolas", 11, "bold"),
        ).pack(side=tk.LEFT, padx=(0, 12))

        self.w_dot = tk.Label(left, text="● 监控器", fg=MUTED, bg=CARD, font=("Microsoft YaHei UI", 9, "bold"))
        self.w_dot.pack(side=tk.LEFT, padx=(0, 10))
        self.e_dot = tk.Label(left, text="● 执行器", fg=MUTED, bg=CARD, font=("Microsoft YaHei UI", 9, "bold"))
        self.e_dot.pack(side=tk.LEFT, padx=(0, 10))
        self.k_dot = tk.Label(left, text="● 唤醒器", fg=MUTED, bg=CARD, font=("Microsoft YaHei UI", 9, "bold"))
        self.k_dot.pack(side=tk.LEFT, padx=(0, 14))

        # Action buttons
        right = tk.Frame(bar, bg=CARD)
        right.pack(side=tk.RIGHT)

        self.toggle_btn = self._mk_btn(right, "▶ 启动", GREEN, "#06210F", self.toggle_services, width=9)
        self.toggle_btn.pack(side=tk.LEFT, padx=3)

        self._mk_btn(right, "测试体检", BLUE, "#FFFFFF", self.drop_safe_demo).pack(side=tk.LEFT, padx=3)
        self._mk_btn(right, "测试拦截", AMBER, "#1E1403", self.drop_danger_demo).pack(side=tk.LEFT, padx=3)
        self._mk_btn(right, "看回执", "#2B3242", TEXT, self.open_latest_result).pack(side=tk.LEFT, padx=3)
        self._mk_btn(right, "打开目录", "#2B3242", TEXT, self.open_root_dir).pack(side=tk.LEFT, padx=3)

        self.log_btn = self._mk_btn(right, "收起日志", "#2B3242", MUTED, self.toggle_log_pane)
        self.log_btn.pack(side=tk.LEFT, padx=(6, 3))

        wake_chk = tk.Checkbutton(
            right, text="自动唤醒", variable=self.auto_wake_var,
            command=self._on_toggle_auto_wake,
            bg=CARD, fg=MUTED, selectcolor=BG, activebackground=CARD, activeforeground=TEXT,
            font=("Microsoft YaHei UI", 8), bd=0, highlightthickness=0,
        )
        wake_chk.pack(side=tk.LEFT, padx=(6, 0))

        chk = tk.Checkbutton(
            right, text="置顶", variable=self.topmost_var,
            command=lambda: self.root.attributes("-topmost", self.topmost_var.get()),
            bg=CARD, fg=MUTED, selectcolor=BG, activebackground=CARD, activeforeground=TEXT,
            font=("Microsoft YaHei UI", 8), bd=0, highlightthickness=0,
        )
        chk.pack(side=tk.LEFT, padx=(4, 0))

        # ── Live Counters Row ─────────────────────────────────────────
        stats = tk.Frame(self.root, bg=BG)
        stats.pack(fill=tk.X, padx=10, pady=(0, 6))

        self.counters: dict[str, tk.Label] = {}
        items = [
            ("inbox", "INBOX 待审", AMBER),
            ("queue", "QUEUE 排队", BLUE),
            ("done", "DONE 完成", GREEN),
            ("blocked", "BLOCKED 拦截", RED),
            ("failed", "FAILED 失败", "#F87171"),
        ]
        for key, label, color in items:
            box = tk.Frame(stats, bg=CARD, highlightbackground=BORDER, highlightthickness=1, padx=12, pady=6)
            box.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=3)
            tk.Label(box, text=label, fg=MUTED, bg=CARD, font=("Consolas", 8, "bold")).pack(anchor="w")
            val = tk.Label(box, text="0", fg=color, bg=CARD, font=("Consolas", 16, "bold"))
            val.pack(anchor="w")
            self.counters[key] = val

        # ── Collapsible Live Log Drawer ───────────────────────────────
        self.log_frame = tk.Frame(self.root, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        self.log_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))

        self.log_text = scrolledtext.ScrolledText(
            self.log_frame,
            height=11,
            bg="#0A0C10",
            fg="#D6DCE8",
            insertbackground=TEXT,
            font=("Consolas", 9),
            relief=tk.FLAT,
            padx=10,
            pady=8,
            state=tk.DISABLED,
        )
        self.log_text.pack(fill=tk.BOTH, expand=True)
        self.log_text.tag_config("WATCHER", foreground="#FBBF24")
        self.log_text.tag_config("EXECUTOR", foreground="#4ADE80")
        self.log_text.tag_config("WAKE", foreground="#A78BFA")
        self.log_text.tag_config("BLOCKED", foreground="#F87171")
        self.log_text.tag_config("SYSTEM", foreground="#60A5FA")

        # Keep nice initial width
        self.root.geometry("1040x325")
        self.root.minsize(880, 155)

    def _mk_btn(self, parent: tk.Widget, text: str, bg: str, fg: str, cmd, width: int | None = None) -> tk.Button:
        kw = {"width": width} if width else {}
        return tk.Button(
            parent, text=text, command=cmd,
            bg=bg, fg=fg, activebackground=bg, activeforeground=fg,
            font=("Microsoft YaHei UI", 9, "bold"),
            relief=tk.FLAT, bd=0, padx=10, pady=4, cursor="hand2",
            **kw,
        )

    def _append_log(self, tag: str, line: str) -> None:
        ts = dt.datetime.now().strftime("%H:%M:%S")
        self.log_text.configure(state=tk.NORMAL)
        use_tag = "BLOCKED" if "BLOCKED" in line or "FAIL" in line else tag
        self.log_text.insert(tk.END, f"[{ts}] {line.rstrip()}\n", use_tag)
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _stream_reader(self, proc: subprocess.Popen[str], tag: str) -> None:
        if not proc.stdout:
            return
        for line in proc.stdout:
            if line.strip():
                self.log_queue.put((tag, line))
        self.log_queue.put(("SYSTEM", f"{tag} 进程已退出 (code={proc.poll()})"))

    def toggle_services(self) -> None:
        if self.running:
            self._stop_services()
        else:
            self._start_services()

    def _start_wake_proc(self) -> None:
        if self.wake_proc and self.wake_proc.poll() is None:
            return
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        self.wake_proc = subprocess.Popen(
            [sys.executable, "-u", str(ROOT_DIR / "wake_gemini.py"), "--auto-send"],
            cwd=str(ROOT_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=creationflags,
        )
        threading.Thread(target=self._stream_reader, args=(self.wake_proc, "WAKE"), daemon=True).start()

    def _stop_wake_proc(self) -> None:
        if self.wake_proc and self.wake_proc.poll() is None:
            self.wake_proc.terminate()
            try:
                self.wake_proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.wake_proc.kill()
        self.wake_proc = None

    def _on_toggle_auto_wake(self) -> None:
        if not self.running:
            return
        if self.auto_wake_var.get():
            self._start_wake_proc()
            self._append_log("SYSTEM", "已开启桌面 Gemini UIA 自动唤醒器。")
        else:
            self._stop_wake_proc()
            self._append_log("SYSTEM", "已关闭桌面 Gemini 自动唤醒器。")

    def _start_services(self) -> None:
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

        self.watcher_proc = subprocess.Popen(
            [sys.executable, "-u", str(ROOT_DIR / "watcher.py")],
            cwd=str(ROOT_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=creationflags,
        )
        self.executor_proc = subprocess.Popen(
            [sys.executable, "-u", str(ROOT_DIR / "executor.py"), "--agent-cmd", "opencode run"],
            cwd=str(ROOT_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=creationflags,
        )
        threading.Thread(target=self._stream_reader, args=(self.watcher_proc, "WATCHER"), daemon=True).start()
        threading.Thread(target=self._stream_reader, args=(self.executor_proc, "EXECUTOR"), daemon=True).start()

        if self.auto_wake_var.get():
            self._start_wake_proc()

        self.running = True
        self.toggle_btn.configure(text="■ 停止", bg=RED, fg="#FFFFFF", activebackground=RED, activeforeground="#FFFFFF")
        started_msg = "已同时拉起 watcher.py、executor.py 与 wake_gemini.py（UIA 自动唤醒）。" if self.auto_wake_var.get() else "已同时拉起 watcher.py 与 executor.py。"
        self._append_log("SYSTEM", started_msg)

    def _stop_services(self) -> None:
        for proc in (self.watcher_proc, self.executor_proc, self.wake_proc):
            if proc and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
        self.watcher_proc = None
        self.executor_proc = None
        self.wake_proc = None
        self.running = False
        self.toggle_btn.configure(text="▶ 启动", bg=GREEN, fg="#06210F", activebackground=GREEN, activeforeground="#06210F")
        self._append_log("SYSTEM", "监控器、执行器与唤醒器已停止。")

    def drop_safe_demo(self) -> None:
        stamp = dt.datetime.now().strftime("%H%M%S")
        tid = f"toolbar_check_{stamp}"
        payload = {
            "id": tid,
            "title": f"工具栏一键体检 ({stamp})",
            "stop_on_error": False,
            "commands": [
                "python --version",
                "hostname",
                "Get-ChildItem -File | Select-Object Name, Length",
            ],
        }
        tmp = INBOX_DIR / f"{tid}.tmp"
        dst = INBOX_DIR / f"{tid}.json"
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(dst)
        self._append_log("SYSTEM", f"已投递测试任务: inbox/{dst.name}")

    def drop_danger_demo(self) -> None:
        stamp = dt.datetime.now().strftime("%H%M%S")
        tid = f"toolbar_danger_{stamp}"
        payload = {
            "id": tid,
            "title": f"高危拦截演示 ({stamp})",
            "commands": ["rm -rf /"],
        }
        tmp = INBOX_DIR / f"{tid}.tmp"
        dst = INBOX_DIR / f"{tid}.json"
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(dst)
        self._append_log("SYSTEM", f"已投递高危拦截测试: inbox/{dst.name}")

    def open_latest_result(self) -> None:
        target = OUTBOX_DIR / "LATEST_RESULT.md"
        if not target.is_file():
            self._append_log("SYSTEM", "outbox/LATEST_RESULT.md 尚未生成。")
            return
        if os.name == "nt":
            os.startfile(str(target))
        else:
            subprocess.Popen(["xdg-open", str(target)])

    def open_root_dir(self) -> None:
        if os.name == "nt":
            os.startfile(str(ROOT_DIR))
        else:
            subprocess.Popen(["xdg-open", str(ROOT_DIR)])

    def toggle_log_pane(self) -> None:
        if self.log_expanded:
            self.log_frame.pack_forget()
            self.log_btn.configure(text="展开日志")
            self.root.geometry(f"{self.root.winfo_width()}x150")
            self.log_expanded = False
        else:
            self.log_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))
            self.log_btn.configure(text="收起日志")
            self.root.geometry(f"{self.root.winfo_width()}x315")
            self.log_expanded = True

    def _poll_logs(self) -> None:
        try:
            while True:
                tag, line = self.log_queue.get_nowait()
                self._append_log(tag, line)
        except queue.Empty:
            pass
        self.root.after(150, self._poll_logs)

    def _poll_status(self) -> None:
        w_alive = self.watcher_proc is not None and self.watcher_proc.poll() is None
        e_alive = self.executor_proc is not None and self.executor_proc.poll() is None
        k_alive = self.wake_proc is not None and self.wake_proc.poll() is None
        self.w_dot.configure(fg=GREEN if w_alive else MUTED, text="● 监控器运行中" if w_alive else "● 监控器")
        self.e_dot.configure(fg=GREEN if e_alive else MUTED, text="● 执行器运行中" if e_alive else "● 执行器")
        self.k_dot.configure(fg="#A78BFA" if k_alive else MUTED, text="● 唤醒器运行中" if k_alive else "● 唤醒器")

        self.counters["inbox"].configure(text=str(count_files(INBOX_DIR)))
        self.counters["queue"].configure(text=str(count_files(QUEUE_DIR)))
        self.counters["done"].configure(text=str(count_files(DONE_DIR)))
        self.counters["blocked"].configure(text=str(count_files(BLOCKED_DIR)))
        self.counters["failed"].configure(text=str(count_files(FAILED_DIR)))

        self.root.after(700, self._poll_status)

    def _on_close(self) -> None:
        self._stop_services()
        self.root.destroy()


def main() -> int:
    autostart = "--autostart" in sys.argv[1:]
    root = tk.Tk()
    BridgeToolbar(root, autostart=autostart)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
