"""
Async orchestrator for Gemini Bridge Studio v1.0:
  - Watcher service (inbox/ -> safety scan & dedup -> queue/ or blocked/)
  - Streaming Executor service (queue/ -> real-time stdout/stderr -> outbox/ & done/|failed/)
  - Debounced Auto-Wake service (internal event trigger -> UIA wait_idle -> send wake prompt)
  - WebSocket event broadcaster & manual approval / replay / cancel controls
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any

from . import __version__
from .config import SettingsManager
from .safety import file_sha256, inspect_task_content
from .store import BridgeStore
from .uia_client import GeminiUIAClient


class BridgeEngine:
    def __init__(
        self,
        root_dir: Path,
        settings: SettingsManager,
        store: BridgeStore,
        uia: GeminiUIAClient,
    ) -> None:
        self.root_dir = Path(root_dir)
        self.settings = settings
        self.store = store
        self.uia = uia

        self.inbox_dir = self.root_dir / "inbox"
        self.queue_dir = self.root_dir / "queue"
        self.outbox_dir = self.root_dir / "outbox"
        self.done_dir = self.root_dir / "done"
        self.blocked_dir = self.root_dir / "blocked"
        self.failed_dir = self.root_dir / "failed"
        self.state_dir = self.root_dir / "state"
        self.seen_file = self.state_dir / "seen_hashes.json"

        self.ensure_dirs()
        self._seen_hashes: set[str] = self._load_seen_hashes()

        self._started_at = time.time()
        self._watcher_task: asyncio.Task[None] | None = None
        self._executor_task: asyncio.Task[None] | None = None
        self._auto_wake_running: bool = False
        self._pending_wake_handle: asyncio.Task[None] | None = None

        self._running_task_id: str | None = None
        self._running_proc: asyncio.subprocess.Process | None = None
        self._cancel_requested: bool = False

        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    # ------------------------------------------------------------------
    # Directory & Dedup Helpers
    # ------------------------------------------------------------------
    def ensure_dirs(self) -> None:
        for d in (
            self.inbox_dir,
            self.queue_dir,
            self.outbox_dir,
            self.done_dir,
            self.blocked_dir,
            self.failed_dir,
            self.state_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

    def _load_seen_hashes(self) -> set[str]:
        if not self.seen_file.is_file():
            return set()
        try:
            data = json.loads(self.seen_file.read_text(encoding="utf-8"))
            return set(data if isinstance(data, list) else [])
        except Exception:
            return set()

    def _save_seen_hashes(self) -> None:
        tmp = self.seen_file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(sorted(self._seen_hashes)[-500:], indent=2), encoding="utf-8")
        os.replace(tmp, self.seen_file)

    # ------------------------------------------------------------------
    # WebSocket Pub/Sub & Logging
    # ------------------------------------------------------------------
    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(q)

    async def broadcast(self, event_type: str, data: dict[str, Any]) -> None:
        payload = {"type": event_type, "data": data}
        stale: list[asyncio.Queue[dict[str, Any]]] = []
        for q in list(self._subscribers):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                    q.put_nowait(payload)
                except Exception:
                    stale.append(q)
            except Exception:
                stale.append(q)
        for q in stale:
            self._subscribers.discard(q)

    async def emit_log(
        self,
        source: str,
        message: str,
        level: str = "INFO",
        task_id: str | None = None,
    ) -> dict[str, Any]:
        entry = self.store.add_log(source=source, message=message, level=level, task_id=task_id)
        await self.broadcast("log", entry)
        return entry

    # ------------------------------------------------------------------
    # Service Lifecycle Controls
    # ------------------------------------------------------------------
    @property
    def watcher_running(self) -> bool:
        return self._watcher_task is not None and not self._watcher_task.done()

    @property
    def executor_running(self) -> bool:
        return self._executor_task is not None and not self._executor_task.done()

    @property
    def auto_wake_running(self) -> bool:
        return self._auto_wake_running

    async def start_watcher(self) -> None:
        if not self.watcher_running:
            self._watcher_task = asyncio.create_task(self._watcher_loop(), name="bridge-watcher")
            await self.emit_log("watcher", "Watcher service started")
            await self.broadcast("state", self.get_health())

    async def stop_watcher(self) -> None:
        if self._watcher_task and not self._watcher_task.done():
            self._watcher_task.cancel()
            try:
                await self._watcher_task
            except asyncio.CancelledError:
                pass
        self._watcher_task = None
        await self.emit_log("watcher", "Watcher service stopped")
        await self.broadcast("state", self.get_health())

    async def start_executor(self) -> None:
        if not self.executor_running:
            self._executor_task = asyncio.create_task(self._executor_loop(), name="bridge-executor")
            await self.emit_log("executor", "Executor service started")
            await self.broadcast("state", self.get_health())

    async def stop_executor(self) -> None:
        if self._executor_task and not self._executor_task.done():
            self._executor_task.cancel()
            try:
                await self._executor_task
            except asyncio.CancelledError:
                pass
        self._executor_task = None
        await self.emit_log("executor", "Executor service stopped")
        await self.broadcast("state", self.get_health())

    async def start_auto_wake(self) -> None:
        self._auto_wake_running = True
        await self.emit_log("wake", "Auto-Wake service enabled")
        await self.broadcast("state", self.get_health())

    async def stop_auto_wake(self) -> None:
        self._auto_wake_running = False
        if self._pending_wake_handle and not self._pending_wake_handle.done():
            self._pending_wake_handle.cancel()
        self._pending_wake_handle = None
        await self.emit_log("wake", "Auto-Wake service disabled")
        await self.broadcast("state", self.get_health())

    async def start_all(self) -> None:
        await self.start_watcher()
        await self.start_executor()
        if self.settings.get().get("auto_wake_enabled", True):
            await self.start_auto_wake()

    async def stop_all(self) -> None:
        await self.stop_auto_wake()
        await self.stop_watcher()
        await self.stop_executor()

    async def control_service(self, name: str, action: str) -> dict[str, Any]:
        name = name.lower().strip()
        action = action.lower().strip()
        if action not in ("start", "stop"):
            raise ValueError(f"Unsupported action: {action}")
        if name == "all":
            await (self.start_all() if action == "start" else self.stop_all())
        elif name == "watcher":
            await (self.start_watcher() if action == "start" else self.stop_watcher())
        elif name == "executor":
            await (self.start_executor() if action == "start" else self.stop_executor())
        elif name == "auto_wake":
            await (self.start_auto_wake() if action == "start" else self.stop_auto_wake())
        else:
            raise ValueError(f"Unknown service: {name}")
        return self.get_health()

    def get_health(self) -> dict[str, Any]:
        counts = self.store.count_by_status()
        return {
            "ok": True,
            "version": __version__,
            "root_dir": str(self.root_dir.resolve()),
            "uptime_s": round(time.time() - self._started_at, 1),
            "services": {
                "watcher": self.watcher_running,
                "executor": self.executor_running,
                "auto_wake": self.auto_wake_running,
            },
            "counts": counts,
            "running_task_id": self._running_task_id,
        }

    def get_latest_outbox(self) -> dict[str, Any]:
        latest = self.outbox_dir / "LATEST_RESULT.md"
        if not latest.is_file():
            return {"mtime": "", "content": ""}
        mtime = dt.datetime.fromtimestamp(latest.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        content = latest.read_text(encoding="utf-8", errors="replace")
        return {"mtime": mtime, "content": content}

    # ------------------------------------------------------------------
    # Outbox Writers
    # ------------------------------------------------------------------
    def _write_atomic_text(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)

    def _write_watcher_notice(self, task_id: str, filename: str, status: str, reason: str) -> str:
        now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        stem = Path(filename).stem
        md = "\n".join(
            [
                f"# Watcher Notice: {filename}",
                "",
                f"- **Task ID**: `{task_id}`",
                f"- **Time**: {now}",
                f"- **Status**: {status}",
                f"- **Reason**: {reason}",
                "",
                "请人工检查任务内容，确认安全后在控制台点击「放行」进入队列。",
                "",
            ]
        )
        self._write_atomic_text(self.outbox_dir / f"{stem}_watcher.md", md)
        self._write_atomic_text(self.outbox_dir / "LATEST_RESULT.md", md)
        return md

    def _write_executor_result(self, task_id: str, title: str, ok: bool, body_md: str) -> str:
        now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        md = "\n".join(
            [
                f"# Executor Result: {title}",
                "",
                f"- **Task ID**: `{task_id}`",
                f"- **Finished**: {now}",
                f"- **Status**: {'✅ PASS' if ok else '❌ FAILED'}",
                "",
                body_md.strip(),
                "",
            ]
        )
        self._write_atomic_text(self.outbox_dir / f"{task_id}_result.md", md)
        self._write_atomic_text(self.outbox_dir / "LATEST_RESULT.md", md)
        return md

    # ------------------------------------------------------------------
    # Watcher Loop
    # ------------------------------------------------------------------
    async def _watcher_loop(self) -> None:
        while True:
            try:
                cfg = self.settings.get()
                interval = float(cfg.get("watcher_interval_s", 1.0))
                files = sorted(
                    [
                        f
                        for f in self.inbox_dir.iterdir()
                        if f.is_file()
                        and f.suffix.lower() in {".json", ".md"}
                        and not f.name.startswith(".")
                        and not f.name.endswith(".tmp")
                    ],
                    key=lambda p: p.stat().st_mtime,
                )
                for f in files:
                    await self._process_inbox_file(f, cfg)
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self.emit_log("watcher", f"Watcher loop error: {exc}", level="ERROR")
                await asyncio.sleep(1.0)

    async def _process_inbox_file(self, path: Path, cfg: dict[str, Any]) -> None:
        # Size stability check
        try:
            s1 = path.stat().st_size
            await asyncio.sleep(0.15)
            s2 = path.stat().st_size
            if s1 != s2 or s2 <= 0:
                return
            digest = file_sha256(path)
            content = path.read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            return
        except Exception as exc:
            await self.emit_log("watcher", f"Failed reading {path.name}: {exc}", level="ERROR")
            return

        kind = "json" if path.suffix.lower() == ".json" else "md"
        task_id = path.stem
        title = path.stem
        cwd = ""
        bypass_dedup = False

        if kind == "json":
            try:
                parsed_pre = json.loads(content)
                if isinstance(parsed_pre, dict):
                    task_id = str(parsed_pre.get("id") or path.stem)
                    title = str(parsed_pre.get("title") or task_id)
                    cwd = str(parsed_pre.get("cwd") or "")
                    bypass_dedup = bool(parsed_pre.get("bypass_dedup", False))
            except Exception:
                pass

        allow_dups = bool(cfg.get("allow_duplicates", False)) or bypass_dedup
        if not allow_dups and digest in self._seen_hashes:
            stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
            dst = self.blocked_dir / f"{stamp}_dup_{path.name}"
            shutil.move(str(path), str(dst))
            reason = f"相同内容哈希 `{digest[:12]}` 已处理过，防止重复执行。"
            notice = self._write_watcher_notice(task_id, path.name, "⏭️ SKIPPED (DUPLICATE)", reason)
            rec = self.store.upsert_task(
                {
                    "task_id": task_id,
                    "filename": dst.name,
                    "kind": kind,
                    "title": title,
                    "status": "blocked",
                    "cwd": cwd,
                    "payload": content,
                    "result_md": notice,
                    "sha256": digest,
                    "block_reason": reason,
                }
            )
            await self.emit_log("watcher", f"SKIPPED duplicate {path.name} -> blocked/{dst.name}", level="WARN", task_id=task_id)
            await self.broadcast("task", rec)
            await self.broadcast("state", self.get_health())
            return

        is_safe, block_reason, _hits, _parsed = inspect_task_content(
            kind=kind,
            content=content,
            rules=cfg.get("danger_rules"),
            whitelist=cfg.get("whitelist"),
        )
        if not is_safe:
            stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
            dst = self.blocked_dir / f"{stamp}_blocked_{path.name}"
            shutil.move(str(path), str(dst))
            notice = self._write_watcher_notice(task_id, path.name, "🛑 BLOCKED (SAFETY GUARD)", block_reason)
            rec = self.store.upsert_task(
                {
                    "task_id": task_id,
                    "filename": dst.name,
                    "kind": kind,
                    "title": title,
                    "status": "blocked",
                    "cwd": cwd,
                    "payload": content,
                    "result_md": notice,
                    "sha256": digest,
                    "block_reason": block_reason,
                }
            )
            await self.emit_log("watcher", f"BLOCKED {path.name}: {block_reason}", level="WARN", task_id=task_id)
            await self.broadcast("task", rec)
            await self.broadcast("state", self.get_health())
            return

        # Safe -> move into queue/
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:18]
        dst = self.queue_dir / f"{stamp}_{path.name}"
        shutil.move(str(path), str(dst))
        self._seen_hashes.add(digest)
        self._save_seen_hashes()

        rec = self.store.upsert_task(
            {
                "task_id": task_id,
                "filename": dst.name,
                "kind": kind,
                "title": title,
                "status": "queued",
                "cwd": cwd,
                "payload": content,
                "sha256": digest,
                "block_reason": "",
            }
        )
        await self.emit_log("watcher", f"QUEUED {path.name} -> queue/{dst.name}", task_id=task_id)
        await self.broadcast("task", rec)
        await self.broadcast("state", self.get_health())

    # ------------------------------------------------------------------
    # Streaming Executor Loop
    # ------------------------------------------------------------------
    async def _executor_loop(self) -> None:
        while True:
            try:
                cfg = self.settings.get()
                interval = float(cfg.get("executor_interval_s", 1.0))
                queued = sorted(
                    [
                        f
                        for f in self.queue_dir.iterdir()
                        if f.is_file() and f.suffix.lower() in {".json", ".md"}
                    ],
                    key=lambda p: p.name,
                )
                if queued:
                    await self._execute_queue_file(queued[0], cfg)
                else:
                    await asyncio.sleep(interval)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self.emit_log("executor", f"Executor loop error: {exc}", level="ERROR")
                await asyncio.sleep(1.0)

    async def _run_streaming_command(
        self,
        cmd: str,
        cwd: Path,
        timeout_s: int,
        task_id: str,
    ) -> tuple[int, str, str, float]:
        t0 = time.time()
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"

        if os.name == "nt":
            argv = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", cmd]
        else:
            argv = ["bash", "-lc", cmd]

        creationflags = getattr(os, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            creationflags=creationflags,
        )
        self._running_proc = proc

        stdout_lines: list[str] = []
        stderr_lines: list[str] = []

        async def _pump(stream: asyncio.StreamReader | None, bucket: list[str], level: str) -> None:
            if stream is None:
                return
            while True:
                raw = await stream.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                bucket.append(line)
                if line:
                    await self.emit_log("executor", line, level=level, task_id=task_id)

        pump_out = asyncio.create_task(_pump(proc.stdout, stdout_lines, "INFO"))
        pump_err = asyncio.create_task(_pump(proc.stderr, stderr_lines, "WARN"))

        try:
            rc = await asyncio.wait_for(proc.wait(), timeout=timeout_s)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            await proc.wait()
            stderr_lines.append(f"Timed out after {timeout_s}s")
            rc = 124
        finally:
            await asyncio.gather(pump_out, pump_err, return_exceptions=True)
            self._running_proc = None

        return rc, "\n".join(stdout_lines).strip(), "\n".join(stderr_lines).strip(), time.time() - t0

    async def _execute_queue_file(self, task_file: Path, cfg: dict[str, Any]) -> None:
        kind = "json" if task_file.suffix.lower() == ".json" else "md"
        content = task_file.read_text(encoding="utf-8-sig", errors="replace")
        default_timeout = int(cfg.get("default_timeout_s", 600))

        task_id = task_file.stem
        title = task_file.stem
        cwd = self.root_dir
        timeout_s = default_timeout
        commands: list[str] = []
        stop_on_error = True

        if kind == "json":
            spec = json.loads(content)
            task_id = str(spec.get("id") or task_file.stem)
            title = str(spec.get("title") or task_id)
            cand_cwd = Path(spec.get("cwd") or self.root_dir)
            cwd = cand_cwd if cand_cwd.is_dir() else self.root_dir
            timeout_s = int(spec.get("timeout_s") or default_timeout)
            raw_cmds = spec.get("commands") or []
            commands = [str(raw_cmds)] if isinstance(raw_cmds, str) else [str(c) for c in raw_cmds]
            stop_on_error = bool(spec.get("stop_on_error", True))
        else:
            agent_cmd = str(cfg.get("agent_cmd") or "agy -p")
            commands = [
                f'{agent_cmd} "请严格按任务文档 {task_file.resolve()} 的要求执行，完成后简明汇报结果。"'
            ]

        self._running_task_id = task_id
        self._cancel_requested = False
        running_rec = self.store.upsert_task(
            {
                "task_id": task_id,
                "filename": task_file.name,
                "kind": kind,
                "title": title,
                "status": "running",
                "cwd": str(cwd),
                "payload": content,
            }
        )
        await self.emit_log("executor", f"START [{kind.upper()}] {title}", task_id=task_id)
        await self.broadcast("task", running_rec)
        await self.broadcast("state", self.get_health())

        t_all = time.time()
        ok = True
        last_rc = 0
        parts: list[str] = []

        for idx, cmd in enumerate(commands, 1):
            if self._cancel_requested:
                ok = False
                last_rc = 130
                parts.append(f"## Step {idx}: `CANCELLED`\nCancelled by user before start.\n")
                break

            await self.emit_log("executor", f"[{idx}/{len(commands)}] $ {cmd}", task_id=task_id)
            rc, out, err, elapsed = await self._run_streaming_command(cmd, cwd, timeout_s, task_id)
            last_rc = rc
            if self._cancel_requested:
                ok = False
                tag = f"CANCELLED (rc={rc})"
            else:
                tag = "OK" if rc == 0 else f"FAILED (rc={rc})"

            parts.append(f"## Step {idx}: `{tag}` ({elapsed:.1f}s)\n```powershell\n{cmd}\n```")
            if out:
                parts.append(f"**stdout:**\n```text\n{out[-5000:]}\n```")
            if err:
                parts.append(f"**stderr:**\n```text\n{err[-3000:]}\n```")
            parts.append("")

            if rc != 0 or self._cancel_requested:
                ok = False
                if stop_on_error or self._cancel_requested:
                    break

        total_dur = round(time.time() - t_all, 2)
        result_md = self._write_executor_result(task_id, title, ok, "\n".join(parts))

        target_dir = self.done_dir if ok else self.failed_dir
        archived = target_dir / task_file.name
        if task_file.exists():
            shutil.move(str(task_file), str(archived))

        final_status = "done" if ok else "failed"
        self._running_task_id = None
        done_rec = self.store.upsert_task(
            {
                "task_id": task_id,
                "filename": archived.name,
                "kind": kind,
                "title": title,
                "status": final_status,
                "cwd": str(cwd),
                "payload": content,
                "result_md": result_md,
                "exit_code": last_rc,
                "duration_s": total_dur,
            }
        )
        await self.emit_log(
            "executor",
            f"FINISH {task_id} -> {final_status.upper()} ({total_dur}s, rc={last_rc})",
            level="INFO" if ok else "ERROR",
            task_id=task_id,
        )
        await self.broadcast("task", done_rec)
        await self.broadcast("state", self.get_health())

        # Internal debounced auto-wake (no external file-polling race!)
        self._schedule_auto_wake(task_id, "✅ PASS" if ok else "❌ FAILED")

    # ------------------------------------------------------------------
    # Debounced Auto-Wake
    # ------------------------------------------------------------------
    def _schedule_auto_wake(self, task_id: str, status_label: str) -> None:
        if not self._auto_wake_running:
            return
        if not self.settings.get().get("auto_wake_enabled", True):
            return
        if self._pending_wake_handle and not self._pending_wake_handle.done():
            self._pending_wake_handle.cancel()
        self._pending_wake_handle = asyncio.create_task(
            self._run_debounced_wake(task_id, status_label),
            name=f"auto-wake-{task_id}",
        )

    async def _run_debounced_wake(self, task_id: str, status_label: str) -> None:
        try:
            await asyncio.sleep(0.6)
            cfg = self.settings.get()
            if not self._auto_wake_running or not cfg.get("auto_wake_enabled", True):
                return
            busy_timeout = float(cfg.get("wake_busy_timeout_s", 120))
            tpl = str(
                cfg.get("wake_template")
                or "看结果：任务 {task_id} 已完成（{status}），请读取 outbox/LATEST_RESULT.md 继续下一步。"
            )
            try:
                msg = tpl.format(task_id=task_id, status=status_label)
            except Exception:
                msg = tpl.replace("{task_id}", task_id).replace("{status}", status_label)

            await self.emit_log("wake", f"Checking Desktop Gemini idle before waking for {task_id}...", task_id=task_id)
            st = await self.uia.wait_idle(timeout_s=busy_timeout)
            if not st.get("running"):
                await self.emit_log("wake", "Desktop Gemini not running; skipped auto-wake.", level="WARN", task_id=task_id)
                return
            if st.get("is_generating"):
                await self.emit_log("wake", "Desktop Gemini still generating; skipped auto-wake.", level="WARN", task_id=task_id)
                return

            res = await self.uia.send_prompt(msg, wait=False, timeout_s=35.0)
            hist = self.store.add_gemini_history(
                direction="outbound",
                prompt=msg,
                reply="",
                elapsed_s=float(res.get("elapsed_s", 0.0)),
                status="auto_wake_sent" if res.get("ok") else f"error: {res.get('error', '')}",
            )
            await self.emit_log(
                "wake",
                f"Auto-wake {'sent' if res.get('ok') else 'failed'} for {task_id}",
                level="INFO" if res.get("ok") else "WARN",
                task_id=task_id,
            )
            await self.broadcast("gemini", {"event": "auto_wake", "record": hist, "result": res})
        except asyncio.CancelledError:
            return
        except Exception as exc:
            await self.emit_log("wake", f"Auto-wake exception: {exc}", level="ERROR", task_id=task_id)

    # ------------------------------------------------------------------
    # Manual API Actions: Submit, Approve, Replay, Cancel
    # ------------------------------------------------------------------
    async def submit_task(self, body: dict[str, Any]) -> dict[str, Any]:
        kind = str(body.get("kind") or "json").lower().strip()
        if kind not in ("json", "md"):
            raise ValueError("kind must be 'json' or 'md'")

        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:18]
        task_id = str(body.get("id") or f"task_{stamp}").strip()
        # Sanitize filename stem
        safe_id = "".join(c if (c.isalnum() or c in "-_") else "_" for c in task_id)
        title = str(body.get("title") or task_id).strip()

        if kind == "json":
            cmds = body.get("commands")
            if isinstance(cmds, str):
                cmds = [cmds]
            if not isinstance(cmds, list) or not cmds:
                raise ValueError("JSON task requires non-empty 'commands' list")
            payload_obj: dict[str, Any] = {
                "id": task_id,
                "title": title,
                "cwd": str(body.get("cwd") or self.root_dir),
                "timeout_s": int(body.get("timeout_s") or self.settings.get().get("default_timeout_s", 600)),
                "stop_on_error": bool(body.get("stop_on_error", True)),
                "commands": [str(c) for c in cmds],
            }
            if body.get("bypass_dedup"):
                payload_obj["bypass_dedup"] = True
            content = json.dumps(payload_obj, ensure_ascii=False, indent=2)
            filename = f"{safe_id}.json"
        else:
            md_text = str(body.get("markdown") or "").strip()
            if not md_text:
                raise ValueError("Markdown task requires non-empty 'markdown' content")
            content = md_text
            filename = f"{safe_id}.md"

        dst = self.inbox_dir / filename
        tmp = self.inbox_dir / f"{filename}.tmp"
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, dst)

        rec = self.store.upsert_task(
            {
                "task_id": task_id,
                "filename": filename,
                "kind": kind,
                "title": title,
                "status": "inbox",
                "cwd": str(body.get("cwd") or self.root_dir),
                "payload": content,
            }
        )
        await self.emit_log("system", f"Submitted task {task_id} -> inbox/{filename}", task_id=task_id)
        await self.broadcast("task", rec)
        await self.broadcast("state", self.get_health())
        return rec

    async def approve_blocked(self, task_id: str) -> dict[str, Any]:
        rec = self.store.get_task(task_id)
        if not rec:
            raise FileNotFoundError(f"Task not found: {task_id}")
        if rec.get("status") != "blocked":
            raise ValueError(f"Task {task_id} is not blocked (status={rec.get('status')})")

        src = self.blocked_dir / str(rec.get("filename") or "")
        if not src.is_file():
            # Fallback scan by task_id substring in blocked/
            matches = [p for p in self.blocked_dir.iterdir() if p.is_file() and task_id in p.name]
            if not matches:
                raise FileNotFoundError(f"Blocked file missing on disk for {task_id}")
            src = matches[0]

        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:18]
        dst = self.queue_dir / f"{stamp}_approved_{src.name}"
        shutil.move(str(src), str(dst))

        updated = self.store.upsert_task(
            {
                "task_id": task_id,
                "filename": dst.name,
                "status": "queued",
                "block_reason": "人工审批放行",
            }
        )
        await self.emit_log("system", f"APPROVED blocked task {task_id} -> queue/{dst.name}", level="WARN", task_id=task_id)
        await self.broadcast("task", updated)
        await self.broadcast("state", self.get_health())
        return updated

    async def replay_task(self, task_id: str) -> dict[str, Any]:
        rec = self.store.get_task(task_id)
        if not rec:
            raise FileNotFoundError(f"Task not found: {task_id}")

        kind = str(rec.get("kind") or "json")
        payload = str(rec.get("payload") or "")
        if not payload:
            # Try reading archived file from done/failed/blocked
            fname = str(rec.get("filename") or "")
            for d in (self.done_dir, self.failed_dir, self.blocked_dir):
                cand = d / fname
                if cand.is_file():
                    payload = cand.read_text(encoding="utf-8-sig", errors="replace")
                    break
        if not payload:
            raise ValueError(f"No payload available to replay task {task_id}")

        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        new_id = f"{task_id}_replay_{stamp}"

        if kind == "json":
            spec = json.loads(payload)
            spec["id"] = new_id
            spec["bypass_dedup"] = True
            return await self.submit_task(
                {
                    "id": new_id,
                    "title": spec.get("title") or new_id,
                    "kind": "json",
                    "cwd": spec.get("cwd") or str(self.root_dir),
                    "timeout_s": spec.get("timeout_s") or 600,
                    "stop_on_error": spec.get("stop_on_error", True),
                    "commands": spec.get("commands") or [],
                    "bypass_dedup": True,
                }
            )
        return await self.submit_task(
            {
                "id": new_id,
                "title": rec.get("title") or new_id,
                "kind": "md",
                "markdown": payload,
                "bypass_dedup": True,
            }
        )

    async def cancel_running_task(self, task_id: str | None = None) -> dict[str, Any]:
        if not self._running_task_id:
            return {"ok": False, "message": "No task is currently running"}
        if task_id and task_id != self._running_task_id:
            return {"ok": False, "message": f"Task {task_id} is not currently running (running={self._running_task_id})"}

        self._cancel_requested = True
        proc = self._running_proc
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        await self.emit_log("executor", f"Cancel requested for running task {self._running_task_id}", level="WARN", task_id=self._running_task_id)
        return {"ok": True, "cancelled_task_id": self._running_task_id}

    def _remove_task_files(self, rec: dict[str, Any]) -> None:
        fname = str(rec.get("filename") or "").strip()
        if fname:
            for d in (self.done_dir, self.failed_dir, self.blocked_dir, self.inbox_dir, self.queue_dir):
                cand = d / fname
                if cand.is_file():
                    try:
                        cand.unlink()
                    except OSError:
                        pass
        sha = str(rec.get("sha256") or "").strip()
        if sha and sha in self._seen_hashes:
            self._seen_hashes.discard(sha)
            self._save_seen_hashes()

    async def delete_task(self, task_id: str) -> dict[str, Any]:
        rec = self.store.get_task(task_id)
        if not rec:
            raise FileNotFoundError(f"Task not found: {task_id}")
        if rec.get("status") == "running" or self._running_task_id == task_id:
            raise ValueError(f"Cannot delete running task: {task_id}")
        deleted = self.store.delete_task(task_id)
        if deleted:
            self._remove_task_files(deleted)
        await self.emit_log("system", f"Deleted task {task_id}", task_id=task_id)
        await self.broadcast("state", self.get_health())
        return {"ok": True, "deleted_task_id": task_id}

    async def purge_tasks(self, statuses: list[str] | None = None) -> dict[str, Any]:
        target_statuses = statuses if statuses else ["done", "failed", "blocked"]
        deleted_rows = self.store.purge_tasks(target_statuses)
        for rec in deleted_rows:
            self._remove_task_files(rec)
        await self.emit_log("system", f"Purged {len(deleted_rows)} tasks ({','.join(target_statuses)})")
        await self.broadcast("state", self.get_health())
        return {"ok": True, "deleted": len(deleted_rows), "statuses": target_statuses}

    async def clear_logs(self) -> dict[str, Any]:
        cleared = self.store.clear_logs()
        await self.broadcast("logs_cleared", {"cleared": cleared})
        return {"ok": True, "cleared": cleared}
