"""aiohttp HTTP REST API + WebSocket (/ws) + static web/ server for Gemini Bridge Studio v1.0."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

from . import __version__
from .agy_integration import (
    get_agy_integration_status,
    install_agy_integration,
    uninstall_agy_integration,
)
from .config import SettingsManager
from .engine import BridgeEngine
from .store import BridgeStore
from .uia_client import GeminiUIAClient

APP_KEY_ENGINE = web.AppKey("engine", BridgeEngine)
APP_KEY_SETTINGS = web.AppKey("settings", SettingsManager)
APP_KEY_STORE = web.AppKey("store", BridgeStore)
APP_KEY_UIA = web.AppKey("uia", GeminiUIAClient)
APP_KEY_ROOT = web.AppKey("root_dir", Path)
APP_KEY_AUTOSTART = web.AppKey("autostart", bool)


@web.middleware
async def cors_middleware(request: web.Request, handler):
    if request.method == "OPTIONS":
        resp = web.Response(status=204)
    else:
        try:
            resp = await handler(request)
        except web.HTTPException as exc:
            resp = exc
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    return resp


def _json_error(message: str, status: int = 400) -> web.Response:
    return web.json_response({"ok": False, "error": message}, status=status)


# ----------------------------------------------------------------------
# Static Frontend Routes
# ----------------------------------------------------------------------
async def handle_index(request: web.Request) -> web.StreamResponse:
    root_dir = request.app[APP_KEY_ROOT]
    index_file = root_dir / "web" / "index.html"
    if index_file.is_file():
        return web.FileResponse(index_file)
    return web.Response(
        text="<h1>Gemini Bridge Studio v1.0 API</h1><p>Frontend web/index.html not found yet. REST API is active at /api/health.</p>",
        content_type="text/html",
    )


# ----------------------------------------------------------------------
# Health & Service Control
# ----------------------------------------------------------------------
async def handle_health(request: web.Request) -> web.Response:
    engine = request.app[APP_KEY_ENGINE]
    return web.json_response(engine.get_health())


async def handle_service_control(request: web.Request) -> web.Response:
    engine = request.app[APP_KEY_ENGINE]
    name = request.match_info["name"]
    action = request.match_info["action"]
    try:
        health = await engine.control_service(name, action)
        return web.json_response(health)
    except ValueError as exc:
        return _json_error(str(exc), status=400)


# ----------------------------------------------------------------------
# Tasks & Outbox Routes
# ----------------------------------------------------------------------
async def handle_list_tasks(request: web.Request) -> web.Response:
    store = request.app[APP_KEY_STORE]
    status = request.query.get("status", "")
    q = request.query.get("q", "")
    try:
        limit = int(request.query.get("limit", "100"))
    except ValueError:
        limit = 100
    items = store.list_tasks(status=status or None, q=q or None, limit=limit)
    return web.json_response({"items": items})


async def handle_get_task(request: web.Request) -> web.Response:
    store = request.app[APP_KEY_STORE]
    task_id = request.match_info["task_id"]
    rec = store.get_task(task_id)
    if rec is None:
        return _json_error(f"Task not found: {task_id}", status=404)
    return web.json_response(rec)


async def handle_create_task(request: web.Request) -> web.Response:
    engine = request.app[APP_KEY_ENGINE]
    try:
        body = await request.json()
    except Exception:
        return _json_error("Invalid JSON body", status=400)
    if not isinstance(body, dict):
        return _json_error("Request body must be a JSON object", status=400)
    try:
        rec = await engine.submit_task(body)
        return web.json_response({"ok": True, "task": rec}, status=201)
    except ValueError as exc:
        return _json_error(str(exc), status=400)


async def handle_approve_task(request: web.Request) -> web.Response:
    engine = request.app[APP_KEY_ENGINE]
    task_id = request.match_info["task_id"]
    try:
        rec = await engine.approve_blocked(task_id)
        return web.json_response({"ok": True, "task": rec})
    except FileNotFoundError as exc:
        return _json_error(str(exc), status=404)
    except ValueError as exc:
        return _json_error(str(exc), status=400)


async def handle_replay_task(request: web.Request) -> web.Response:
    engine = request.app[APP_KEY_ENGINE]
    task_id = request.match_info["task_id"]
    try:
        rec = await engine.replay_task(task_id)
        return web.json_response({"ok": True, "task": rec}, status=201)
    except FileNotFoundError as exc:
        return _json_error(str(exc), status=404)
    except ValueError as exc:
        return _json_error(str(exc), status=400)


async def handle_cancel_task(request: web.Request) -> web.Response:
    engine = request.app[APP_KEY_ENGINE]
    task_id = request.match_info["task_id"]
    res = await engine.cancel_running_task(task_id)
    return web.json_response(res, status=200 if res.get("ok") else 409)


async def handle_delete_task(request: web.Request) -> web.Response:
    engine = request.app[APP_KEY_ENGINE]
    task_id = request.match_info["task_id"]
    try:
        res = await engine.delete_task(task_id)
        return web.json_response(res)
    except FileNotFoundError as exc:
        return _json_error(str(exc), status=404)
    except ValueError as exc:
        return _json_error(str(exc), status=409)


async def handle_purge_tasks(request: web.Request) -> web.Response:
    engine = request.app[APP_KEY_ENGINE]
    body: dict[str, Any] = {}
    try:
        if request.can_read_body:
            raw = await request.json()
            if isinstance(raw, dict):
                body = raw
    except Exception:
        body = {}
    statuses = body.get("statuses")
    if statuses is not None and not isinstance(statuses, list):
        return _json_error("statuses must be a list", status=400)
    res = await engine.purge_tasks(statuses)
    return web.json_response(res)


async def handle_outbox_latest(request: web.Request) -> web.Response:
    engine = request.app[APP_KEY_ENGINE]
    return web.json_response(engine.get_latest_outbox())


# ----------------------------------------------------------------------
# Desktop Gemini Bidirectional Control Routes
# ----------------------------------------------------------------------
async def handle_gemini_status(request: web.Request) -> web.Response:
    uia = request.app[APP_KEY_UIA]
    force = request.query.get("force", "").lower() in ("1", "true", "yes")
    try:
        st = await uia.get_status(force=force)
    except TypeError:
        st = await uia.get_status()
    return web.json_response(st)


async def handle_gemini_open(request: web.Request) -> web.Response:
    uia = request.app[APP_KEY_UIA]
    engine = request.app[APP_KEY_ENGINE]
    st = await uia.open_or_focus()
    await engine.emit_log("uia", f"Desktop Gemini open/focus: running={st.get('running')}")
    await engine.broadcast("gemini", {"event": "status", "status": st})
    return web.json_response({"ok": True, "status": st})


async def handle_gemini_send(request: web.Request) -> web.Response:
    uia = request.app[APP_KEY_UIA]
    store = request.app[APP_KEY_STORE]
    engine = request.app[APP_KEY_ENGINE]
    try:
        body = await request.json()
    except Exception:
        return _json_error("Invalid JSON body", status=400)
    prompt = str((body or {}).get("prompt") or "").strip()
    if not prompt:
        return _json_error("prompt is required", status=400)

    wait = bool(body.get("wait", False))
    timeout_s = float(body.get("timeout_s", 300))
    keep_draft = bool(body.get("keep_draft", False))

    res = await uia.send_prompt(prompt=prompt, wait=wait, timeout_s=timeout_s, keep_draft=keep_draft)
    hist = store.add_gemini_history(
        direction="outbound",
        prompt=prompt,
        reply=str(res.get("reply") or ""),
        elapsed_s=float(res.get("elapsed_s", 0.0)),
        status=str(res.get("status") or ("ok" if res.get("ok") else "error")),
    )
    await engine.emit_log(
        "uia",
        f"Manual Gemini send (wait={wait}): ok={res.get('ok')} ({res.get('elapsed_s', 0)}s)",
        level="INFO" if res.get("ok") else "WARN",
    )
    await engine.broadcast("gemini", {"event": "send", "record": hist, "result": res})
    return web.json_response({"ok": bool(res.get("ok")), "record": hist, "result": res})


async def handle_gemini_read(request: web.Request) -> web.Response:
    uia = request.app[APP_KEY_UIA]
    store = request.app[APP_KEY_STORE]
    engine = request.app[APP_KEY_ENGINE]

    res = await uia.read_latest()
    hist = store.add_gemini_history(
        direction="inbound",
        prompt="",
        reply=str(res.get("reply") or ""),
        elapsed_s=0.0,
        status="read_ok" if res.get("ok") else f"error: {res.get('error', '')}",
    )
    await engine.emit_log("uia", f"Read latest Desktop Gemini reply: ok={res.get('ok')}")
    await engine.broadcast("gemini", {"event": "read", "record": hist, "result": res})
    return web.json_response({"ok": bool(res.get("ok")), "reply": res.get("reply", ""), "record": hist, "error": res.get("error", "")})


async def handle_gemini_history(request: web.Request) -> web.Response:
    store = request.app[APP_KEY_STORE]
    try:
        limit = int(request.query.get("limit", "50"))
    except ValueError:
        limit = 50
    return web.json_response({"items": store.list_gemini_history(limit=limit)})


def _render_protocol_prompt(root_dir: Path) -> str:
    tpl_file = root_dir / "PROTOCOL_PROMPT.md"
    inbox_dir = str((root_dir / "inbox").resolve())
    latest_result = str((root_dir / "outbox" / "LATEST_RESULT.md").resolve())
    if tpl_file.is_file():
        raw = tpl_file.read_text(encoding="utf-8-sig")
    else:
        raw = (
            "你已接入本地 Gemini Bridge 队列。需要执行命令时请原子写入 "
            "{inbox_dir}\\<id>.tmp 再改名为 .json，投递完即停等待唤醒，回执位于 {latest_result}。"
            "请简短回复「收到，协议已就绪」。"
        )
    return raw.replace("{inbox_dir}", inbox_dir).replace("{latest_result}", latest_result)


async def handle_get_protocol(request: web.Request) -> web.Response:
    root_dir = request.app[APP_KEY_ROOT]
    return web.json_response({"ok": True, "prompt": _render_protocol_prompt(root_dir)})


async def handle_gemini_init_protocol(request: web.Request) -> web.Response:
    root_dir = request.app[APP_KEY_ROOT]
    uia = request.app[APP_KEY_UIA]
    store = request.app[APP_KEY_STORE]
    engine = request.app[APP_KEY_ENGINE]

    body: dict[str, Any] = {}
    try:
        if request.can_read_body:
            raw_body = await request.json()
            if isinstance(raw_body, dict):
                body = raw_body
    except Exception:
        body = {}

    prompt = str(body.get("prompt") or "").strip() or _render_protocol_prompt(root_dir)
    wait = bool(body.get("wait", False))
    timeout_s = float(body.get("timeout_s", 120))

    res = await uia.send_prompt(prompt=prompt, wait=wait, timeout_s=timeout_s, keep_draft=False)
    hist = store.add_gemini_history(
        direction="outbound",
        prompt="[一键注入桥接协议] " + prompt[:120] + ("…" if len(prompt) > 120 else ""),
        reply=str(res.get("reply") or ""),
        elapsed_s=float(res.get("elapsed_s", 0.0)),
        status=str(res.get("status") or ("ok" if res.get("ok") else "error")),
    )
    await engine.emit_log(
        "uia",
        f"Protocol prompt injected into Desktop Gemini (wait={wait}): ok={res.get('ok')}",
        level="INFO" if res.get("ok") else "WARN",
    )
    await engine.broadcast("gemini", {"event": "init_protocol", "record": hist, "result": res})
    return web.json_response({"ok": bool(res.get("ok")), "record": hist, "result": res})


async def handle_gemini_prepare_workspace(request: web.Request) -> web.Response:
    root_dir = request.app[APP_KEY_ROOT]
    uia = request.app[APP_KEY_UIA]
    engine = request.app[APP_KEY_ENGINE]

    body: dict[str, Any] = {}
    try:
        if request.can_read_body:
            raw_body = await request.json()
            if isinstance(raw_body, dict):
                body = raw_body
    except Exception:
        body = {}

    folder = str(body.get("folder") or root_dir.parent).strip()
    new_chat = bool(body.get("new_chat", True))
    inject_protocol = bool(body.get("inject_protocol", False))
    protocol_prompt = _render_protocol_prompt(root_dir) if inject_protocol else ""

    res = await uia.prepare_workspace(
        folder_path=folder,
        new_chat=new_chat,
        inject_protocol=inject_protocol,
        protocol_prompt=protocol_prompt,
    )
    await engine.emit_log(
        "uia",
        f"Prepare workspace (folder={folder}, new_chat={new_chat}, proto={inject_protocol}): ok={res.get('ok')} steps={res.get('steps')}",
        level="INFO" if res.get("ok") else "WARN",
    )
    if isinstance(res.get("status"), dict):
        await engine.broadcast("gemini", {"event": "prepare_workspace", "status": res["status"], "result": res})
    return web.json_response(res, status=200 if res.get("ok") else 500)


async def handle_open_folder(request: web.Request) -> web.Response:
    root_dir = request.app[APP_KEY_ROOT]
    body: dict[str, Any] = {}
    try:
        if request.can_read_body:
            raw_body = await request.json()
            if isinstance(raw_body, dict):
                body = raw_body
    except Exception:
        body = {}

    target = str(body.get("target") or "root").strip()
    presets = {
        "root": root_dir,
        "inbox": root_dir / "inbox",
        "outbox": root_dir / "outbox",
        "queue": root_dir / "queue",
        "done": root_dir / "done",
        "blocked": root_dir / "blocked",
    }
    path = presets.get(target.lower(), Path(target))
    if not path.exists():
        return _json_error(f"Directory not found: {path}", status=404)
    try:
        if sys.platform == "win32":
            os.startfile(str(path))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", str(path)])
        return web.json_response({"ok": True, "path": str(path)})
    except Exception as exc:
        return _json_error(f"Failed to open folder: {exc}", status=500)


async def handle_agy_status(request: web.Request) -> web.Response:
    root_dir = request.app[APP_KEY_ROOT]
    port = int(request.app[APP_KEY_SETTINGS].get().get("port", 8765))
    return web.json_response({"ok": True, "status": get_agy_integration_status(root_dir, port=port)})


async def handle_agy_install(request: web.Request) -> web.Response:
    root_dir = request.app[APP_KEY_ROOT]
    port = int(request.app[APP_KEY_SETTINGS].get().get("port", 8765))
    engine = request.app[APP_KEY_ENGINE]
    res = install_agy_integration(root_dir, port=port, python_exe=sys.executable, create_if_missing=True)
    await engine.emit_log("system", f"Antigravity (agy) global integration synced: ok={res.get('ok')}")
    return web.json_response(res)


async def handle_agy_uninstall(request: web.Request) -> web.Response:
    root_dir = request.app[APP_KEY_ROOT]
    port = int(request.app[APP_KEY_SETTINGS].get().get("port", 8765))
    engine = request.app[APP_KEY_ENGINE]
    res = uninstall_agy_integration(root_dir, port=port)
    await engine.emit_log("system", "Antigravity (agy) global integration removed")
    return web.json_response(res)


# ----------------------------------------------------------------------
# Logs & Settings Routes
# ----------------------------------------------------------------------
async def handle_list_logs(request: web.Request) -> web.Response:
    store = request.app[APP_KEY_STORE]
    source = request.query.get("source", "")
    try:
        limit = int(request.query.get("limit", "200"))
    except ValueError:
        limit = 200
    return web.json_response({"items": store.list_logs(limit=limit, source=source or None)})


async def handle_clear_logs(request: web.Request) -> web.Response:
    engine = request.app[APP_KEY_ENGINE]
    res = await engine.clear_logs()
    return web.json_response(res)


async def handle_get_settings(request: web.Request) -> web.Response:
    settings = request.app[APP_KEY_SETTINGS]
    return web.json_response(settings.get())


async def handle_put_settings(request: web.Request) -> web.Response:
    settings = request.app[APP_KEY_SETTINGS]
    engine = request.app[APP_KEY_ENGINE]
    try:
        patch = await request.json()
    except Exception:
        return _json_error("Invalid JSON body", status=400)
    try:
        updated = settings.update(patch)
    except ValueError as exc:
        return _json_error(str(exc), status=400)

    # Hot-apply auto_wake_enabled toggle
    if "auto_wake_enabled" in patch:
        if updated.get("auto_wake_enabled"):
            await engine.start_auto_wake()
        else:
            await engine.stop_auto_wake()

    await engine.emit_log("system", "Settings updated and hot-reloaded")
    await engine.broadcast("state", engine.get_health())
    return web.json_response(updated)


# ----------------------------------------------------------------------
# WebSocket /ws Real-time Event Stream
# ----------------------------------------------------------------------
async def handle_ws(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse(heartbeat=25.0)
    await ws.prepare(request)

    engine = request.app[APP_KEY_ENGINE]
    store = request.app[APP_KEY_STORE]
    uia = request.app[APP_KEY_UIA]

    # Push initial snapshot immediately upon connect
    try:
        gemini_status = await uia.get_status()
    except Exception:
        gemini_status = {"running": False, "is_generating": False, "busy_locked": False}

    snapshot = {
        "type": "snapshot",
        "data": {
            "health": engine.get_health(),
            "logs": store.list_logs(limit=80),
            "gemini": gemini_status,
        },
    }
    await ws.send_str(json.dumps(snapshot, ensure_ascii=False))

    sub_q = engine.subscribe()

    async def _sender() -> None:
        while True:
            event = await sub_q.get()
            await ws.send_str(json.dumps(event, ensure_ascii=False))

    sender_task = asyncio.create_task(_sender())
    try:
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                if msg.data.strip().lower() == "ping":
                    await ws.send_str(json.dumps({"type": "pong", "data": {}}))
            elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                break
    finally:
        sender_task.cancel()
        try:
            await sender_task
        except asyncio.CancelledError:
            pass
        engine.unsubscribe(sub_q)

    return ws


# ----------------------------------------------------------------------
# Application Factory
# ----------------------------------------------------------------------
def create_app(
    root_dir: Path | str | None = None,
    uia_client: GeminiUIAClient | None = None,
    autostart: bool = True,
) -> web.Application:
    resolved_root = Path(root_dir) if root_dir is not None else Path(__file__).resolve().parent.parent
    web_dir = resolved_root / "web"
    web_dir.mkdir(parents=True, exist_ok=True)

    settings = SettingsManager(resolved_root)
    store = BridgeStore(resolved_root)
    recovered_stale = store.recover_stale_running()
    store.sync_existing_folders()
    uia = uia_client if uia_client is not None else GeminiUIAClient()
    engine = BridgeEngine(resolved_root, settings, store, uia)

    app = web.Application(middlewares=[cors_middleware])
    app[APP_KEY_ROOT] = resolved_root
    app[APP_KEY_SETTINGS] = settings
    app[APP_KEY_STORE] = store
    app[APP_KEY_UIA] = uia
    app[APP_KEY_ENGINE] = engine
    app[APP_KEY_AUTOSTART] = autostart

    # Routes
    app.router.add_get("/", handle_index)
    app.router.add_static("/static/", path=web_dir, name="static")

    app.router.add_get("/api/health", handle_health)
    app.router.add_post("/api/services/{name}/{action}", handle_service_control)

    app.router.add_get("/api/tasks", handle_list_tasks)
    app.router.add_post("/api/tasks", handle_create_task)
    app.router.add_post("/api/tasks/purge", handle_purge_tasks)
    app.router.add_get("/api/tasks/{task_id}", handle_get_task)
    app.router.add_delete("/api/tasks/{task_id}", handle_delete_task)
    app.router.add_post("/api/tasks/{task_id}/approve", handle_approve_task)
    app.router.add_post("/api/tasks/{task_id}/replay", handle_replay_task)
    app.router.add_post("/api/tasks/{task_id}/cancel", handle_cancel_task)
    app.router.add_get("/api/outbox/latest", handle_outbox_latest)

    app.router.add_get("/api/gemini/status", handle_gemini_status)
    app.router.add_post("/api/gemini/open", handle_gemini_open)
    app.router.add_post("/api/gemini/send", handle_gemini_send)
    app.router.add_post("/api/gemini/read", handle_gemini_read)
    app.router.add_get("/api/gemini/history", handle_gemini_history)
    app.router.add_get("/api/protocol", handle_get_protocol)
    app.router.add_post("/api/gemini/init-protocol", handle_gemini_init_protocol)
    app.router.add_post("/api/gemini/prepare-workspace", handle_gemini_prepare_workspace)
    app.router.add_post("/api/system/open-folder", handle_open_folder)
    app.router.add_get("/api/agy/status", handle_agy_status)
    app.router.add_post("/api/agy/install", handle_agy_install)
    app.router.add_post("/api/agy/uninstall", handle_agy_uninstall)

    app.router.add_get("/api/logs", handle_list_logs)
    app.router.add_delete("/api/logs", handle_clear_logs)
    app.router.add_get("/api/settings", handle_get_settings)
    app.router.add_put("/api/settings", handle_put_settings)

    app.router.add_get("/ws", handle_ws)

    async def _on_startup(application: web.Application) -> None:
        eng = application[APP_KEY_ENGINE]
        await eng.emit_log("system", f"Gemini Bridge Studio v{__version__} initialized (root={resolved_root})")
        if recovered_stale > 0:
            await eng.emit_log("system", f"Recovered {recovered_stale} interrupted running task(s) -> failed", level="WARN")
        if application[APP_KEY_AUTOSTART]:
            await eng.start_all()

    async def _on_cleanup(application: web.Application) -> None:
        eng = application[APP_KEY_ENGINE]
        await eng.stop_all()
        application[APP_KEY_STORE].close()
        application[APP_KEY_UIA].shutdown()

    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)
    return app
