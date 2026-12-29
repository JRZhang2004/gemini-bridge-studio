"""Configurable safety guard and SHA-256 hashing utilities."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

# Default 10 high-risk rules (ported from watcher.py with structured IDs)
DEFAULT_DANGER_RULES: list[dict[str, Any]] = [
    {
        "id": "rm_root",
        "pattern": r"\brm\s+-rf\s+(/|~|\*|[a-zA-Z]:\\)",
        "label": "Recursive root/wildcard deletion",
        "enabled": True,
    },
    {
        "id": "del_drive",
        "pattern": r"\bdel\s+/[sS]\s+/[qQ]\s+[a-zA-Z]:\\",
        "label": "Force delete drive path",
        "enabled": True,
    },
    {
        "id": "remove_item_drive",
        "pattern": r"\bremove-item\b.*-recurse.*-force.*[a-zA-Z]:\\$",
        "label": "Force recursive drive deletion",
        "enabled": True,
    },
    {
        "id": "format_disk",
        "pattern": r"\bformat\s+[a-zA-Z]:",
        "label": "Disk format command",
        "enabled": True,
    },
    {
        "id": "diskpart",
        "pattern": r"\bdiskpart\b",
        "label": "Disk partitioning command",
        "enabled": True,
    },
    {
        "id": "system_power",
        "pattern": r"\bshutdown\b|\breboot\b",
        "label": "System power command",
        "enabled": True,
    },
    {
        "id": "reg_delete",
        "pattern": r"\breg\s+delete\b",
        "label": "Registry deletion",
        "enabled": True,
    },
    {
        "id": "git_force_push",
        "pattern": r"\bgit\s+push\b.*--force",
        "label": "Force git push",
        "enabled": True,
    },
    {
        "id": "sql_drop",
        "pattern": r"\bdrop\s+(database|table)\b",
        "label": "Database drop statement",
        "enabled": True,
    },
    {
        "id": "prod_publish",
        "pattern": r"--mode\s+publish\b",
        "label": "Production publish without manual confirmation",
        "enabled": True,
    },
]


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def scan_dangerous(
    text: str,
    rules: list[dict[str, Any]] | None = None,
    whitelist: list[str] | None = None,
) -> list[dict[str, str]]:
    """Scan command text against enabled danger regex rules."""
    active_rules = rules if rules is not None else DEFAULT_DANGER_RULES
    wl = [w.strip() for w in (whitelist or []) if w and w.strip()]

    # Remove whitelisted substrings before scanning
    cleaned = text
    for token in wl:
        cleaned = cleaned.replace(token, "")

    hits: list[dict[str, str]] = []
    for rule in active_rules:
        if not rule.get("enabled", True):
            continue
        pat = str(rule.get("pattern") or "").strip()
        if not pat:
            continue
        try:
            if re.search(pat, cleaned, flags=re.IGNORECASE):
                hits.append(
                    {
                        "id": str(rule.get("id") or "custom"),
                        "label": str(rule.get("label") or pat),
                        "pattern": pat,
                    }
                )
        except re.error:
            # Skip malformed user-edited regex rather than crashing watcher
            continue
    return hits


def inspect_task_content(
    kind: str,
    content: str,
    rules: list[dict[str, Any]] | None = None,
    whitelist: list[str] | None = None,
) -> tuple[bool, str, list[dict[str, str]], dict[str, Any] | None]:
    """
    Validate and scan task file content.
    Returns: (is_safe, block_reason, hits, parsed_json_or_none)
    """
    parsed: dict[str, Any] | None = None
    inspect_text = content

    if kind == "json":
        try:
            obj = json.loads(content)
            if not isinstance(obj, dict):
                return False, "JSON 根节点必须为对象 (dict)", [], None
            parsed = obj
            cmds = obj.get("commands") or []
            if isinstance(cmds, str):
                cmds = [cmds]
            inspect_text = "\n".join(str(c) for c in cmds)
        except Exception as exc:
            return False, f"JSON 解析失败: `{exc}`", [], None

    hits = scan_dangerous(inspect_text, rules=rules, whitelist=whitelist)
    if hits:
        summary = "; ".join(f"{h['label']} (`{h['pattern']}`)" for h in hits)
        return False, f"命中高危安全规则: {summary}", hits, parsed

    return True, "", [], parsed
