#!/usr/bin/env python3
"""
Gemini Folder Bridge — Executor (执行器)

独立于监控器进程，专心干重活：
  1. 按 FIFO 顺序从 `queue/` 取出已通过安全校验的任务
  2. 双轨执行：
     - `*.json`：直接执行确定性命令（PowerShell / Bash），零 Token 消耗
     - `*.md`  ：将任务文档交给本机 CLI Agent（默认 `opencode run`）执行
  3. 完整捕获 stdout / stderr / exit code / 耗时，写回 `outbox/LATEST_RESULT.md`
  4. 成功移入 `done/`，失败移入 `failed/`，任何单次崩盘都不会拖垮 `watcher.py`
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent
QUEUE_DIR = ROOT_DIR / "queue"
OUTBOX_DIR = ROOT_DIR / "outbox"
DONE_DIR = ROOT_DIR / "done"
FAILED_DIR = ROOT_DIR / "failed"


def ensure_dirs() -> None:
    for d in (QUEUE_DIR, OUTBOX_DIR, DONE_DIR, FAILED_DIR):
        d.mkdir(parents=True, exist_ok=True)


def write_result(task_id: str, title: str, ok: bool, body_md: str) -> Path:
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    text = "\n".join(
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
    out_file = OUTBOX_DIR / f"{task_id}_result.md"
    out_file.write_text(text, encoding="utf-8")
    (OUTBOX_DIR / "LATEST_RESULT.md").write_text(text, encoding="utf-8")
    return out_file


def archive_task(task_file: Path, ok: bool) -> Path:
    target_dir = DONE_DIR if ok else FAILED_DIR
    dst = target_dir / task_file.name
    shutil.move(str(task_file), str(dst))
    return dst


def run_shell(cmd: str, cwd: Path, timeout_s: int, dry_run: bool) -> tuple[int, str, str, float]:
    if dry_run:
        return 0, f"[DRY-RUN] {cmd}", "", 0.0
    t0 = time.time()
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    shell_cmd = (
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", cmd]
        if os.name == "nt"
        else ["bash", "-lc", cmd]
    )
    try:
        proc = subprocess.run(
            shell_cmd,
            cwd=str(cwd),
            text=True,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            env=env,
        )
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip(), time.time() - t0
    except subprocess.TimeoutExpired as exc:
        return 124, str(exc.stdout or "").strip(), f"Timed out after {timeout_s}s", time.time() - t0
    except Exception as exc:
        return 1, "", f"{type(exc).__name__}: {exc}", time.time() - t0


def exec_json(task_file: Path, dry_run: bool) -> None:
    spec: dict[str, Any] = json.loads(task_file.read_text(encoding="utf-8-sig"))
    tid = str(spec.get("id") or task_file.stem)
    title = str(spec.get("title") or tid)
    cwd = Path(spec.get("cwd") or ROOT_DIR)
    if not cwd.is_dir():
        cwd = ROOT_DIR
    timeout_s = int(spec.get("timeout_s") or 300)
    commands = spec.get("commands") or []
    if isinstance(commands, str):
        commands = [commands]

    print(f"\n[EXECUTOR:JSON] >>> {title}", flush=True)
    ok = True
    parts: list[str] = []
    for i, cmd in enumerate(commands, 1):
        print(f"  [{i}/{len(commands)}] {cmd}", flush=True)
        rc, out, err, elapsed = run_shell(str(cmd), cwd, timeout_s, dry_run)
        tag = "OK" if rc == 0 else f"FAILED (rc={rc})"
        print(f"       -> {tag} ({elapsed:.1f}s)", flush=True)
        parts.append(f"## Step {i}: `{tag}` ({elapsed:.1f}s)\n```powershell\n{cmd}\n```")
        if out:
            parts.append(f"**stdout:**\n```text\n{out[-5000:]}\n```")
        if err:
            parts.append(f"**stderr:**\n```text\n{err[-3000:]}\n```")
        parts.append("")
        if rc != 0:
            ok = False
            if spec.get("stop_on_error", True):
                break

    out_file = write_result(tid, title, ok, "\n".join(parts))
    dst = archive_task(task_file, ok)
    print(f"[EXECUTOR:JSON] <<< {'PASS' if ok else 'FAIL'} | out={out_file.name} | archived={dst.parent.name}/{dst.name}", flush=True)


def exec_md(task_file: Path, agent_cmd: str, dry_run: bool) -> None:
    tid = task_file.stem
    print(f"\n[EXECUTOR:AGENT] >>> {task_file.name}", flush=True)
    if dry_run:
        txt = task_file.read_text(encoding="utf-8-sig").strip()
        out_file = write_result(tid, f"Agent Task (DRY-RUN): {tid}", True, f"Agent: `{agent_cmd}`\n\n```markdown\n{txt[:3000]}\n```")
        dst = archive_task(task_file, True)
        print(f"[EXECUTOR:AGENT] <<< DRY-RUN | out={out_file.name} | archived={dst.parent.name}/{dst.name}", flush=True)
        return

    full_cmd = f'{agent_cmd} "请严格按任务文档 {task_file.resolve()} 的要求执行，完成后简明汇报结果。"'
    rc, out, err, elapsed = run_shell(full_cmd, ROOT_DIR, timeout_s=600, dry_run=False)
    ok = rc == 0
    parts = [
        f"## Local CLI Agent (`{'OK' if ok else f'FAILED rc={rc}'}`, {elapsed:.1f}s)",
        f"```powershell\n{full_cmd}\n```",
    ]
    if out:
        parts.append(f"**stdout:**\n```text\n{out[-5000:]}\n```")
    if err:
        parts.append(f"**stderr:**\n```text\n{err[-3000:]}\n```")
    out_file = write_result(tid, f"Agent Task: {tid}", ok, "\n\n".join(parts))
    dst = archive_task(task_file, ok)
    print(f"[EXECUTOR:AGENT] <<< {'PASS' if ok else 'FAIL'} | out={out_file.name} | archived={dst.parent.name}/{dst.name}", flush=True)


def main() -> int:
    p = argparse.ArgumentParser(description="Gemini Folder Bridge — Executor (执行器)")
    p.add_argument("--interval", type=float, default=1.0, help="Poll interval in seconds")
    p.add_argument("--agent-cmd", default="opencode run", help="Local CLI agent command for *.md tasks")
    p.add_argument("--dry-run", action="store_true", help="Simulate execution without running commands")
    p.add_argument("--once", action="store_true", help="Process current queue once and exit")
    args = p.parse_args()

    ensure_dirs()
    print("=" * 56, flush=True)
    print("EXECUTOR (执行器) STARTED", flush=True)
    print(f"  queue/  : {QUEUE_DIR}", flush=True)
    print(f"  outbox/ : {OUTBOX_DIR}", flush=True)
    print(f"  done/   : {DONE_DIR}", flush=True)
    print(f"  failed/ : {FAILED_DIR}", flush=True)
    print(f"  agent   : {args.agent_cmd}  (dry_run={args.dry_run})", flush=True)
    print("=" * 56, flush=True)

    try:
        while True:
            queued = sorted(
                [f for f in QUEUE_DIR.iterdir() if f.is_file() and f.suffix.lower() in {".json", ".md"}],
                key=lambda f: f.name,
            )
            for f in queued:
                try:
                    if f.suffix.lower() == ".json":
                        exec_json(f, args.dry_run)
                    else:
                        exec_md(f, args.agent_cmd, args.dry_run)
                except Exception as exc:
                    print(f"[EXECUTOR] ERROR on {f.name}: {exc}", flush=True)
                    write_result(f.stem, f"Executor Crash: {f.name}", False, f"```text\n{type(exc).__name__}: {exc}\n```")
                    archive_task(f, False)
            if args.once:
                break
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\n[EXECUTOR] Stopped.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
