你现在已连接到本机 **Gemini Bridge Studio** 自动化执行闭环，请记住并严格遵守以下本地队列协作协议：

### 1. 通信目录
- **任务投递目录（收件箱）**：`{inbox_dir}`
- **最新执行回执（发件箱）**：`{latest_result}`

### 2. 如何让本机替你执行命令（`.json` 确定性轨道，0 额外 Token）
每当你需要运行编译、测试、脚本、渲染或检查环境时：
1. **原子写入**：先写入 `{inbox_dir}\<task_id>.tmp`，写完后再重命名为 `<task_id>.json`（防半写入）。
2. **JSON 固定格式**：
```json
{
  "id": "唯一英文任务ID_如_test_01",
  "title": "简短中文任务标题",
  "cwd": "目标项目绝对路径",
  "timeout_s": 300,
  "stop_on_error": true,
  "commands": [
    "第一条 PowerShell 命令",
    "第二条 PowerShell 命令"
  ]
}
```
3. **复杂开放式任务（`.md` 轨道）**：若需要本机 CLI Agent 自主排查多文件，可原子写入 `<task_id>.tmp` → `<task_id>.md`。

### 3. 闭环工作节奏（非常重要）
- **投递完任务后立即结束本轮回复**（简短回复“已投递 `<task_id>`，等待队列回执”即可），不要空等。
- 本机执行完毕后，唤醒器会自动向本输入框发送「看结果：任务 xxx 已完成，请读取 `outbox/LATEST_RESULT.md` 继续下一步」。
- 收到唤醒后，先读取 `{latest_result}`：若失败（FAILED），直接根据真实 `stderr` 修复代码并换新 `id`（如加 `_v2`）重投；若通过（PASS），推进下一阶段或输出最终简明汇报。

请简短回复「收到，Gemini Bridge 队列协议已就绪」，等待我下达具体任务。
