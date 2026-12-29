"""Persistent configuration manager backed by state/settings.json."""

from __future__ import annotations

import copy
import json
import os
import re
import threading
from pathlib import Path
from typing import Any

from .safety import DEFAULT_DANGER_RULES

DEFAULT_SETTINGS: dict[str, Any] = {
    "port": 8765,
    "watcher_interval_s": 1.0,
    "executor_interval_s": 1.0,
    "auto_wake_enabled": True,
    "wake_busy_timeout_s": 120,
    "wake_template": "看结果：任务 {task_id} 已完成（{status}），请读取 outbox/LATEST_RESULT.md 继续下一步。",
    "agent_cmd": "agy -p",
    "allow_duplicates": False,
    "default_timeout_s": 600,
    "danger_rules": DEFAULT_DANGER_RULES,
    "whitelist": [],
}


class SettingsManager:
    def __init__(self, root_dir: Path) -> None:
        self.root_dir = Path(root_dir)
        self.state_dir = self.root_dir / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.settings_path = self.state_dir / "settings.json"
        self._lock = threading.Lock()
        self._data: dict[str, Any] = self._load_or_init()

    def _merge_defaults(self, raw: dict[str, Any]) -> dict[str, Any]:
        merged = copy.deepcopy(DEFAULT_SETTINGS)
        for k, v in raw.items():
            if k == "danger_rules" and isinstance(v, list):
                merged["danger_rules"] = copy.deepcopy(v)
            else:
                merged[k] = v
        return merged

    def _load_or_init(self) -> dict[str, Any]:
        if self.settings_path.is_file():
            try:
                raw = json.loads(self.settings_path.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict):
                    merged = self._merge_defaults(raw)
                    # Backfill newly introduced defaults on disk
                    if set(merged.keys()) != set(raw.keys()):
                        self._write_atomic(merged)
                    return merged
            except Exception:
                pass
        defaults = copy.deepcopy(DEFAULT_SETTINGS)
        self._write_atomic(defaults)
        return defaults

    def _write_atomic(self, data: dict[str, Any]) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.settings_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.settings_path)

    def get(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._data)

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise ValueError("Settings payload must be a JSON object")
        with self._lock:
            updated = copy.deepcopy(self._data)
            for key, val in patch.items():
                if key == "port":
                    updated["port"] = max(1024, min(65535, int(val)))
                elif key in ("watcher_interval_s", "executor_interval_s"):
                    updated[key] = max(0.1, min(60.0, float(val)))
                elif key in ("wake_busy_timeout_s", "default_timeout_s"):
                    updated[key] = max(5, min(7200, int(val)))
                elif key in ("auto_wake_enabled", "allow_duplicates"):
                    updated[key] = bool(val)
                elif key in ("wake_template", "agent_cmd"):
                    updated[key] = str(val)
                elif key == "danger_rules" and isinstance(val, list):
                    cleaned_rules: list[dict[str, Any]] = []
                    for idx, r in enumerate(val):
                        if not isinstance(r, dict):
                            continue
                        pat = str(r.get("pattern") or "").strip()
                        if pat:
                            try:
                                re.compile(pat, flags=re.IGNORECASE)
                            except re.error as exc:
                                label = str(r.get("label") or pat)
                                raise ValueError(f"规则「{label}」正则表达式无效: {exc}") from exc
                        cleaned_rules.append(
                            {
                                "id": str(r.get("id") or f"rule_{idx + 1}"),
                                "pattern": pat,
                                "label": str(r.get("label") or pat or f"Rule {idx + 1}"),
                                "enabled": bool(r.get("enabled", True)),
                            }
                        )
                    updated["danger_rules"] = cleaned_rules
                elif key == "whitelist" and isinstance(val, list):
                    updated["whitelist"] = [str(x) for x in val if str(x).strip()]
                else:
                    updated[key] = val

            self._data = updated
            self._write_atomic(updated)
            return copy.deepcopy(self._data)
