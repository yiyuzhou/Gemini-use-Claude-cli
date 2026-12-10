from __future__ import annotations

import asyncio
import html
import json
import os
import secrets
import shutil
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import uvicorn
from dotenv import load_dotenv
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from task_manager import TaskManager

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

HOST = os.getenv("HOST", "127.0.0.1").strip() or "127.0.0.1"
PORT = int(os.getenv("PORT", "8765").strip() or "8765")
SECRET_TOKEN = os.getenv("SECRET_TOKEN", "").strip()
if not SECRET_TOKEN:
    SECRET_TOKEN = secrets.token_hex(32)

CLAUDE_CMD = (
    os.getenv("CLAUDE_CMD", "").strip()
    or shutil.which("claude.cmd")
    or shutil.which("claude")
    or "claude.cmd"
)
ALLOWED_ROOTS = [p.strip() for p in os.getenv("ALLOWED_ROOTS", "").split(",") if p.strip()]
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")

_request_base_url: ContextVar[str] = ContextVar("request_base_url", default=f"http://{HOST}:{PORT}")

manager = TaskManager(
    claude_cmd=CLAUDE_CMD,
    logs_dir=BASE_DIR / "logs",
    allowed_roots=ALLOWED_ROOTS,
)


def _current_base_url() -> str:
    if PUBLIC_BASE_URL:
        return PUBLIC_BASE_URL
    return _request_base_url.get()


def _log_url(task_id: str) -> str:
    return f"{_current_base_url()}/{SECRET_TOKEN}/logs/{task_id}"


mcp = MCPServer(
    name="claude-cli-bridge",
    instructions=(
        "你可以通过本服务把本地编码、重构、调试、运行测试等任务外包给本机的 Claude Code CLI。"
        "由于编码任务通常耗时数十秒到数分钟，请遵循以下工作流：\n"
        "1. 调用 start_claude_task(prompt, cwd) 启动异步任务，立即拿到 task_id 和实时日志链接 log_url。\n"
        "2. 轮询 get_claude_task(task_id) 检查 status（running / completed / failed / cancelled）。\n"
        "3. 如果用户想在对话中查看执行过程或报错，调用 get_claude_logs(task_id) 读取最新日志。\n"
        "4. 任务完成后，把 summary、修改情况、session_id 和 log_url 汇报给用户；若用户要继续微调同一任务，下次传入同一个 session_id 即可延续上下文。"
    ),
)


@mcp.tool()
async def start_claude_task(
    prompt: str,
    cwd: str,
    session_id: str = "",
    permission_mode: str = "acceptEdits",
) -> dict[str, Any]:
    """
    在本地指定项目目录异步启动 Claude Code CLI 执行编码任务。

    参数:
    - prompt: 给 Claude Code 的完整任务指令（建议包含目标、验收标准、需要运行的测试命令等）。
    - cwd: 本地项目根目录的绝对路径，例如 C:\\Users\\admin\\Projects\\my-app。
    - session_id: 可选；传入之前任务返回的 session_id 可延续同一上下文继续修改。
    - permission_mode: 权限模式，默认 acceptEdits（自动允许文件编辑），可选 default / acceptEdits / plan / bypassPermissions / dontAsk。
    """
    task = await manager.start_task(
        prompt=prompt,
        cwd=cwd,
        session_id=session_id,
        permission_mode=permission_mode,
    )
    return {
        "task_id": task.task_id,
        "status": task.status,
        "cwd": task.cwd,
        "session_id": task.session_id,
        "log_url": _log_url(task.task_id),
        "next_step": "请调用 get_claude_task(task_id) 轮询进度，或调用 get_claude_logs(task_id) 查看实时日志。",
    }


@mcp.tool()
async def get_claude_task(task_id: str, include_logs_tail: int = 30) -> dict[str, Any]:
    """
    查询 Claude CLI 任务状态、最终结果摘要 (summary)、session_id 及最近日志。
    """
    task = manager.get_task(task_id)
    data = task.to_dict(include_logs_tail=include_logs_tail)
    data["log_url"] = _log_url(task.task_id)
    return data


@mcp.tool()
async def get_claude_logs(task_id: str, tail: int = 80, offset: int = 0) -> dict[str, Any]:
    """
    获取 Claude CLI 任务格式化后的执行日志（工具调用、命令输出、报错等），方便直接在对话里展示给用户。
    - offset=0 且 tail>0 时返回最后 tail 行；
    - offset>0 时从第 offset 行开始向后读取。
    """
    data = manager.get_logs(task_id=task_id, tail=tail, offset=offset)
    data["log_url"] = _log_url(task_id)
    return data


@mcp.tool()
async def list_claude_tasks(limit: int = 10) -> dict[str, Any]:
    """
    列出最近的 Claude CLI 任务列表。
    """
    items = manager.list_tasks(limit=limit)
    for item in items:
        item["log_url"] = _log_url(item["task_id"])
    return {"tasks": items}


@mcp.tool()
async def cancel_claude_task(task_id: str) -> dict[str, Any]:
    """
    终止正在运行的 Claude CLI 任务。
    """
    task = manager.cancel_task(task_id)
    return {
        "task_id": task.task_id,
        "status": task.status,
        "finished_at": task.finished_at,
        "log_url": _log_url(task.task_id),
    }


