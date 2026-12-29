#!/usr/bin/env python3
"""
Gemini Folder Bridge (Zero-API-Cost Local Task Runner)

把桌面端 Gemini 的订阅额度，通过「本地文件夹通信桥」接进你的电脑：
  1. 你在桌面端 Gemini 里聊需求，Gemini 把任务文件写进 `inbox/`
  2. 本脚本每 2 秒监听 `inbox/`：
     - 收到 `*.json`：直接按顺序执行确定的本地命令（零额外 Token）
     - 收到 `*.md`  ：把任务文档喂给本机 CLI Agent（如 opencode）自动执行
  3. 执行日志与结果写回 `outbox/LATEST_RESULT.md`，原任务归档到 `done/`
  4. 你只需回 Gemini 一句「看结果」，闭环继续下一轮

零第三方依赖，仅使用 Python 标准库。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent
INBOX_DIR = ROOT_DIR / "inbox"
OUTBOX_DIR = ROOT_DIR / "outbox"
DONE_DIR = ROOT_DIR / "done"


def ensure_dirs() -> None:
    for d in (INBOX_DIR, OUTBOX_DIR, DONE_DIR):
        d.mkdir(parents=True, exist_ok=True)


def write_result(task_id: str, title: str, ok: bool, body_md: str) -> Path:
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    header = [
        f"# Task Result: {title}",
        "",
        f"- **Task ID**: `{task_id}`",
        f"- **Finished**: {now}",
        f"- **Status**: {'✅ PASS' if ok else '❌ FAILED'}",
        "",
    ]
    text = "\n".join(header) + body_md.strip() + "\n"
    out_file = OUTBOX_DIR / f"{task_id}_result.md"
    out_file.write_text(text, encoding="utf-8")
    (OUTBOX_DIR / "LATEST_RESULT.md").write_text(text, encoding="utf-8")
    return out_file


def archive_task(task_file: Path, suffix: str = "") -> None:
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    name = f"{stamp}_{task_file.stem}{suffix}{task_file.suffix}"
    shutil.move(str(task_file), str(DONE_DIR / name))


def run_shell_cmd(cmd: str, cwd: Path, timeout_s: int, dry_run: bool) -> tuple[int, str, str, float]:
    if dry_run:
        return 0, f"[DRY-RUN] would run: {cmd}", "", 0.0
    t0 = time.time()
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    if os.name == "nt":
        proc_cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", cmd]
    else:
        proc_cmd = ["bash", "-lc", cmd]
    try:
        proc = subprocess.run(
            proc_cmd,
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


def handle_json_task(task_file: Path, dry_run: bool) -> None:
    try:
        spec: dict[str, Any] = json.loads(task_file.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        write_result(task_file.stem, f"Parse Error ({task_file.name})", False, f"```text\n{exc}\n```")
        archive_task(task_file, "_bad")
        return

    tid = str(spec.get("id") or task_file.stem)
    title = str(spec.get("title") or tid)
    cwd = Path(spec.get("cwd") or ROOT_DIR)
    if not cwd.is_dir():
        cwd = ROOT_DIR
    timeout_s = int(spec.get("timeout_s") or 300)
    commands = spec.get("commands") or []
    if isinstance(commands, str):
        commands = [commands]

    print(f"\n[JSON] >>> {title} ({task_file.name})", flush=True)
    ok = True
    parts: list[str] = []
    for i, cmd in enumerate(commands, 1):
        print(f"  [{i}/{len(commands)}] {cmd}", flush=True)
        rc, out, err, elapsed = run_shell_cmd(str(cmd), cwd, timeout_s, dry_run)
        tag = "OK" if rc == 0 else f"FAILED (rc={rc})"
        print(f"       -> {tag} ({elapsed:.1f}s)", flush=True)
        parts.append(f"## Step {i}: `{tag}` ({elapsed:.1f}s)\n```bash\n{cmd}\n```")
        if out:
            parts.append(f"**stdout:**\n```text\n{out[-4000:]}\n```")
        if err:
            parts.append(f"**stderr:**\n```text\n{err[-3000:]}\n```")
        parts.append("")
        if rc != 0:
            ok = False
            if spec.get("stop_on_error", True):
                break

    out_file = write_result(tid, title, ok, "\n".join(parts))
    archive_task(task_file)
    print(f"[JSON] <<< {'PASS' if ok else 'FAIL'} -> {out_file.name}", flush=True)


def handle_md_task(task_file: Path, agent_cmd: str, dry_run: bool) -> None:
    tid = task_file.stem
    instructions = task_file.read_text(encoding="utf-8-sig").strip()
    print(f"\n[MD-AGENT] >>> {task_file.name}", flush=True)

    if dry_run or not agent_cmd:
        note = (
            "## Mode: Markdown Agent Task (Preview)\n\n"
            f"- Configured agent command: `{agent_cmd or '(none)'}`\n"
            "- Received instructions:\n\n"
            f"```markdown\n{instructions[:3000]}\n```\n"
        )
        out_file = write_result(tid, f"Agent Task: {tid}", True, note)
        archive_task(task_file)
        print(f"[MD-AGENT] <<< Preview saved -> {out_file.name}", flush=True)
        return

    # Pass the task markdown file path cleanly to the local CLI agent (e.g. `opencode run`)
    full_cmd = f'{agent_cmd} "请严格按任务文档 {task_file.resolve()} 的要求执行，完成后简明汇报结果。"'
    rc, out, err, elapsed = run_shell_cmd(full_cmd, ROOT_DIR, timeout_s=600, dry_run=False)
    ok = rc == 0
    parts = [
        f"## Local Agent Execution (`{ 'OK' if ok else f'FAILED rc={rc}' }`, {elapsed:.1f}s)",
        f"```bash\n{full_cmd}\n```",
    ]
    if out:
        parts.append(f"**stdout:**\n```text\n{out[-5000:]}\n```")
    if err:
        parts.append(f"**stderr:**\n```text\n{err[-3000:]}\n```")

    out_file = write_result(tid, f"Agent Task: {tid}", ok, "\n\n".join(parts))
    archive_task(task_file)
    print(f"[MD-AGENT] <<< {'PASS' if ok else 'FAIL'} -> {out_file.name}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Zero-cost Gemini <-> Local PC Folder Bridge")
    parser.add_argument("--interval", type=float, default=2.0, help="Poll interval in seconds")
    parser.add_argument("--agent-cmd", default="opencode run", help="Local CLI agent command for *.md tasks")
    parser.add_argument("--dry-run", action="store_true", help="Print & record tasks without executing commands")
    parser.add_argument("--once", action="store_true", help="Process current inbox queue once and exit")
    args = parser.parse_args()

    ensure_dirs()
    print("=" * 56, flush=True)
    print("Gemini Folder Bridge STARTED", flush=True)
    print(f"  inbox/  : {INBOX_DIR}", flush=True)
    print(f"  outbox/ : {OUTBOX_DIR}", flush=True)
    print(f"  done/   : {DONE_DIR}", flush=True)
    print(f"  agent   : {args.agent_cmd}  (dry_run={args.dry_run})", flush=True)
    print("=" * 56, flush=True)

    try:
        while True:
            tasks = sorted(
                [
                    p for p in INBOX_DIR.iterdir()
                    if p.is_file()
                    and p.suffix.lower() in {".json", ".md"}
                    and not p.name.startswith(".")
                    and not p.name.endswith(".tmp")
                ],
                key=lambda p: p.stat().st_mtime,
            )
            for t in tasks:
                if t.suffix.lower() == ".json":
                    handle_json_task(t, args.dry_run)
                elif t.suffix.lower() == ".md":
                    handle_md_task(t, args.agent_cmd, args.dry_run)
            if args.once:
                break
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\nBridge stopped.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
