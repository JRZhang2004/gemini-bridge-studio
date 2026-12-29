"""SQLite WAL ledger for tasks, real-time logs, and Desktop Gemini history."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from .safety import file_sha256

MAX_LOGS_RETAINED = 2000


def utc_now_iso() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class BridgeStore:
    def __init__(self, root_dir: Path) -> None:
        self.root_dir = Path(root_dir)
        self.state_dir = self.root_dir / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "bridge.db"
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    filename TEXT,
                    kind TEXT,
                    title TEXT,
                    status TEXT,
                    cwd TEXT,
                    payload TEXT,
                    result_md TEXT,
                    exit_code INTEGER,
                    duration_s REAL,
                    sha256 TEXT,
                    block_reason TEXT,
                    created_at TEXT,
                    updated_at TEXT
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT,
                    level TEXT,
                    source TEXT,
                    task_id TEXT,
                    message TEXT
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS gemini_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT,
                    direction TEXT,
                    prompt TEXT,
                    reply TEXT,
                    elapsed_s REAL,
                    status TEXT
                )
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_tasks_updated ON tasks(updated_at DESC);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_logs_source ON logs(source);")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------
    # Tasks CRUD
    # ------------------------------------------------------------------
    def upsert_task(self, task: dict[str, Any]) -> dict[str, Any]:
        now = utc_now_iso()
        task_id = str(task["task_id"])
        with self._lock:
            cur = self._conn.cursor()
            existing = cur.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            base = dict(existing) if existing else {}
            merged = {
                "task_id": task_id,
                "filename": task.get("filename", base.get("filename", "")),
                "kind": task.get("kind", base.get("kind", "json")),
                "title": task.get("title", base.get("title", task_id)),
                "status": task.get("status", base.get("status", "inbox")),
                "cwd": task.get("cwd", base.get("cwd", "")),
                "payload": task.get("payload", base.get("payload", "")),
                "result_md": task.get("result_md", base.get("result_md", "")),
                "exit_code": task.get("exit_code", base.get("exit_code")),
                "duration_s": task.get("duration_s", base.get("duration_s")),
                "sha256": task.get("sha256", base.get("sha256", "")),
                "block_reason": task.get("block_reason", base.get("block_reason", "")),
                "created_at": task.get("created_at") or base.get("created_at") or now,
                "updated_at": task.get("updated_at") or now,
            }
            cur.execute(
                """
                INSERT INTO tasks (
                    task_id, filename, kind, title, status, cwd, payload,
                    result_md, exit_code, duration_s, sha256, block_reason,
                    created_at, updated_at
                ) VALUES (
                    :task_id, :filename, :kind, :title, :status, :cwd, :payload,
                    :result_md, :exit_code, :duration_s, :sha256, :block_reason,
                    :created_at, :updated_at
                )
                ON CONFLICT(task_id) DO UPDATE SET
                    filename = excluded.filename,
                    kind = excluded.kind,
                    title = excluded.title,
                    status = excluded.status,
                    cwd = excluded.cwd,
                    payload = excluded.payload,
                    result_md = excluded.result_md,
                    exit_code = excluded.exit_code,
                    duration_s = excluded.duration_s,
                    sha256 = excluded.sha256,
                    block_reason = excluded.block_reason,
                    updated_at = excluded.updated_at
                """,
                merged,
            )
            self._conn.commit()
            return merged

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            return dict(row) if row else None

    def list_tasks(
        self,
        status: str | None = None,
        q: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status and status.strip():
            s = status.strip().lower()
            if s == "queue":
                s = "queued"
            clauses.append("status = ?")
            params.append(s)
        if q and q.strip():
            like = f"%{q.strip()}%"
            clauses.append("(task_id LIKE ? OR title LIKE ? OR filename LIKE ? OR block_reason LIKE ?)")
            params.extend([like, like, like, like])

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT task_id, filename, kind, title, status, cwd, exit_code,
                   duration_s, sha256, block_reason, created_at, updated_at
            FROM tasks
            {where}
            ORDER BY updated_at DESC, rowid DESC
            LIMIT ?
        """
        params.append(max(1, min(500, int(limit))))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def count_by_status(self) -> dict[str, int]:
        counts = {"inbox": 0, "queue": 0, "running": 0, "done": 0, "blocked": 0, "failed": 0}
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM tasks GROUP BY status"
            ).fetchall()
            for r in rows:
                st = str(r["status"] or "")
                if st == "queued":
                    counts["queue"] += int(r["cnt"])
                elif st in counts:
                    counts[st] += int(r["cnt"])
        return counts

    def recover_stale_running(self) -> int:
        """Mark orphaned 'running' tasks as failed after an unexpected server restart."""
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                UPDATE tasks
                SET status = 'failed',
                    exit_code = COALESCE(exit_code, 130),
                    result_md = CASE
                        WHEN result_md IS NULL OR result_md = '' THEN '服务重启前任务被中断，可点击重跑。'
                        ELSE result_md
                    END,
                    updated_at = ?
                WHERE status = 'running'
                """,
                (now,),
            )
            recovered = cur.rowcount or 0
            self._conn.commit()
            return recovered

    def delete_task(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            cur = self._conn.cursor()
            row = cur.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not row:
                return None
            cur.execute("DELETE FROM tasks WHERE task_id = ?", (task_id,))
            self._conn.commit()
            return dict(row)

    def purge_tasks(self, statuses: list[str]) -> list[dict[str, Any]]:
        allowed = [s.strip().lower() for s in statuses if s.strip().lower() in {"done", "failed", "blocked"}]
        if not allowed:
            return []
        placeholders = ",".join("?" for _ in allowed)
        with self._lock:
            cur = self._conn.cursor()
            rows = cur.execute(
                f"SELECT * FROM tasks WHERE status IN ({placeholders})",
                allowed,
            ).fetchall()
            deleted = [dict(r) for r in rows]
            if deleted:
                cur.execute(f"DELETE FROM tasks WHERE status IN ({placeholders})", allowed)
                self._conn.commit()
            return deleted

    # ------------------------------------------------------------------
    # Logs CRUD (auto-pruned to latest 2000 rows)
    # ------------------------------------------------------------------
    def add_log(
        self,
        source: str,
        message: str,
        level: str = "INFO",
        task_id: str | None = None,
    ) -> dict[str, Any]:
        ts = utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                INSERT INTO logs (ts, level, source, task_id, message)
                VALUES (?, ?, ?, ?, ?)
                """,
                (ts, level.upper(), source, task_id or "", message),
            )
            row_id = int(cur.lastrowid or 0)
            if row_id % 100 == 0:
                cur.execute(
                    """
                    DELETE FROM logs
                    WHERE id NOT IN (
                        SELECT id FROM logs ORDER BY id DESC LIMIT ?
                    )
                    """,
                    (MAX_LOGS_RETAINED,),
                )
            self._conn.commit()
            return {
                "id": row_id,
                "ts": ts,
                "level": level.upper(),
                "source": source,
                "task_id": task_id or "",
                "message": message,
            }

    def list_logs(self, limit: int = 200, source: str | None = None) -> list[dict[str, Any]]:
        lim = max(1, min(2000, int(limit)))
        with self._lock:
            if source and source.strip():
                rows = self._conn.execute(
                    "SELECT * FROM logs WHERE source = ? ORDER BY id DESC LIMIT ?",
                    (source.strip().lower(), lim),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM logs ORDER BY id DESC LIMIT ?",
                    (lim,),
                ).fetchall()
        # Return chronological order for UI log tailing
        return [dict(r) for r in reversed(rows)]

    def clear_logs(self) -> int:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("DELETE FROM logs")
            cleared = cur.rowcount or 0
            self._conn.commit()
            return cleared

    # ------------------------------------------------------------------
    # Desktop Gemini History CRUD
    # ------------------------------------------------------------------
    def add_gemini_history(
        self,
        direction: str,
        prompt: str,
        reply: str = "",
        elapsed_s: float = 0.0,
        status: str = "ok",
    ) -> dict[str, Any]:
        ts = utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                INSERT INTO gemini_history (ts, direction, prompt, reply, elapsed_s, status)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (ts, direction, prompt, reply, round(float(elapsed_s), 2), status),
            )
            row_id = int(cur.lastrowid or 0)
            self._conn.commit()
            return {
                "id": row_id,
                "ts": ts,
                "direction": direction,
                "prompt": prompt,
                "reply": reply,
                "elapsed_s": round(float(elapsed_s), 2),
                "status": status,
            }

    def list_gemini_history(self, limit: int = 50) -> list[dict[str, Any]]:
        lim = max(1, min(500, int(limit)))
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM gemini_history ORDER BY id DESC LIMIT ?",
                (lim,),
            ).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Lazy Sync of Existing Folders on Startup
    # ------------------------------------------------------------------
    def sync_existing_folders(self) -> int:
        """Lazily import existing legacy task files from done/failed/blocked/queue/inbox."""
        outbox_dir = self.root_dir / "outbox"
        folder_map = [
            ("done", "done"),
            ("failed", "failed"),
            ("blocked", "blocked"),
            ("queue", "queued"),
            ("inbox", "inbox"),
        ]
        imported = 0
        for folder_name, status in folder_map:
            folder = self.root_dir / folder_name
            if not folder.is_dir():
                continue
            for p in sorted(folder.iterdir(), key=lambda x: x.stat().st_mtime if x.is_file() else 0):
                if not p.is_file():
                    continue
                suffix = p.suffix.lower()
                if suffix not in (".json", ".md") or p.name.startswith(".") or p.name.endswith(".tmp"):
                    continue

                kind = "json" if suffix == ".json" else "md"
                try:
                    content = p.read_text(encoding="utf-8-sig", errors="replace")
                except Exception:
                    continue

                task_id = p.stem
                title = p.stem
                cwd = ""
                if kind == "json":
                    try:
                        obj = json.loads(content)
                        if isinstance(obj, dict):
                            task_id = str(obj.get("id") or p.stem)
                            title = str(obj.get("title") or task_id)
                            cwd = str(obj.get("cwd") or "")
                    except Exception:
                        pass

                # Avoid colliding on duplicate task_ids in blocked/done archives
                if self.get_task(task_id) is not None:
                    continue

                result_md = ""
                if outbox_dir.is_dir():
                    for cand in (
                        outbox_dir / f"{task_id}_result.md",
                        outbox_dir / f"{p.stem}_result.md",
                        outbox_dir / f"{p.stem}_watcher.md",
                    ):
                        if cand.is_file():
                            try:
                                result_md = cand.read_text(encoding="utf-8", errors="replace")
                            except Exception:
                                pass
                            break

                mtime_str = dt.datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
                try:
                    digest = file_sha256(p)
                except Exception:
                    digest = ""

                self.upsert_task(
                    {
                        "task_id": task_id,
                        "filename": p.name,
                        "kind": kind,
                        "title": title,
                        "status": status,
                        "cwd": cwd,
                        "payload": content,
                        "result_md": result_md,
                        "exit_code": 0 if status == "done" else (1 if status == "failed" else None),
                        "duration_s": None,
                        "sha256": digest,
                        "block_reason": "历史拦截记录" if status == "blocked" else "",
                        "created_at": mtime_str,
                        "updated_at": mtime_str,
                    }
                )
                imported += 1
        return imported
