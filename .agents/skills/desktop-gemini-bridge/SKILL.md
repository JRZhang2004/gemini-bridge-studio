---
name: desktop-gemini-bridge
description: "通过 Gemini Bridge Studio HTTP API 或 Windows UI Automation 自动打开并操作本机桌面版 Google Gemini 客户端（Gemini.exe），发送长任务/编码任务、检测生成进度并回传完整 Markdown 回复。凡是需要把长任务、编码任务、调研任务交给桌面 Gemini 执行，或与桌面 Gemini 对话、读取其回复时使用。"
---

# Desktop Gemini Bridge（便携版 · 随仓库自动发现）

本技能随 `Gemini Bridge Studio` 仓库提供，支持在任意已安装桌面版 Google Gemini（`%LOCALAPPDATA%\Google\Gemini\Gemini.exe`）的 Windows 机器上开箱即用。

## 优先方式：通过 Gemini Bridge Studio HTTP API（推荐）

默认地址：`http://127.0.0.1:8765`（内置 STA 单线程互斥锁、SQLite 台账、高危拦截与自动唤醒）：

1. **检查桌面状态与挂载目录**：`GET http://127.0.0.1:8765/api/gemini/status`
2. **新开对话一键注入本地队列协议**：`POST http://127.0.0.1:8765/api/gemini/init-protocol`
3. **发送长任务并等待完整 Markdown 回复**：
   `POST http://127.0.0.1:8765/api/gemini/send`（JSON：`{"prompt": "...", "wait": true, "timeout_s": 360}`）
4. **向本地安全队列投递验证/测试命令**：
   `POST http://127.0.0.1:8765/api/tasks`（JSON：`{"title": "...", "kind": "json", "cwd": "...", "commands": ["..."]}`）
5. **读取最新回复或队列回执**：
   - `POST http://127.0.0.1:8765/api/gemini/read`
   - `GET http://127.0.0.1:8765/api/outbox/latest`

## 兜底方式：直接调用随仓 UIA 脚本

若 HTTP 服务尚未启动，可直接运行本技能目录内的 `scripts/gemini_bridge.py`（需在可访问 Windows GUI 桌面的环境下执行）：

```powershell
# 查看状态
python scripts/gemini_bridge.py status

# 唤起或聚焦桌面 Gemini
python scripts/gemini_bridge.py open

# 发送长任务（推荐用 --prompt-file 避免引号转义）
python scripts/gemini_bridge.py send --prompt-file task.md --timeout 600 --out reply.md --json

# 读取当前会话最新回复
python scripts/gemini_bridge.py read --json
```

## 派发长任务最佳实践

1. **先确认挂载目录**：发代码编写任务前先查 `connected_folders`，确保目标项目已挂载到桌面 Gemini 任务模式。
2. **新开带目录权限的会话**：点击「发起新对话」会清空任务模式和文件夹权限，需走三步：**发起新对话 → 切换到「任务模式」→ 点击文件夹图标挂载目标目录**。
3. **大任务派单、小改动本地做**：多文件新建、整模块编写、深度调研优先交给桌面 Gemini；几行局部修补直接本地完成。
