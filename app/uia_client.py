"""
Single-threaded STA + Mutex-protected Windows UIA controller for Desktop Gemini.

Uses lazy `uiautomation` import (never blocks module import in headless/test runs),
depth-36 Electron DOM walk (reaches `ql-editor` / `复制` / `thinking-header` / `folder-chip`),
real `Gemini.exe` launch, and dual locks (`threading.Lock` + `asyncio.Lock`).
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import ctypes
import os
import subprocess
import sys
import threading
import time
from typing import Any

try:
    import pyperclip  # type: ignore
except Exception:
    pyperclip = None  # type: ignore

GEMINI_EXE = os.environ.get(
    "GEMINI_DESKTOP_EXE",
    os.path.join(os.environ.get("LOCALAPPDATA", ""), "Google", "Gemini", "Gemini.exe"),
)
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

INPUT_NAMES = {"为 Gemini 输入提示", "Enter a prompt for Gemini", "Ask Gemini", "问问 Gemini"}
SEND_NAMES = {"发送", "发送消息", "提交", "Send", "Send message", "Submit"}
STOP_NAMES = {"停止回答", "停止生成", "停止", "Stop response", "Stop generating", "Stop"}
COPY_NAMES = {"复制", "复制回答", "Copy", "Copy response"}
NEW_CHAT_NAMES = {"发起新对话", "New chat"}
TASK_MODE_NAMES = {"任务", "Task", "Tasks"}
FOLDER_CHIP_NAMES = {"文件夹", "Folder", "Folders"}
ADD_FOLDER_NAMES = {"添加新文件夹", "Add new folder", "Add folder", "Select folder"}

_AUTO_MOD: Any = None
_AUTO_TRIED = False


def _get_auto() -> Any:
    global _AUTO_MOD, _AUTO_TRIED
    if not _AUTO_TRIED:
        _AUTO_TRIED = True
        try:
            import uiautomation as auto  # type: ignore

            _AUTO_MOD = auto
        except Exception:
            _AUTO_MOD = None
    return _AUTO_MOD


def _get_clipboard() -> str:
    if pyperclip is not None:
        try:
            return str(pyperclip.paste() or "")
        except Exception:
            pass
    return ""


def _set_clipboard(text: str) -> None:
    if pyperclip is not None:
        try:
            pyperclip.copy(text)
            return
        except Exception:
            pass
    if sys.platform == "win32":
        escaped = "'" + text.replace("'", "''") + "'"
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", f"Set-Clipboard -Value {escaped}"],
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )


def _rect_tuple(ctrl: Any) -> tuple[int, int, int, int]:
    try:
        r = ctrl.BoundingRectangle
        return (int(r.left), int(r.top), int(r.right), int(r.bottom))
    except Exception:
        return (0, 0, 0, 0)


def _is_visible(r: tuple[int, int, int, int], min_size: int = 6) -> bool:
    return (r[2] - r[0]) >= min_size and (r[3] - r[1]) >= min_size


def _get_process_exe_name(pid: int) -> str:
    if sys.platform != "win32" or not pid or pid <= 0:
        return ""
    try:
        kernel32 = ctypes.windll.kernel32
        h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = ctypes.c_ulong(len(buf))
            if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value).lower()
        finally:
            kernel32.CloseHandle(h)
    except Exception:
        return ""
    return ""


class GeminiUIAClient:
    """Thread-safe, STA-bound UIA controller for the Desktop Gemini Electron app."""

    def __init__(self, status_cache_ttl_s: float = 3.0) -> None:
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gemini-uia-sta")
        self._thread_lock = threading.Lock()
        self._async_lock: asyncio.Lock | None = None
        self._busy_locked = False
        self._status_cache_ttl_s = max(0.0, float(status_cache_ttl_s))
        self._status_cache: dict[str, Any] | None = None
        self._status_cache_ts: float = 0.0

    def invalidate_status_cache(self) -> None:
        self._status_cache = None
        self._status_cache_ts = 0.0

    def _get_async_lock(self) -> asyncio.Lock:
        if self._async_lock is None:
            self._async_lock = asyncio.Lock()
        return self._async_lock

    @property
    def busy_locked(self) -> bool:
        return self._busy_locked or self._thread_lock.locked()

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)

    def _run_sta(self, fn, *args, **kwargs):
        with self._thread_lock:
            auto = _get_auto()
            if auto is not None:
                with auto.UIAutomationInitializerInThread():
                    return fn(auto, *args, **kwargs)
            return fn(None, *args, **kwargs)

    # ------------------------------------------------------------------
    # Synchronous UIA helpers (always executed inside STA thread)
    # ------------------------------------------------------------------
    def _find_gemini_window(self, auto: Any) -> Any | None:
        if auto is None:
            return None
        try:
            root = auto.GetRootControl()
            cands = []
            for win in root.GetChildren():
                try:
                    cls = str(win.ClassName or "")
                    if cls != "Chrome_WidgetWin_1":
                        continue
                    pid = int(getattr(win, "ProcessId", 0) or 0)
                    exe_name = _get_process_exe_name(pid)
                    # Strictly require the official Gemini.exe process so Edge/Chrome tabs
                    # titled "Gemini Bridge Studio" can NEVER be matched!
                    if exe_name != "gemini.exe":
                        continue
                    r = _rect_tuple(win)
                    area = max(0, r[2] - r[0]) * max(0, r[3] - r[1])
                    # Prefer visible main window (area > 0) over minimized/zero-rect helper windows
                    is_named = 1 if "gemini" in str(win.Name or "").lower() else 0
                    cands.append((area, is_named, win))
                except Exception:
                    continue
            if cands:
                cands.sort(key=lambda x: (x[0], x[1]), reverse=True)
                return cands[0][2]
        except Exception:
            return None
        return None

    def _bring_to_front(self, win: Any) -> None:
        try:
            hwnd = win.NativeWindowHandle
            user32 = ctypes.windll.user32
            user32.ShowWindow(hwnd, 9 if user32.IsIconic(hwnd) else 5)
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
            time.sleep(0.22)
        except Exception:
            try:
                win.SetFocus()
            except Exception:
                pass

    def _scan_ui(self, auto: Any, win: Any, max_nodes: int = 5000, timeout_s: float = 8.0) -> dict[str, Any]:
        t0 = time.time()
        ui: dict[str, Any] = {
            "title": str(getattr(win, "Name", "") or ""),
            "input_box": None,
            "send_buttons": [],
            "stop_buttons": [],
            "copy_buttons": [],
            "model": "",
            "connected_folders": [],
            "thinking_active": False,
            "permission_prompts": [],
        }
        count = 0
        for ctrl, _ in auto.WalkControl(win, maxDepth=36):
            count += 1
            if count > max_nodes or (time.time() - t0) > timeout_s:
                break
            try:
                ct = ctrl.ControlTypeName
                name = str(ctrl.Name or "").strip()
                aid = str(ctrl.AutomationId or "")
                cls = str(ctrl.ClassName or "")
                r = _rect_tuple(ctrl)
            except Exception:
                continue

            if ct == "DocumentControl" and aid == "RootWebArea" and _is_visible(r, 100):
                if name:
                    ui["title"] = name
                continue

            if ct == "EditControl":
                if "ql-editor" in cls or name in INPUT_NAMES or "gemini" in name.lower():
                    if ui["input_box"] is None or _is_visible(r, 20):
                        ui["input_box"] = ctrl
                continue

            if ct == "ButtonControl":
                if name in COPY_NAMES and _is_visible(r, 8):
                    ui["copy_buttons"].append((r, ctrl))
                elif name in STOP_NAMES and _is_visible(r, 8):
                    ui["stop_buttons"].append((r, ctrl))
                elif (name in SEND_NAMES or "send-button" in cls) and _is_visible(r, 8):
                    if name not in STOP_NAMES and "stop" not in cls.lower():
                        ui["send_buttons"].append((r, ctrl))
                elif "input-area-switch" in cls and _is_visible(r, 8):
                    ui["model"] = name
                elif "folder-chip" in cls and _is_visible(r, 8):
                    if name and name not in ("文件夹", "Folder", "Folders") and name not in ui["connected_folders"]:
                        ui["connected_folders"].append(name)
                elif "thinking-header" in cls:
                    if "done" not in cls.split():
                        ui["thinking_active"] = True
                elif any(k in name for k in ("允许", "批准", "Allow", "Approve", "Run command", "运行命令")) and _is_visible(r, 8):
                    if name not in ui["permission_prompts"]:
                        ui["permission_prompts"].append(name)
        return ui

    def _inspect_window_sync(self, auto: Any) -> dict[str, Any]:
        base: dict[str, Any] = {
            "running": False,
            "title": "",
            "model": "",
            "connected_folders": [],
            "is_generating": False,
            "permission_prompts": [],
            "busy_locked": self._busy_locked,
            "uia_available": auto is not None,
        }
        if auto is None:
            return base
        win = self._find_gemini_window(auto)
        if win is None:
            return base
        ui = self._scan_ui(auto, win)
        if ui["input_box"] is None and not ui["model"]:
            time.sleep(0.8)
            ui = self._scan_ui(auto, win)
        base.update(
            {
                "running": True,
                "title": ui["title"],
                "model": ui["model"],
                "connected_folders": ui["connected_folders"],
                "is_generating": bool(ui["stop_buttons"]) or bool(ui["thinking_active"]),
                "permission_prompts": ui["permission_prompts"],
                "input_ready": ui["input_box"] is not None,
                "copy_button_count": len(ui["copy_buttons"]),
            }
        )
        return base

    def _open_or_focus_sync(self, auto: Any) -> dict[str, Any]:
        win = self._find_gemini_window(auto)
        if win is not None:
            self._bring_to_front(win)
            st = self._inspect_window_sync(auto)
            st["action"] = "focused"
            return st

        if sys.platform == "win32" and os.path.isfile(GEMINI_EXE):
            flags = CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB
            try:
                subprocess.Popen([GEMINI_EXE], creationflags=flags)
            except OSError:
                subprocess.Popen([GEMINI_EXE])
            for _ in range(20):
                time.sleep(1.0)
                win = self._find_gemini_window(auto)
                if win is not None:
                    r = _rect_tuple(win)
                    if _is_visible(r, 200):
                        time.sleep(1.5)
                        self._bring_to_front(win)
                        break
        st = self._inspect_window_sync(auto)
        st["action"] = "launched"
        return st

    def _read_latest_sync(self, auto: Any) -> dict[str, Any]:
        if auto is None:
            return {"ok": False, "reply": "", "error": "uiautomation not installed"}
        win = self._find_gemini_window(auto)
        if win is None:
            return {"ok": False, "reply": "", "error": "Desktop Gemini window not found"}

        ui = self._scan_ui(auto, win)
        cbs = ui["copy_buttons"]
        if not cbs and not _is_visible(_rect_tuple(win), 200):
            self._bring_to_front(win)
            time.sleep(0.6)
            ui = self._scan_ui(auto, win)
            cbs = ui["copy_buttons"]
        if not cbs:
            return {"ok": False, "reply": "", "error": "No Copy button found in Desktop Gemini"}

        cbs_sorted = sorted(enumerate(cbs), key=lambda item: (item[1][0][3], item[0]))
        r, target_btn = cbs_sorted[-1][1]
        prev_clip = _get_clipboard()
        sentinel = f"__GEMINI_BRIDGE_READ_{time.time_ns()}__"
        reply = ""
        try:
            _set_clipboard(sentinel)
            try:
                inv = target_btn.GetInvokePattern()
                if inv is not None:
                    inv.Invoke()
            except Exception:
                pass
            for _ in range(10):
                time.sleep(0.12)
                val = _get_clipboard()
                if val and val != sentinel:
                    reply = val
                    break

            if not reply:
                self._bring_to_front(win)
                _set_clipboard(sentinel)
                auto.Click((r[0] + r[2]) // 2, (r[1] + r[3]) // 2)
                for _ in range(12):
                    time.sleep(0.15)
                    val = _get_clipboard()
                    if val and val != sentinel:
                        reply = val
                        break
        finally:
            _set_clipboard(prev_clip)

        if not reply:
            return {"ok": False, "reply": "", "error": "Copy button did not update clipboard"}
        return {"ok": True, "reply": reply, "error": ""}

    def _send_prompt_sync(
        self,
        auto: Any,
        prompt: str,
        wait: bool = True,
        timeout_s: float = 300.0,
        keep_draft: bool = False,
    ) -> dict[str, Any]:
        t0 = time.time()
        if auto is None:
            return {"ok": False, "reply": "", "elapsed_s": 0.0, "error": "uiautomation not installed"}

        win = self._find_gemini_window(auto)
        if win is None:
            return {"ok": False, "reply": "", "elapsed_s": 0.0, "error": "Desktop Gemini window not found"}

        was_minimized = not _is_visible(_rect_tuple(win), 200)
        self._bring_to_front(win)
        if was_minimized:
            time.sleep(0.7)
        ui_before = self._scan_ui(auto, win)
        if ui_before["input_box"] is None or not _is_visible(_rect_tuple(ui_before["input_box"]), 10):
            time.sleep(0.8)
            ui_before = self._scan_ui(auto, win)
        editor = ui_before["input_box"]
        if editor is None or not _is_visible(_rect_tuple(editor), 10):
            return {"ok": False, "reply": "", "elapsed_s": round(time.time() - t0, 2), "error": "Input box (ql-editor) not found in Gemini.exe"}

        before_copy_count = len(ui_before["copy_buttons"])
        r = _rect_tuple(editor)
        prev_clip = _get_clipboard()
        try:
            auto.Click(min(r[0] + 80, (r[0] + r[2]) // 2), (r[1] + r[3]) // 2)
            time.sleep(0.2)
            auto.SendKeys("{Ctrl}a{Back}")
            time.sleep(0.1)
            _set_clipboard(prompt)
            time.sleep(0.08)
            auto.SendKeys("{Ctrl}v")
            time.sleep(0.35)
        finally:
            _set_clipboard(prev_clip)

        if not keep_draft:
            self._bring_to_front(win)
            ui_after = self._scan_ui(auto, win)
            if ui_after["send_buttons"]:
                sr, _ = ui_after["send_buttons"][-1]
                auto.Click((sr[0] + sr[2]) // 2, (sr[1] + sr[3]) // 2)
            else:
                auto.SendKeys("{Enter}")

        if not wait or keep_draft:
            return {
                "ok": True,
                "reply": "",
                "elapsed_s": round(time.time() - t0, 2),
                "status": "drafted" if keep_draft else "sent",
                "error": "",
            }

        deadline = time.time() + max(10.0, timeout_s)
        saw_gen = False
        idle_since: float | None = None
        while time.time() < deadline:
            time.sleep(1.8)
            ui = self._scan_ui(auto, win)
            is_gen = bool(ui["stop_buttons"]) or bool(ui["thinking_active"])
            if is_gen:
                saw_gen = True
                idle_since = None
                continue
            elapsed = time.time() - t0
            new_copy = len(ui["copy_buttons"]) > before_copy_count
            if not saw_gen and not new_copy and elapsed < 10.0:
                continue
            if idle_since is None:
                idle_since = time.time()
            elif (time.time() - idle_since) >= 2.5:
                break

        time.sleep(0.6)
        read_res = self._read_latest_sync(auto)
        return {
            "ok": bool(read_res.get("ok")),
            "reply": str(read_res.get("reply") or ""),
            "elapsed_s": round(time.time() - t0, 2),
            "status": "replied" if read_res.get("ok") else "sent_no_reply",
            "error": str(read_res.get("error") or ""),
        }

    def _click_control(self, auto: Any, ctrl: Any, invoke_first: bool = True) -> bool:
        r = _rect_tuple(ctrl)
        if not _is_visible(r, 6):
            return False
        if invoke_first:
            try:
                inv = ctrl.GetInvokePattern()
                if inv is not None:
                    inv.Invoke()
            except Exception:
                pass
        try:
            auto.Click((r[0] + r[2]) // 2, (r[1] + r[3]) // 2)
            return True
        except Exception:
            return False

    def _find_first_button(
        self,
        auto: Any,
        win: Any,
        *,
        names: set[str] | None = None,
        cls_substr: str = "",
        control_types: tuple[str, ...] = ("ButtonControl", "HyperlinkControl", "ListItemControl"),
    ) -> Any | None:
        for ctrl, _ in auto.WalkControl(win, maxDepth=36):
            try:
                if ctrl.ControlTypeName not in control_types:
                    continue
                r = _rect_tuple(ctrl)
                if not _is_visible(r, 8):
                    continue
                nm = str(ctrl.Name or "").strip()
                cls = str(ctrl.ClassName or "")
                if cls_substr and cls_substr in cls:
                    return ctrl
                if names and nm in names:
                    return ctrl
            except Exception:
                continue
        return None

    def _select_folder_in_win_dialog(self, auto: Any, folder_path: str, timeout_s: float = 8.0) -> bool:
        """Drive the standard Windows #32770 'Select Folder' dialog when adding a new folder."""
        deadline = time.time() + timeout_s
        dlg = None
        while time.time() < deadline:
            for child in auto.GetRootControl().GetChildren():
                try:
                    cls = str(child.ClassName or "")
                    nm = str(child.Name or "")
                    if cls == "#32770" or any(k in nm for k in ("选择文件夹", "Select Folder", "Open")):
                        if _is_visible(_rect_tuple(child), 100):
                            dlg = child
                            break
                except Exception:
                    continue
            if dlg is not None:
                break
            time.sleep(0.25)
        if dlg is None:
            return False

        # Find the folder-name EditControl inside #32770
        target_edit = None
        confirm_btn = None
        for ctrl, _ in auto.WalkControl(dlg, maxDepth=12):
            try:
                ct = ctrl.ControlTypeName
                nm = str(ctrl.Name or "").strip()
                r = _rect_tuple(ctrl)
                if not _is_visible(r, 8):
                    continue
                if ct == "EditControl" and any(k in nm for k in ("文件夹", "Folder", "文件名", "File name")):
                    target_edit = ctrl
                elif ct == "ButtonControl" and any(k in nm for k in ("选择文件夹", "Select Folder", "确定", "打开", "Open")):
                    confirm_btn = ctrl
            except Exception:
                continue

        if target_edit is None:
            return False

        prev_clip = _get_clipboard()
        try:
            self._click_control(auto, target_edit, invoke_first=False)
            time.sleep(0.15)
            auto.SendKeys("{Ctrl}a{Back}")
            time.sleep(0.1)
            _set_clipboard(folder_path)
            time.sleep(0.08)
            auto.SendKeys("{Ctrl}v")
            time.sleep(0.2)
            auto.SendKeys("{Enter}")
            time.sleep(0.4)
            if confirm_btn is not None:
                self._click_control(auto, confirm_btn, invoke_first=True)
                time.sleep(0.4)
            return True
        finally:
            _set_clipboard(prev_clip)

    def _prepare_workspace_sync(
        self,
        auto: Any,
        folder_path: str = "",
        new_chat: bool = True,
        inject_protocol: bool = False,
        protocol_prompt: str = "",
    ) -> dict[str, Any]:
        """
        One-click automation for Desktop Gemini:
          1. Open / focus Gemini.exe
          2. Optionally start a New Chat
          3. Switch to Task Mode (任务) so folder-chip becomes available
          4. Mount target local folder (matches recent folder-menu-item first, else adds via #32770 dialog)
          5. Optionally inject Bridge Studio protocol prompt
        """
        t0 = time.time()
        steps: list[str] = []
        if auto is None:
            return {"ok": False, "error": "uiautomation not installed", "steps": steps}

        self._open_or_focus_sync(auto)
        win = self._find_gemini_window(auto)
        if win is None:
            return {"ok": False, "error": "Desktop Gemini window not found", "steps": steps}
        self._bring_to_front(win)
        steps.append("focused_gemini")

        if new_chat:
            nc_btn = self._find_first_button(
                auto, win, names=NEW_CHAT_NAMES, control_types=("HyperlinkControl", "ButtonControl")
            )
            if nc_btn is not None and self._click_control(auto, nc_btn, invoke_first=False):
                time.sleep(1.1)
                steps.append("new_chat")

        # Ensure Task Mode is active (indicated by folder-chip button presence)
        folder_btn = self._find_first_button(
            auto, win, names=FOLDER_CHIP_NAMES, cls_substr="folder-chip", control_types=("ButtonControl",)
        )
        if folder_btn is None:
            task_btn = self._find_first_button(
                auto, win, names=TASK_MODE_NAMES, control_types=("ButtonControl",)
            )
            if task_btn is not None:
                self._click_control(auto, task_btn, invoke_first=True)
                time.sleep(1.1)
                steps.append("switched_task_mode")
                folder_btn = self._find_first_button(
                    auto, win, names=FOLDER_CHIP_NAMES, cls_substr="folder-chip", control_types=("ButtonControl",)
                )
        else:
            steps.append("already_task_mode")

        # Mount folder if requested
        target_clean = os.path.normpath(folder_path).strip() if folder_path else ""
        target_name = os.path.basename(target_clean).lower() if target_clean else ""
        mounted_ok = False

        if target_clean:
            cur_st = self._inspect_window_sync(auto)
            cur_folders = [str(f).lower() for f in (cur_st.get("connected_folders") or [])]
            if any(target_name in f for f in cur_folders):
                mounted_ok = True
                steps.append(f"already_mounted:{target_name}")
            elif folder_btn is not None:
                self._click_control(auto, folder_btn, invoke_first=False)
                time.sleep(0.9)
                steps.append("opened_folder_menu")

                # Fast path: pick from recent folder-menu-item list
                recent_match = None
                for ctrl, _ in auto.WalkControl(win, maxDepth=36):
                    try:
                        if ctrl.ControlTypeName != "ListItemControl":
                            continue
                        cls = str(ctrl.ClassName or "")
                        nm = str(ctrl.Name or "").strip()
                        if "folder-menu-item" not in cls or not _is_visible(_rect_tuple(ctrl), 8):
                            continue
                        nm_low = nm.lower()
                        if target_name and (nm_low.startswith(target_name + " ") or nm_low == target_name or f"\\{target_name}" in nm_low):
                            recent_match = ctrl
                            break
                    except Exception:
                        continue

                if recent_match is not None:
                    self._click_control(auto, recent_match, invoke_first=False)
                    time.sleep(0.8)
                    steps.append(f"selected_recent_folder:{target_name}")
                    mounted_ok = True
                else:
                    # Fallback path: click "添加新文件夹" and drive Win32 #32770 folder dialog
                    add_btn = self._find_first_button(
                        auto, win, names=ADD_FOLDER_NAMES, cls_substr="add-folder-item", control_types=("ButtonControl",)
                    )
                    if add_btn is not None:
                        self._click_control(auto, add_btn, invoke_first=False)
                        time.sleep(0.8)
                        if self._select_folder_in_win_dialog(auto, target_clean):
                            time.sleep(0.8)
                            steps.append(f"added_folder_dialog:{target_name}")
                            mounted_ok = True
                        else:
                            steps.append("folder_dialog_failed")
                    else:
                        steps.append("add_folder_button_not_found")
                # Dismiss menu if still open
                auto.SendKeys("{Esc}")
                time.sleep(0.25)
            else:
                steps.append("folder_chip_not_found")

        # Optional protocol injection
        proto_res: dict[str, Any] | None = None
        if inject_protocol and protocol_prompt.strip():
            proto_res = self._send_prompt_sync(auto, protocol_prompt.strip(), wait=False, timeout_s=35.0)
            steps.append("injected_protocol" if proto_res.get("ok") else "inject_protocol_failed")

        final_status = self._inspect_window_sync(auto)
        final_folders = final_status.get("connected_folders") or []
        if target_name and any(target_name in str(f).lower() for f in final_folders):
            mounted_ok = True

        ok = (not target_clean or mounted_ok) and (not inject_protocol or bool((proto_res or {}).get("ok")))
        return {
            "ok": ok,
            "elapsed_s": round(time.time() - t0, 2),
            "steps": steps,
            "mounted_folder": target_clean,
            "mounted_ok": mounted_ok,
            "status": final_status,
            "protocol_result": proto_res,
            "error": "" if ok else f"Workspace preparation incomplete: steps={steps}",
        }

    # ------------------------------------------------------------------
    # Public Async API
    # ------------------------------------------------------------------
    async def get_status(self, force: bool = False) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        if self._busy_locked:
            return {
                "running": True,
                "title": "Gemini (busy)",
                "model": "",
                "connected_folders": [],
                "is_generating": False,
                "permission_prompts": [],
                "busy_locked": True,
            }
        now = time.monotonic()
        if (
            not force
            and self._status_cache is not None
            and (now - self._status_cache_ts) < self._status_cache_ttl_s
        ):
            return dict(self._status_cache)
        async with self._get_async_lock():
            st = await loop.run_in_executor(self._executor, self._run_sta, self._inspect_window_sync)
            self._status_cache = dict(st)
            self._status_cache_ts = time.monotonic()
            return st

    async def open_or_focus(self) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        self.invalidate_status_cache()
        async with self._get_async_lock():
            self._busy_locked = True
            try:
                st = await loop.run_in_executor(self._executor, self._run_sta, self._open_or_focus_sync)
                self._status_cache = dict(st)
                self._status_cache_ts = time.monotonic()
                return st
            finally:
                self._busy_locked = False

    async def wait_idle(self, timeout_s: float = 120.0) -> dict[str, Any]:
        deadline = time.time() + max(1.0, float(timeout_s))
        last: dict[str, Any] = {"running": False, "is_generating": False, "busy_locked": False}
        while time.time() < deadline:
            last = await self.get_status(force=True)
            if not last.get("running"):
                return last
            if not last.get("is_generating") and not last.get("busy_locked"):
                return last
            await asyncio.sleep(1.5)
        return last

    async def send_prompt(
        self,
        prompt: str,
        wait: bool = True,
        timeout_s: float = 300.0,
        keep_draft: bool = False,
    ) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        self.invalidate_status_cache()
        async with self._get_async_lock():
            self._busy_locked = True
            try:
                return await loop.run_in_executor(
                    self._executor,
                    self._run_sta,
                    self._send_prompt_sync,
                    prompt,
                    wait,
                    timeout_s,
                    keep_draft,
                )
            finally:
                self._busy_locked = False
                self.invalidate_status_cache()

    async def read_latest(self) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        async with self._get_async_lock():
            self._busy_locked = True
            try:
                return await loop.run_in_executor(self._executor, self._run_sta, self._read_latest_sync)
            finally:
                self._busy_locked = False

    async def prepare_workspace(
        self,
        folder_path: str = "",
        new_chat: bool = True,
        inject_protocol: bool = False,
        protocol_prompt: str = "",
    ) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        self.invalidate_status_cache()
        async with self._get_async_lock():
            self._busy_locked = True
            try:
                res = await loop.run_in_executor(
                    self._executor,
                    self._run_sta,
                    self._prepare_workspace_sync,
                    folder_path,
                    new_chat,
                    inject_protocol,
                    protocol_prompt,
                )
                if isinstance(res.get("status"), dict):
                    self._status_cache = dict(res["status"])
                    self._status_cache_ts = time.monotonic()
                return res
            finally:
                self._busy_locked = False
