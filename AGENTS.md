# Gemini Bridge Studio — Workspace Instructions for Antigravity (`agy`)

本仓库是 **Gemini Bridge Studio**（本地 Agent ↔ 桌面版 Google Gemini 自动化协作中枢）。

## 核心协作原则（默认主动分工阈值）
1. **默认主动外包给桌面端 Gemini（满足任一条件无需等用户提醒）**：
   - 预计新建或大幅重写 **≥ 3 个文件** 或 **≥ 200 行代码**；
   - 属于**独立功能模块、前端/UI 页面、Remotion 动画组件、长文档起草或深度调研**；
   - 可并行拆分（`agy` 负责架构、接口联调、自动化测试与视觉验收，桌面 Gemini 并行写大块代码）。
   - **未挂目录不退回本地自写**：需要改多文件但未挂目录时，先调 `POST /api/gemini/prepare-workspace` 自动切任务模式并挂目录；纯生成大块新代码/文案则直接 `/api/gemini/send`（`wait: true`）回读落盘。
   - **例外（直接本地做）**：单文件小修小补、修几行 Bug、环境排错或桌面端正在生成中（`is_generating=true`）。
2. **首选 HTTP API（服务默认监听 `http://127.0.0.1:8765`）**：
   - 检查运行与队列状态：`GET http://127.0.0.1:8765/api/health`
   - 检查桌面 Gemini 在线状态与挂载目录：`GET http://127.0.0.1:8765/api/gemini/status`
   - **一键新建会话 + 切任务模式 + 自动挂载目录**：`POST http://127.0.0.1:8765/api/gemini/prepare-workspace`（`{folder, new_chat, inject_protocol}`）
   - 给桌面 Gemini 对话注入队列协议：`POST http://127.0.0.1:8765/api/gemini/init-protocol`
   - 向桌面 Gemini 派发长任务：`POST http://127.0.0.1:8765/api/gemini/send`（JSON `{prompt, wait, timeout_s}`）
   - 读取桌面 Gemini 最新回复：`POST http://127.0.0.1:8765/api/gemini/read`
   - 向本地消息队列原子投递 JSON/MD 任务：`POST http://127.0.0.1:8765/api/tasks`
3. **若服务未启动**：直接运行 `run_studio.py` 或 `launch_studio.pyw` 拉起（首次启动会自动将本项目的全局规则与 `SessionStart` 探活 Hook 同步进 `~/.gemini/config/`，使本机其他目录的新 `agy` 对话也自动具备该能力）。
