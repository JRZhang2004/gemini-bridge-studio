"""Antigravity SessionStart Hook for Gemini Bridge Studio.

Runs on every new `agy` conversation startup (timeout <= 2s, strictly fail-open):
  - Probes local Bridge Studio (`http://127.0.0.1:<port>/api/health`, 0.4s timeout).
  - If running: injects live service/queue status and Desktop Gemini delegation reminder
    so `agy` automatically knows it can offload long/coding tasks to Desktop Gemini.
  - If offline: injects a lightweight 1-line pointer with the studio launcher path.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent


def _emit(obj: dict) -> None:
    sys.stdout.buffer.write(json.dumps(obj, ensure_ascii=False).encode("utf-8"))
    sys.stdout.buffer.flush()


def _load_port() -> int:
    settings_path = ROOT_DIR / "state" / "settings.json"
    if settings_path.is_file():
        try:
            data = json.loads(settings_path.read_text(encoding="utf-8-sig"))
            return int(data.get("port") or 8765)
        except Exception:
            pass
    return 8765


def _probe_health(port: int) -> dict | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=0.45) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return None
    return None


def main() -> int:
    try:
        # Consume stdin payload cleanly per Antigravity hook contract
        if not sys.stdin.isatty():
            _ = sys.stdin.buffer.read()
    except Exception:
        pass

    port = _load_port()
    health = _probe_health(port)
    url = f"http://127.0.0.1:{port}"

    if health and health.get("ok"):
        svcs = health.get("services") or {}
        cnt = health.get("counts") or {}
        on_list = [k for k in ("watcher", "executor", "auto_wake") if svcs.get(k)]
        svc_str = "/".join(on_list) if on_list else "paused"
        blocked = int(cnt.get("blocked") or 0)
        blocked_hint = f"（注意有 {blocked} 条高危拦截待审）" if blocked > 0 else ""
        msg = (
            f"[Gemini Bridge Studio 在线] 本地协作中枢运行于 {url}（后台服务: {svc_str}；"
            f"已完成 {cnt.get('done', 0)}，拦截 {blocked}）{blocked_hint}。"
            "默认主动分工规则：凡预计新建/重写 ≥3 个文件或 ≥200 行代码、或属于独立前端/动画组件/长文档/深度调研任务时，"
            f"优先主动先查 `GET {url}/api/gemini/status`（未启动调 `/api/gemini/open`，未挂目录调 `POST {url}/api/gemini/prepare-workspace` 自动切任务模式并挂目录），"
            f"再通过 `POST {url}/api/gemini/send` 派给桌面 Gemini 并行完成（就算无需挂目录也可生成完整代码后回读落盘，勿因未挂目录直接退回本地自写）；"
            "仅在单文件小改、修小 Bug 或桌面端正在生成中时直接本地完成。"
        )
    else:
        launcher = ROOT_DIR / "launch_studio.pyw"
        msg = (
            f"[Gemini Bridge Studio 可用] 本机已安装桌面 Gemini 自动化协作中枢（目录 `{ROOT_DIR}`），"
            f"当前服务未启动；如需把长任务或大块编码并行外包给桌面 Gemini，可先拉起 `{launcher}` "
            "或直接调用 `desktop-gemini-bridge` 技能。"
        )

    _emit({"injectSteps": [{"systemMessage": {"systemMessage": msg}}]})
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        _emit({})
        raise SystemExit(0)
