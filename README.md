# Gemini-use-Claude-cli

让 **Google 官方 Gemini Windows 客户端** 通过远程 **Streamable HTTP MCP** 协议，安全调用本机的 **Claude Code CLI** 执行编码、重构、排查、测试等工程任务，并在 Gemini 对话中或浏览器里实时查看执行日志。

> **分工模式**：Gemini 负责对话沟通、需求拆解与方案规划；本机 Claude Code CLI 负责读写代码仓库、执行命令与验证；完成后自动把摘要、变更结果和 `session_id` 回传给 Gemini 向你汇报。

---

## 核心特性

- **原生兼容 Gemini 官方客户端**：基于官方 `mcp` Python SDK (`MCPServer`) 实现无状态 Streamable HTTP MCP 服务端，无需任何第三方未维护的 `stdio` 包装器。
- **异步任务防超时**：针对云端 MCP 单次请求超时限制，采用 `start_claude_task` + `get_claude_task` 异步轮询架构，支持跑数分钟的复杂编码任务。
- **双端实时日志查看**：
  - 对话内通过 `get_claude_logs` 工具直接查看格式化进度与报错；
  - 内置暗色网页终端 `/{SECRET_TOKEN}/logs/{task_id}`，通过 **SSE** 实时刷屏输出，并同步落盘到 `logs/<task_id>.log` 与 `logs/<task_id>.jsonl`。
- **多轮上下文续写**：自动捕获并保存 Claude CLI 的 `session_id`，后续微调可直接 `--resume` 延续同一会话上下文。
- **一键隧道启动**：内置 `start.ps1`，默认通过 Windows 自带 `ssh.exe` 走 443 端口拉起 Pinggy HTTPS 隧道（免注册、兼容代理网络、无 `trycloudflare.com` 429 限流），也支持 `-Tunnel cloudflare`。
- **安全隔离**：自动生成 64 位随机 `SECRET_TOKEN` 作为 URL 路径鉴权，并支持通过 `ALLOWED_ROOTS` 限制 Claude CLI 可操作的工作目录白名单。

---

## 系统架构流程图

```mermaid
flowchart LR
    U["用户 (Gemini Windows 客户端)"] -->|"自然语言需求 / @关联应用"| G["Google Gemini 云端"]
    G -->|"Streamable HTTP (HTTPS POST)"| T["HTTPS 隧道 (Pinggy 443 / Cloudflare)"]
    T -->|"转发至 127.0.0.1:8765"| S["本地 MCP 服务 (server.py)"]
    S -->|"异步调度"| M["任务管理器 (TaskManager)"]
    M -->|"subprocess: claude -p --output-format stream-json"| C["本机 Claude Code CLI"]
    C -->|"读写代码 / 执行命令"| P["本地项目目录 (cwd)"]
    C -->|"实时 JSONL 流"| M
    M -->|"格式化日志 + 落盘"| L["logs/*.log & logs/*.jsonl"]
    M -->|"SSE 实时推送"| W["浏览器实时日志页 (/logs/task_id)"]
    S -->|"返回 task_id / summary / logs"| G
    G -->|"汇总结果与日志链接"| U
```

---

## 任务执行时序图

```mermaid
sequenceDiagram
    actor User as 用户
    participant Gemini as Gemini 客户端/云端
    participant MCP as 本地 MCP 服务 (server.py)
    participant Claude as 本机 Claude CLI

    User->>Gemini: @关联应用 提出编码/排查需求 (含项目路径 cwd)
    Gemini->>MCP: start_claude_task(prompt, cwd)
    MCP->>Claude: 后台启动 claude -p ... --output-format stream-json
    MCP-->>Gemini: 立即返回 task_id 与实时 log_url

    loop 异步轮询与日志查看
        Gemini->>MCP: get_claude_task(task_id) / get_claude_logs(task_id)
        Claude-->>MCP: 持续输出 tool_use / tool_result / 思考进度
        MCP-->>Gemini: 返回 running 状态与最新格式化日志
    end

    Claude-->>MCP: 输出最终 result 与 session_id，进程退出
    MCP-->>Gemini: 返回 completed 状态与完整 summary
    Gemini-->>User: 汇报改动摘要、风险点、session_id 及 log_url

    opt 后续多轮微调
        User->>Gemini: 继续修改某个细节
        Gemini->>MCP: start_claude_task(prompt, cwd, session_id)
        MCP->>Claude: 使用 --resume session_id 延续上下文
    end
```

