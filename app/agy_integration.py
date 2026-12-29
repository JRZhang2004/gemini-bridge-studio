"""
Idempotent, reversible Antigravity (`agy`) global auto-integration manager.

When a user freshly downloads Gemini Bridge Studio and runs it once (or runs
`install_agy_integration.py`), this module safely registers:
  1. A clearly fenced marker block in `~/.gemini/config/GEMINI.md` (preserving all user rules)
  2. A standalone `"gemini-bridge-studio"` SessionStart hook in `~/.gemini/config/hooks.json`
     (preserving all existing hook groups such as `global-experience-loop`)
So every future `agy` conversation anywhere on the machine automatically knows how to
collaborate with Desktop Gemini via Bridge Studio without explicit user reminders.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

MARKER_START = "<!-- GEMINI_BRIDGE_STUDIO_START -->"
MARKER_END = "<!-- GEMINI_BRIDGE_STUDIO_END -->"
HOOK_GROUP_NAME = "gemini-bridge-studio"


def _agy_config_dir() -> Path:
    home = Path(os.environ.get("USERPROFILE") or str(Path.home()))
    return home / ".gemini" / "config"


def _build_rule_block(root_dir: Path, port: int) -> str:
    root_str = str(root_dir.resolve())
    url = f"http://127.0.0.1:{port}"
    return "\n".join(
        [
            MARKER_START,
            "## 桌面 Gemini 自动协作中枢（Gemini Bridge Studio · 自动注入）",
            "",
            f"本机已部署 **Gemini Bridge Studio**（项目路径：`{root_str}`，Web 控制台与 API：`{url}`），用于将重体力任务**主动分工**给桌面版 Google Gemini（消耗包月订阅额度，零额外 API 费）：",
            "",
            "- **默认主动派单阈值（满足任一条件即优先拆给桌面 Gemini，无需等用户开口提醒）**：",
            "  1. 预计新建或大幅重写 **≥ 3 个文件** 或 **≥ 200 行代码**；",
            "  2. 属于**独立功能模块、前端/UI 页面、Remotion 动画组件、长文档起草或深度调研**；",
            "  3. 可并行拆分（`agy` 负责架构、接口联调、运行测试与视觉验收，桌面 Gemini 并行写大块代码或草稿）。",
            "- **目录未挂载时的强制动作（不再以此为借口退回本地自写）**：",
            f"  1. 需要桌面端直接改多文件但 `connected_folders` 未含目标目录时，直接调用 `POST {url}/api/gemini/prepare-workspace`（`{{\"folder\": \"<目标目录>\", \"new_chat\": true, \"inject_protocol\": true}}`）自动切「任务模式」并挂载目录；",
            f"  2. 若仅需生成大段新代码/脚本/长文案，即使未挂载目录也应调用 `POST {url}/api/gemini/send`（`{{\"prompt\": \"...\", \"wait\": true, \"timeout_s\": 360}}`）让桌面端生成完整内容，再由 `agy` 读取回传落盘并验收。",
            "- **一律本地直接完成（不要弹桌面窗口打扰）**：单文件小修小补、修几行 Bug、环境/依赖排错、交互式终端调试，或桌面端正忙（`is_generating=true`）时。",
            f"- **标准派单流程**：开工前先 `GET {url}/api/gemini/status` 核对 `running=true` 且 `is_generating=false` → 未启动先 `POST {url}/api/gemini/open` → 未挂目录先 `POST {url}/api/gemini/prepare-workspace` → 再 `POST {url}/api/gemini/send` 派单并回收 Markdown 汇报；需跑验证命令时调用 `POST {url}/api/tasks` 投递本地安全队列（`inbox/`）。",
            f"- **兜底方式**：若 `{url}` 未启动，可先拉起 `{root_str}\\run_studio.py` 或按 `desktop-gemini-bridge` 技能直接调用 UIA 脚本。",
            MARKER_END,
        ]
    )


def _hook_command(root_dir: Path, python_exe: str | None = None) -> str:
    py = python_exe or sys.executable
    hook_script = str((root_dir.resolve() / "app" / "agy_hook.py"))
    return f"{py} -I {hook_script}"


def get_agy_integration_status(
    root_dir: Path | str,
    port: int = 8765,
    config_dir: Path | str | None = None,
) -> dict[str, Any]:
    root = Path(root_dir).resolve()
    cfg_dir = Path(config_dir) if config_dir is not None else _agy_config_dir()
    gemini_md = cfg_dir / "GEMINI.md"
    hooks_json = cfg_dir / "hooks.json"

    agy_detected = cfg_dir.is_dir()
    rule_installed = False
    rule_path_match = False
    if gemini_md.is_file():
        txt = gemini_md.read_text(encoding="utf-8-sig", errors="replace")
        if MARKER_START in txt and MARKER_END in txt:
            rule_installed = True
            rule_path_match = str(root) in txt

    hook_installed = False
    hook_path_match = False
    if hooks_json.is_file():
        try:
            hooks = json.loads(hooks_json.read_text(encoding="utf-8-sig"))
            grp = hooks.get(HOOK_GROUP_NAME)
            if isinstance(grp, dict) and grp.get("enabled"):
                hook_installed = True
                cmds = [item.get("command", "") for item in (grp.get("SessionStart") or []) if isinstance(item, dict)]
                hook_path_match = any(str(root / "app" / "agy_hook.py") in c for c in cmds)
        except Exception:
            pass

    return {
        "agy_detected": agy_detected,
        "config_dir": str(cfg_dir),
        "rule_installed": rule_installed,
        "rule_path_match": rule_path_match,
        "hook_installed": hook_installed,
        "hook_path_match": hook_path_match,
        "fully_synced": agy_detected and rule_installed and rule_path_match and hook_installed and hook_path_match,
    }


def install_agy_integration(
    root_dir: Path | str,
    port: int = 8765,
    python_exe: str | None = None,
    create_if_missing: bool = False,
    config_dir: Path | str | None = None,
) -> dict[str, Any]:
    root = Path(root_dir).resolve()
    cfg_dir = Path(config_dir) if config_dir is not None else _agy_config_dir()
    if not cfg_dir.is_dir():
        if not create_if_missing:
            return {"ok": False, "skipped": True, "reason": f"Antigravity config dir not found: {cfg_dir}"}
        cfg_dir.mkdir(parents=True, exist_ok=True)

    # 1. Idempotently upsert marker block in ~/.gemini/config/GEMINI.md
    gemini_md = cfg_dir / "GEMINI.md"
    block = _build_rule_block(root, port)
    existing_md = gemini_md.read_text(encoding="utf-8-sig", errors="replace") if gemini_md.is_file() else ""
    pattern = re.compile(re.escape(MARKER_START) + r".*?" + re.escape(MARKER_END), flags=re.DOTALL)
    if pattern.search(existing_md):
        new_md = pattern.sub(lambda _m: block, existing_md)
    else:
        sep = "\n\n" if existing_md.strip() else ""
        new_md = existing_md.rstrip() + sep + block + "\n"
    tmp_md = gemini_md.with_suffix(".md.tmp")
    tmp_md.write_text(new_md, encoding="utf-8")
    os.replace(tmp_md, gemini_md)

    # 2. Idempotently merge hook group into ~/.gemini/config/hooks.json
    hooks_json = cfg_dir / "hooks.json"
    hooks_data: dict[str, Any] = {}
    if hooks_json.is_file():
        try:
            parsed = json.loads(hooks_json.read_text(encoding="utf-8-sig"))
            if isinstance(parsed, dict):
                hooks_data = parsed
        except Exception:
            hooks_data = {}

    hooks_data[HOOK_GROUP_NAME] = {
        "enabled": True,
        "SessionStart": [
            {
                "type": "command",
                "command": _hook_command(root, python_exe=python_exe),
                "timeout": 4,
            }
        ],
    }
    tmp_hooks = hooks_json.with_suffix(".json.tmp")
    tmp_hooks.write_text(json.dumps(hooks_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_hooks, hooks_json)

    st = get_agy_integration_status(root, port=port, config_dir=cfg_dir)
    return {"ok": True, "status": st}


def uninstall_agy_integration(
    root_dir: Path | str | None = None,
    port: int = 8765,
    config_dir: Path | str | None = None,
) -> dict[str, Any]:
    cfg_dir = Path(config_dir) if config_dir is not None else _agy_config_dir()
    gemini_md = cfg_dir / "GEMINI.md"
    hooks_json = cfg_dir / "hooks.json"

    if gemini_md.is_file():
        txt = gemini_md.read_text(encoding="utf-8-sig", errors="replace")
        pattern = re.compile(r"\n*" + re.escape(MARKER_START) + r".*?" + re.escape(MARKER_END) + r"\n*", flags=re.DOTALL)
        cleaned = pattern.sub("\n\n", txt).strip() + "\n"
        tmp_md = gemini_md.with_suffix(".md.tmp")
        tmp_md.write_text(cleaned, encoding="utf-8")
        os.replace(tmp_md, gemini_md)

    if hooks_json.is_file():
        try:
            hooks_data = json.loads(hooks_json.read_text(encoding="utf-8-sig"))
            if isinstance(hooks_data, dict) and HOOK_GROUP_NAME in hooks_data:
                del hooks_data[HOOK_GROUP_NAME]
                tmp_hooks = hooks_json.with_suffix(".json.tmp")
                tmp_hooks.write_text(json.dumps(hooks_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                os.replace(tmp_hooks, hooks_json)
        except Exception:
            pass

    root = Path(root_dir).resolve() if root_dir else Path(__file__).resolve().parent.parent
    return {"ok": True, "status": get_agy_integration_status(root, port=port, config_dir=cfg_dir)}
