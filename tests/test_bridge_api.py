"""Isolated end-to-end integration tests for Gemini Bridge Studio v1.0."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from aiohttp.test_utils import TestClient, TestServer

# Ensure project root is importable when running tests directly
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.agy_integration import (
    HOOK_GROUP_NAME,
    MARKER_END,
    MARKER_START,
    get_agy_integration_status,
    install_agy_integration,
    uninstall_agy_integration,
)
from app.server import create_app


class MockUIAClient:
    """Offline mock UIA client — never touches real Windows GUI or clipboard."""

    def __init__(self) -> None:
        self.sent_prompts: list[str] = []
        self.latest_reply = "Mock Gemini Markdown Reply **OK**"
        self.busy_locked = False

    def shutdown(self) -> None:
        return None

    async def get_status(self) -> dict[str, Any]:
        return {
            "running": True,
            "title": "Gemini - Mock Desktop",
            "model": "Gemini 2.5 Pro",
            "connected_folders": ["gemini_folder_bridge_demo"],
            "is_generating": False,
            "permission_prompts": [],
            "busy_locked": self.busy_locked,
        }

    async def open_or_focus(self) -> dict[str, Any]:
        st = await self.get_status()
        st["action"] = "focused"
        return st

    async def wait_idle(self, timeout_s: float = 120.0) -> dict[str, Any]:
        return await self.get_status()

    async def send_prompt(
        self,
        prompt: str,
        wait: bool = True,
        timeout_s: float = 300.0,
        keep_draft: bool = False,
    ) -> dict[str, Any]:
        self.sent_prompts.append(prompt)
        return {
            "ok": True,
            "reply": self.latest_reply if wait else "",
            "elapsed_s": 0.05,
            "status": "replied" if wait else "sent",
            "error": "",
        }

    async def read_latest(self) -> dict[str, Any]:
        return {"ok": True, "reply": self.latest_reply, "error": ""}

    async def prepare_workspace(
        self,
        folder_path: str = "",
        new_chat: bool = True,
        inject_protocol: bool = False,
        protocol_prompt: str = "",
    ) -> dict[str, Any]:
        if inject_protocol and protocol_prompt:
            self.sent_prompts.append(protocol_prompt)
        st = await self.get_status()
        return {
            "ok": True,
            "elapsed_s": 0.12,
            "steps": ["focused_gemini", "new_chat", "switched_task_mode", "selected_recent_folder"],
            "mounted_folder": folder_path,
            "mounted_ok": True,
            "status": st,
            "error": "",
        }


class TestBridgeStudioAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="bridge_studio_test_")
        self.tmp_root = Path(self._tmp.name)
        self.mock_uia = MockUIAClient()
        self.app = create_app(root_dir=self.tmp_root, uia_client=self.mock_uia, autostart=True)
        self.server = TestServer(self.app)
        self.client = TestClient(self.server)
        await self.client.start_server()

        # Speed up polling intervals for fast tests
        resp = await self.client.put(
            "/api/settings",
            json={"watcher_interval_s": 0.1, "executor_interval_s": 0.1, "auto_wake_enabled": True},
        )
        self.assertEqual(resp.status, 200)

    async def asyncTearDown(self) -> None:
        await self.client.close()
        self._tmp.cleanup()

    async def _wait_task_status(self, task_id: str, expected: set[str], timeout_s: float = 15.0) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout_s
        last: dict[str, Any] = {}
        while asyncio.get_running_loop().time() < deadline:
            resp = await self.client.get(f"/api/tasks/{task_id}")
            if resp.status == 200:
                last = await resp.json()
                if last.get("status") in expected:
                    return last
            await asyncio.sleep(0.15)
        self.fail(f"Timed out waiting for {task_id} in {expected}; last={last}")

    async def test_01_health_and_settings(self) -> None:
        resp = await self.client.get("/api/health")
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["version"], "1.2.0")
        self.assertIn("root_dir", data)
        self.assertTrue(data["services"]["watcher"])
        self.assertTrue(data["services"]["executor"])

        # Invalid regex rule must be rejected with HTTP 400
        bad_resp = await self.client.put(
            "/api/settings",
            json={"danger_rules": [{"id": "bad", "label": "Broken", "pattern": "[unclosed(", "enabled": True}]},
        )
        self.assertEqual(bad_resp.status, 400)

        # Update settings & verify persistence
        put_resp = await self.client.put("/api/settings", json={"agent_cmd": "opencode run", "allow_duplicates": True})
        self.assertEqual(put_resp.status, 200)
        updated = await put_resp.json()
        self.assertEqual(updated["agent_cmd"], "opencode run")
        self.assertTrue(updated["allow_duplicates"])

        get_resp = await self.client.get("/api/settings")
        self.assertEqual(get_resp.status, 200)
        reloaded = await get_resp.json()
        self.assertEqual(reloaded["agent_cmd"], "opencode run")

    async def test_02_safe_json_task_end_to_end_and_ws(self) -> None:
        ws = await self.client.ws_connect("/ws")
        try:
            # First frame must be snapshot
            first = await asyncio.wait_for(ws.receive_json(), timeout=5.0)
            self.assertEqual(first["type"], "snapshot")
            self.assertIn("health", first["data"])
            self.assertIn("logs", first["data"])
            self.assertIn("gemini", first["data"])

            # Submit safe JSON task
            resp = await self.client.post(
                "/api/tasks",
                json={
                    "id": "safe_echo_01",
                    "title": "Echo Hello Test",
                    "kind": "json",
                    "commands": ["Write-Output 'HELLO_BRIDGE_STUDIO'"],
                },
            )
            self.assertEqual(resp.status, 201)

            done_task = await self._wait_task_status("safe_echo_01", {"done"}, timeout_s=15.0)
            self.assertEqual(done_task["exit_code"], 0)
            self.assertIn("HELLO_BRIDGE_STUDIO", done_task["result_md"])

            # Verify outbox/LATEST_RESULT.md
            out_resp = await self.client.get("/api/outbox/latest")
            self.assertEqual(out_resp.status, 200)
            out_data = await out_resp.json()
            self.assertIn("safe_echo_01", out_data["content"])
            self.assertIn("HELLO_BRIDGE_STUDIO", out_data["content"])

            # Verify WS received at least one live event (task/log/state)
            received_types: set[str] = set()
            for _ in range(12):
                try:
                    evt = await asyncio.wait_for(ws.receive_json(), timeout=0.5)
                    received_types.add(evt["type"])
                except asyncio.TimeoutError:
                    break
            self.assertTrue(bool(received_types & {"log", "task", "state"}))
        finally:
            await ws.close()

    async def test_03_dangerous_task_blocked_then_approved(self) -> None:
        # Pause executor briefly so we can assert queued state after approve cleanly
        await self.client.post("/api/services/executor/stop")

        resp = await self.client.post(
            "/api/tasks",
            json={
                "id": "danger_rm_01",
                "title": "Dangerous Command Test",
                "kind": "json",
                "commands": ["rm -rf /"],
            },
        )
        self.assertEqual(resp.status, 201)

        blocked = await self._wait_task_status("danger_rm_01", {"blocked"}, timeout_s=10.0)
        self.assertIn("命中高危安全规则", blocked["block_reason"])

        # Manually approve blocked task -> moves directly to queue/
        app_resp = await self.client.post("/api/tasks/danger_rm_01/approve")
        self.assertEqual(app_resp.status, 200)
        approved = await app_resp.json()
        self.assertEqual(approved["task"]["status"], "queued")
        queued_files = list((self.tmp_root / "queue").glob("*.json"))
        self.assertEqual(len(queued_files), 1)

    async def test_04_gemini_bidirectional_endpoints(self) -> None:
        st_resp = await self.client.get("/api/gemini/status")
        self.assertEqual(st_resp.status, 200)
        st = await st_resp.json()
        self.assertTrue(st["running"])

        send_resp = await self.client.post(
            "/api/gemini/send",
            json={"prompt": "Hello from API test", "wait": True},
        )
        self.assertEqual(send_resp.status, 200)
        sent = await send_resp.json()
        self.assertTrue(sent["ok"])
        self.assertIn("Mock Gemini Markdown Reply", sent["result"]["reply"])

        read_resp = await self.client.post("/api/gemini/read")
        self.assertEqual(read_resp.status, 200)
        rd = await read_resp.json()
        self.assertTrue(rd["ok"])

        hist_resp = await self.client.get("/api/gemini/history?limit=10")
        self.assertEqual(hist_resp.status, 200)
        hist = await hist_resp.json()
        self.assertGreaterEqual(len(hist["items"]), 2)

        proto_resp = await self.client.get("/api/protocol")
        self.assertEqual(proto_resp.status, 200)
        proto = await proto_resp.json()
        self.assertTrue(proto["ok"])
        self.assertIn("inbox", proto["prompt"])

        init_resp = await self.client.post("/api/gemini/init-protocol", json={"wait": True})
        self.assertEqual(init_resp.status, 200)
        init_data = await init_resp.json()
        self.assertTrue(init_data["ok"])
        self.assertTrue(any("inbox" in p for p in self.mock_uia.sent_prompts))

        ws_resp = await self.client.post(
            "/api/gemini/prepare-workspace",
            json={"folder": str(self.tmp_root), "new_chat": True, "inject_protocol": True},
        )
        self.assertEqual(ws_resp.status, 200)
        ws_data = await ws_resp.json()
        self.assertTrue(ws_data["ok"])
        self.assertTrue(ws_data["mounted_ok"])
        self.assertIn("switched_task_mode", ws_data["steps"])

    async def test_05_agy_integration_idempotent_and_api(self) -> None:
        # 1. REST status endpoint should always return well-formed JSON
        st_resp = await self.client.get("/api/agy/status")
        self.assertEqual(st_resp.status, 200)
        st_body = await st_resp.json()
        self.assertTrue(st_body["ok"])
        self.assertIn("fully_synced", st_body["status"])

        # 2. Isolated config_dir test: preserves existing user rules & hooks, idempotent install, clean uninstall
        with tempfile.TemporaryDirectory(prefix="agy_cfg_test_") as cfg_tmp:
            cfg = Path(cfg_tmp)
            orig_md = "# User Rules\nKeep my TTS preference intact.\n"
            (cfg / "GEMINI.md").write_text(orig_md, encoding="utf-8")
            orig_hooks = {"global-experience-loop": {"enabled": True, "SessionStart": [{"type": "command", "command": "echo ok"}]}}
            (cfg / "hooks.json").write_text(json.dumps(orig_hooks), encoding="utf-8")

            r1 = install_agy_integration(self.tmp_root, port=8765, python_exe=sys.executable, config_dir=cfg)
            self.assertTrue(r1["ok"])
            self.assertTrue(r1["status"]["fully_synced"])

            # Idempotent second call must not duplicate markers
            r2 = install_agy_integration(self.tmp_root, port=8765, python_exe=sys.executable, config_dir=cfg)
            self.assertTrue(r2["ok"])
            md_txt = (cfg / "GEMINI.md").read_text(encoding="utf-8")
            self.assertEqual(md_txt.count(MARKER_START), 1)
            self.assertEqual(md_txt.count(MARKER_END), 1)
            self.assertIn("Keep my TTS preference intact.", md_txt)

            hooks_obj = json.loads((cfg / "hooks.json").read_text(encoding="utf-8"))
            self.assertIn("global-experience-loop", hooks_obj)
            self.assertIn(HOOK_GROUP_NAME, hooks_obj)

            # Clean uninstall removes only our block and hook group
            u1 = uninstall_agy_integration(self.tmp_root, port=8765, config_dir=cfg)
            self.assertTrue(u1["ok"])
            self.assertFalse(u1["status"]["rule_installed"])
            self.assertFalse(u1["status"]["hook_installed"])
            md_after = (cfg / "GEMINI.md").read_text(encoding="utf-8")
            self.assertIn("Keep my TTS preference intact.", md_after)
            self.assertNotIn(MARKER_START, md_after)
            hooks_after = json.loads((cfg / "hooks.json").read_text(encoding="utf-8"))
            self.assertIn("global-experience-loop", hooks_after)
            self.assertNotIn(HOOK_GROUP_NAME, hooks_after)

    async def test_06_delete_purge_clear_logs_and_crash_recovery(self) -> None:
        # Create and wait for a completed task
        resp = await self.client.post(
            "/api/tasks",
            json={
                "id": "cleanup_task_01",
                "title": "Cleanup Test 1",
                "kind": "json",
                "commands": ["Write-Output 'CLEAN_1'"],
                "bypass_dedup": True,
            },
        )
        self.assertEqual(resp.status, 201)
        await self._wait_task_status("cleanup_task_01", {"done"}, timeout_s=15.0)

        # Delete single task
        del_resp = await self.client.delete("/api/tasks/cleanup_task_01")
        self.assertEqual(del_resp.status, 200)
        get_resp = await self.client.get("/api/tasks/cleanup_task_01")
        self.assertEqual(get_resp.status, 404)

        # Create another task and purge finished tasks
        resp2 = await self.client.post(
            "/api/tasks",
            json={
                "id": "cleanup_task_02",
                "title": "Cleanup Test 2",
                "kind": "json",
                "commands": ["Write-Output 'CLEAN_2'"],
                "bypass_dedup": True,
            },
        )
        self.assertEqual(resp2.status, 201)
        await self._wait_task_status("cleanup_task_02", {"done"}, timeout_s=15.0)

        purge_resp = await self.client.post("/api/tasks/purge", json={"statuses": ["done"]})
        self.assertEqual(purge_resp.status, 200)
        purge_data = await purge_resp.json()
        self.assertGreaterEqual(purge_data["deleted"], 1)

        # Clear logs
        clr_resp = await self.client.delete("/api/logs")
        self.assertEqual(clr_resp.status, 200)
        logs_resp = await self.client.get("/api/logs")
        logs_data = await logs_resp.json()
        self.assertEqual(len(logs_data["items"]), 0)

        # Crash recovery converts orphaned running task -> failed
        from app.server import APP_KEY_STORE

        store = self.app[APP_KEY_STORE]
        store.upsert_task({"task_id": "orphan_run_01", "title": "Orphan", "status": "running"})
        recovered = store.recover_stale_running()
        self.assertEqual(recovered, 1)
        rec = store.get_task("orphan_run_01")
        self.assertIsNotNone(rec)
        self.assertEqual(rec["status"], "failed")


if __name__ == "__main__":
    unittest.main()