---

## 效果展示

### 1. 在 Gemini 客户端内直接查看任务状态、日志摘要与实时日志链接

![Gemini 对话中查看任务进度与摘要](docs/images/gemini-chat-progress.jpg)

### 2. 点开 `log_url` 在浏览器中实时刷屏查看 Claude CLI 执行细节

![浏览器 SSE 实时日志终端](docs/images/realtime-log-viewer.jpg)

---

## 暴露的 MCP 工具一览

| 工具名 | 作用说明 | 关键参数 |
| :--- | :--- | :--- |
| `start_claude_task` | 在指定本地目录异步启动 Claude CLI 任务，返回 `task_id` 与 `log_url` | `prompt`, `cwd`, `session_id` (可选), `permission_mode` |
| `get_claude_task` | 查询任务状态、最终摘要 (`summary`)、`session_id` 与最近日志 | `task_id`, `include_logs_tail` |
| `get_claude_logs` | 获取格式化后的执行日志，方便在 Gemini 对话内直接查看 | `task_id`, `tail`, `offset` |
| `list_claude_tasks` | 列出最近的 Claude CLI 任务记录 | `limit` |
| `cancel_claude_task` | 终止正在运行的 Claude CLI 任务 | `task_id` |

---

## 快速开始

### 1. 环境准备

- Windows 10 / 11（已内置 `ssh.exe`）
- Python 3.10+
- 已安装并完成登录的 [Claude Code CLI](https://docs.anthropic.com/en/docs/claude-code)（终端可直接运行 `claude --version`）

### 2. 克隆与安装依赖

```powershell
git clone https://github.com/yiyuzhou/Gemini-use-Claude-cli.git
cd Gemini-use-Claude-cli
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
```

### 3. 一键启动服务与 HTTPS 隧道

```powershell
.\start.ps1
```

- 默认使用走 **443 端口的 Pinggy HTTPS 隧道**（免注册、兼容代理环境，单次有效 60 分钟）。
- 如需使用 Cloudflare Quick Tunnel（需先安装 `cloudflared`），可运行：
  ```powershell
  .\start.ps1 -Tunnel cloudflare
  ```

启动成功后，终端会打印类似如下绿色提示：

```text
https://xxxx-xxxx.run.pinggy-free.link/<64位随机密钥>/mcp
```

### 4. 在 Gemini Windows 客户端中连接

1. 打开 Gemini Windows 客户端 -> **自定义 / 关联应用** -> **+ 自定义**。
2. **MCP 服务器网址**：粘贴上面终端打印的完整 `https://.../<密钥>/mcp` 地址。
3. **其他设置（OAuth 客户端 ID / 密钥）**：留空即可（服务已通过 64 位随机路径密钥做 URL 鉴权）。
4. 点击 **下一步** 完成关联，随后在对话中输入 `@` 选中该应用即可开始派发编码任务。

---

## 配置说明与安全建议

首次运行 `start.ps1` 会自动从 `.env.example` 生成 `.env` 并写入随机 `SECRET_TOKEN`。常用配置项如下：

- `SECRET_TOKEN`：64 位随机路径密钥，用于隔离未授权访问；切勿泄露到公开仓库。
- `CLAUDE_CMD`：Claude CLI 可执行文件路径；留空时会自动从系统 `PATH` 查找 `claude.cmd` / `claude`。
- `ALLOWED_ROOTS`：**强烈建议配置**，限制 Claude CLI 仅允许操作指定根目录（多个目录用英文逗号分隔，例如 `ALLOWED_ROOTS=D:\workspace,C:\Projects`）。
- `PUBLIC_BASE_URL`：可选；若使用固定域名的反向代理或 Cloudflare Named Tunnel，可在此指定固定公网地址（如 `https://claude-mcp.yourdomain.com`）。

> **提示**：免费 Pinggy 隧道单次有效 60 分钟，到期后在终端按 `Ctrl+C` 重跑 `.\start.ps1` 并更新 Gemini 关联应用中的网址即可；如果需要永久固定域名，可在 Cloudflare Zero Trust 免费创建 Named Tunnel。
