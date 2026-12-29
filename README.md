# Gemini Bridge Studio

给桌面版 **Google Gemini** 接上「本机执行与环境反馈」闭环，并提供极简 Web 控制台、REST/WebSocket API 与 **Antigravity (`agy`)** 零配置自动协作注入——**全程复用桌面 Gemini 订阅额度，零额外 API 费用**。

## 核心能力

- **安全双轨本地队列**：桌面 Gemini 原子写入 `inbox/` → `Watcher`（防半写入、SHA-256 去重、正则高危拦截）→ `Executor`（`.json` 确定性 PowerShell 命令零 Token 执行 / `.md` 唤起本机 CLI Agent）→ `outbox/LATEST_RESULT.md` 回执。
- **桌面 Gemini 双向 UIA 控制**：严格校验 `Gemini.exe` 进程、自动恢复最小化窗口、STA 线程 + 互斥锁 + 状态 TTL 缓存，支持一键唤起、实时探测模型/挂载目录、一键注入协议、发送长提示词并等待完整 Markdown 回复、任务完成后空闲自动唤醒。
- **极简 Web 控制台（零构建）**：`http://127.0.0.1:8765` 提供总览、实时 WebSocket 日志、任务台账（详情抽屉/放行/中止/重跑/删除/清理）、派单与热生效设置。
- **Antigravity (`agy`) 零配置接入**：内置仓库级 `AGENTS.md` + 便携 Skill，并支持首次启动自动将协作规则与 `SessionStart` 探活 Hook 幂等同步至 `~/.gemini/config/`（完全保留原有个人规则与 Hook）。

## 架构概览

```text
Desktop Gemini / Web UI / Antigravity (agy)
        │
        ├── HTTP REST + WebSocket (127.0.0.1:8765)
        │     ├── /api/gemini/*    双向 UIA 控制（status / open / send / read / init-protocol）
        │     ├── /api/tasks/*     队列投递、审批放行、取消、重跑、删除与清理
        │     └── /ws              实时日志流、状态与回执推送
        │
        └── Folder Queue Engine (SQLite WAL + Asyncio)
              inbox/ ──▶ Watcher (SHA-256 + Safety Guard)
                            ├── 命中高危规则 ──▶ blocked/（等待人工放行）
                            └── 通过 ──▶ queue/ ──▶ Executor ──▶ outbox/LATEST_RESULT.md
                                                                        │
                                                                 Auto-Wake (UIA)
                                                                        ▼
                                                             Desktop Gemini 继续下一轮
```

## 快速开始（Windows 10 / 11）

### 1. 安装依赖

要求 Python 3.10+ 与官方桌面版 Google Gemini（`%LOCALAPPDATA%\Google\Gemini\Gemini.exe`）。

```powershell
git clone https://github.com/JRZhang2004/gemini-bridge-studio.git
cd gemini-bridge-studio
pip install -r requirements.txt
```

### 2. 启动控制台

```powershell
# 命令行启动并自动打开浏览器
python run_studio.py --open-browser

# 或双击 start_bridge_studio.bat
# 或使用无黑窗单实例启动器（可绑桌面快捷方式 & 全局热键）
pythonw launch_studio.pyw --app
```

> 可通过环境变量 `GEMINI_BRIDGE_PYTHON` 指定自定义 Python 解释器；如不希望启动时自动同步 `~/.gemini/config/`，可加 `--no-agy-sync`。

### 3. 首次连接桌面 Gemini

1. 打开桌面版 Google Gemini，新建对话并切换至 **任务模式**，挂载你的工作区目录。
2. 在 Web 控制台（`http://127.0.0.1:8765`）点击 **「注入协议」**，向当前会话发送 [PROTOCOL_PROMPT.md](PROTOCOL_PROMPT.md)。
3. 之后即可在控制台直接派单，或让 `agy` 自动将大块编码/调研任务拆分给桌面 Gemini 并行完成。

## Antigravity (`agy`) 自动注入管理

```powershell
python install_agy_integration.py --status     # 查看同步状态
python install_agy_integration.py              # 手动同步全局规则与 SessionStart Hook
python install_agy_integration.py --uninstall  # 一键移除（保留你原有个人规则）
```

## 主要 API 接口

| 接口 | 说明 |
| --- | --- |
| `GET /api/health` | 运行状态、队列统计与工作目录 |
| `GET /api/gemini/status[?force=1]` | 探测桌面 Gemini 在线状态、模型与挂载目录 |
| `POST /api/gemini/open` | 启动或前置桌面 Gemini 窗口 |
| `POST /api/gemini/prepare-workspace` | 一键新建会话 + 切任务模式 + 自动挂载目录（可选顺手注入协议） |
| `POST /api/gemini/init-protocol` | 向当前桌面 Gemini 对话注入本地队列协议 |
| `POST /api/gemini/send` | 发送提示词（`{prompt, wait, timeout_s}`） |
| `POST /api/gemini/read` | 读取最新一条 Markdown 回复 |
| `GET/POST /api/tasks` | 查询或原子投递 JSON / Markdown 任务 |
| `POST /api/tasks/{id}/approve\|replay\|cancel` | 人工放行 / 重跑 / 中止任务 |
| `DELETE /api/tasks/{id}` / `POST /api/tasks/purge` | 删除单条或批量清理已结束任务 |
| `GET/PUT /api/settings` | 读取或热更新调度、唤醒模板与正则拦截规则 |
| `WS /ws` | 实时日志、任务变更与状态快照推送 |

## 运行测试

```powershell
python -m unittest discover -s tests -v
```

## 开源协议

[MIT License](LICENSE)