@mcp.custom_route(f"/{SECRET_TOKEN}/health", methods=["GET"])
async def health_check(_request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "claude_cmd": CLAUDE_CMD})


@mcp.custom_route(f"/{SECRET_TOKEN}/logs/{{task_id}}/stream", methods=["GET"])
async def stream_task_logs(request: Request) -> StreamingResponse | JSONResponse:
    task_id = request.path_params["task_id"]
    try:
        task = manager.get_task(task_id)
    except KeyError:
        return JSONResponse({"error": "Task not found"}, status_code=404)

    async def event_generator():
        queue: asyncio.Queue[str | None] = asyncio.Queue()
        existing = list(task.logs)
        task.subscribers.add(queue)
        try:
            for line in existing:
                yield f"data: {json.dumps({'line': line}, ensure_ascii=False)}\n\n"
            if task.status != "running":
                yield f"event: done\ndata: {json.dumps({'status': task.status})}\n\n"
                return
            while True:
                if await request.is_disconnected():
                    break
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if item is None:
                    yield f"event: done\ndata: {json.dumps({'status': task.status})}\n\n"
                    break
                yield f"data: {json.dumps({'line': item}, ensure_ascii=False)}\n\n"
        finally:
            task.subscribers.discard(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@mcp.custom_route(f"/{SECRET_TOKEN}/logs/{{task_id}}", methods=["GET"])
async def view_task_logs(request: Request) -> HTMLResponse | PlainTextResponse:
    task_id = request.path_params["task_id"]
    try:
        task = manager.get_task(task_id)
    except KeyError:
        return PlainTextResponse(f"Task {task_id} not found", status_code=404)

    stream_url = f"/{SECRET_TOKEN}/logs/{html.escape(task_id)}/stream"
    page = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Claude CLI 日志 - {html.escape(task.task_id)}</title>
  <style>
    :root {{ color-scheme: dark; }}
    body {{
      margin: 0; padding: 20px; background: #0d1117; color: #e6edf3;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    }}
    .card {{
      max-width: 1100px; margin: 0 auto; background: #161b22;
      border: 1px solid #30363d; border-radius: 10px; overflow: hidden;
    }}
    .header {{
      padding: 16px 20px; border-bottom: 1px solid #30363d;
      display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between;
    }}
    .meta {{ font-size: 13px; color: #8b949e; line-height: 1.6; }}
    .badge {{
      padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 600;
      background: #1f6feb33; color: #58a6ff; border: 1px solid #1f6feb66;
    }}
    .badge.completed {{ background: #23863633; color: #3fb950; border-color: #23863666; }}
    .badge.failed, .badge.cancelled {{ background: #da363333; color: #f85149; border-color: #da363366; }}
    pre {{
      margin: 0; padding: 16px 20px; min-height: 420px; max-height: 75vh; overflow: auto;
      font-size: 13px; line-height: 1.55; white-space: pre-wrap; word-break: break-word;
    }}
  </style>
</head>
<body>
  <div class="card">
    <div class="header">
      <div>
        <div><strong>Claude CLI 实时日志</strong> · task_id: <code>{html.escape(task.task_id)}</code></div>
        <div class="meta">
          目录: <code>{html.escape(task.cwd)}</code><br/>
          指令: {html.escape(task.prompt[:200])}
        </div>
      </div>
      <span id="status" class="badge {html.escape(task.status)}">{html.escape(task.status)}</span>
    </div>
    <pre id="log"></pre>
  </div>
  <script>
    const logEl = document.getElementById("log");
    const statusEl = document.getElementById("status");
    const es = new EventSource("{stream_url}");
    es.onmessage = (ev) => {{
      const payload = JSON.parse(ev.data);
      logEl.textContent += payload.line + "\\n";
      logEl.scrollTop = logEl.scrollHeight;
    }};
    es.addEventListener("done", (ev) => {{
      const payload = JSON.parse(ev.data);
      statusEl.textContent = payload.status;
      statusEl.className = "badge " + payload.status;
      es.close();
    }});
  </script>
</body>
</html>"""
    return HTMLResponse(page)


class BaseUrlCaptureMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers", [])}
            proto = headers.get("x-forwarded-proto", scope.get("scheme", "http"))
            host = headers.get("x-forwarded-host") or headers.get("host") or f"{HOST}:{PORT}"
            token = _request_base_url.set(f"{proto}://{host}")
            try:
                await self.app(scope, receive, send)
            finally:
                _request_base_url.reset(token)
        else:
            await self.app(scope, receive, send)


def create_app() -> ASGIApp:
    starlette_app = mcp.streamable_http_app(
        streamable_http_path=f"/{SECRET_TOKEN}/mcp",
        json_response=True,
        stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    return BaseUrlCaptureMiddleware(starlette_app)


app = create_app()

if __name__ == "__main__":
    print(f"[claude-cli-bridge] Listening on http://{HOST}:{PORT}")
    print(f"[claude-cli-bridge] Local MCP path: http://{HOST}:{PORT}/{SECRET_TOKEN}/mcp")
    print(f"[claude-cli-bridge] Local Health:   http://{HOST}:{PORT}/{SECRET_TOKEN}/health")
    uvicorn.run(app, host=HOST, port=PORT, log_level="info")
