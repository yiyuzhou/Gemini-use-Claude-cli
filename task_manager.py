from __future__ import annotations

import asyncio
import json
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any


def _now_hms() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _truncate(text: str, max_len: int = 300) -> str:
    text = text.replace("\r\n", "\n").strip()
    if len(text) <= max_len:
        return text
    return text[:max_len] + " ...[truncated]"


@dataclass
class ClaudeTask:
    task_id: str
    prompt: str
    cwd: str
    permission_mode: str
    status: str = "running"  # running | completed | failed | cancelled
    session_id: str = ""
    created_at: str = field(default_factory=_now_iso)
    finished_at: str = ""
    exit_code: int | None = None
    summary: str = ""
    error: str = ""
    logs: list[str] = field(default_factory=list)
    subscribers: set[asyncio.Queue[str | None]] = field(default_factory=set)
    process: asyncio.subprocess.Process | None = field(default=None, repr=False)
    log_file: Path | None = None
    jsonl_file: Path | None = None

    def append_log(self, line: str) -> None:
        self.logs.append(line)
        if self.log_file is not None:
            with self.log_file.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        for q in list(self.subscribers):
            q.put_nowait(line)

    def finish_subscribers(self) -> None:
        for q in list(self.subscribers):
            q.put_nowait(None)

    def to_dict(self, include_logs_tail: int = 30) -> dict[str, Any]:
        tail_logs = self.logs[-include_logs_tail:] if include_logs_tail > 0 else []
        return {
            "task_id": self.task_id,
            "status": self.status,
            "cwd": self.cwd,
            "permission_mode": self.permission_mode,
            "session_id": self.session_id,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "exit_code": self.exit_code,
            "summary": self.summary,
            "error": self.error,
            "total_log_lines": len(self.logs),
            "recent_logs": tail_logs,
        }


class TaskManager:
    def __init__(self, claude_cmd: str, logs_dir: Path, allowed_roots: list[str] | None = None) -> None:
        self.claude_cmd = claude_cmd
        self.logs_dir = logs_dir
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.allowed_roots = [Path(r).resolve() for r in (allowed_roots or []) if r.strip()]
        self.tasks: dict[str, ClaudeTask] = {}

    def _validate_cwd(self, cwd: str) -> Path:
        if not cwd or not cwd.strip():
            raise ValueError("cwd 不能为空，请提供本地项目目录的绝对路径。")
        target = Path(cwd).expanduser().resolve()
        if not target.exists() or not target.is_dir():
            raise ValueError(f"工作目录不存在或不是文件夹: {target}")
        if self.allowed_roots:
            allowed = any(target == root or root in target.parents for root in self.allowed_roots)
            if not allowed:
                roots_str = ", ".join(str(r) for r in self.allowed_roots)
                raise ValueError(f"工作目录不在 ALLOWED_ROOTS 白名单内 ({roots_str}): {target}")
        return target

    async def start_task(
        self,
        prompt: str,
        cwd: str,
        session_id: str = "",
        permission_mode: str = "acceptEdits",
    ) -> ClaudeTask:
        if not prompt or not prompt.strip():
            raise ValueError("prompt 不能为空。")
        target_cwd = self._validate_cwd(cwd)

        allowed_modes = {"default", "acceptEdits", "plan", "bypassPermissions", "dontAsk"}
        if permission_mode not in allowed_modes:
            raise ValueError(f"不支持的 permission_mode: {permission_mode}，可选: {', '.join(sorted(allowed_modes))}")

        task_id = uuid.uuid4().hex[:10]
        log_file = self.logs_dir / f"{task_id}.log"
        jsonl_file = self.logs_dir / f"{task_id}.jsonl"

        task = ClaudeTask(
            task_id=task_id,
            prompt=prompt,
            cwd=str(target_cwd),
            permission_mode=permission_mode,
            session_id=session_id.strip(),
            log_file=log_file,
            jsonl_file=jsonl_file,
        )
        self.tasks[task_id] = task

        cmd = [
            self.claude_cmd,
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            "--verbose",
            "--permission-mode",
            permission_mode,
        ]
        if task.session_id:
            cmd.extend(["--resume", task.session_id])

        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["FORCE_COLOR"] = "0"

        task.append_log(f"[{_now_hms()}] [START] task_id={task_id} cwd={target_cwd} mode={permission_mode}")
        if task.session_id:
            task.append_log(f"[{_now_hms()}] [RESUME] session_id={task.session_id}")

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(target_cwd),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                limit=4 * 1024 * 1024,
            )
        except Exception as exc:
            task.status = "failed"
            task.error = f"启动 Claude CLI 失败: {exc}"
            task.finished_at = _now_iso()
            task.append_log(f"[{_now_hms()}] [ERROR] {task.error}")
            task.finish_subscribers()
            return task

        task.process = proc
        asyncio.create_task(self._monitor_process(task, proc))
        return task

    async def _monitor_process(self, task: ClaudeTask, proc: asyncio.subprocess.Process) -> None:
        async def _read_stdout() -> None:
            assert proc.stdout is not None
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if not line:
                    continue
                if task.jsonl_file is not None:
                    with task.jsonl_file.open("a", encoding="utf-8") as f:
                        f.write(line + "\n")
                self._handle_stream_json_line(task, line)

        async def _read_stderr() -> None:
            assert proc.stderr is not None
            while True:
                raw = await proc.stderr.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if line:
                    task.append_log(f"[{_now_hms()}] [STDERR] {line}")

        try:
            await asyncio.gather(_read_stdout(), _read_stderr())
            rc = await proc.wait()
            task.exit_code = rc
            task.finished_at = _now_iso()
            if task.status != "cancelled":
                task.status = "completed" if rc == 0 else "failed"
                if rc != 0 and not task.error:
                    task.error = f"Claude CLI exited with code {rc}"
            task.append_log(f"[{_now_hms()}] [DONE] status={task.status} exit_code={rc}")
        except Exception as exc:
            task.status = "failed"
            task.error = f"监控任务异常: {exc}"
            task.finished_at = _now_iso()
            task.append_log(f"[{_now_hms()}] [ERROR] {task.error}")
        finally:
            task.finish_subscribers()

    def _handle_stream_json_line(self, task: ClaudeTask, line: str) -> None:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            task.append_log(f"[{_now_hms()}] [RAW] {_truncate(line, 400)}")
            return

        if isinstance(event, dict) and event.get("session_id"):
            task.session_id = str(event["session_id"])

        ev_type = event.get("type", "")
        if ev_type == "system":
            subtype = event.get("subtype", "")
            if subtype == "init":
                model = event.get("model", "")
                task.append_log(
                    f"[{_now_hms()}] [INIT] model={model} session_id={task.session_id}"
                )
            else:
                task.append_log(f"[{_now_hms()}] [SYSTEM:{subtype}]")
            return

        if ev_type == "assistant":
            msg = event.get("message", {})
            contents = msg.get("content", []) if isinstance(msg, dict) else []
            for block in contents:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    text = str(block.get("text", "")).strip()
                    if text:
                        task.append_log(f"[{_now_hms()}] [CLAUDE] {_truncate(text, 500)}")
                elif btype == "tool_use":
                    name = block.get("name", "tool")
                    inp = block.get("input", {})
                    detail = self._summarize_tool_input(name, inp)
                    task.append_log(f"[{_now_hms()}] [TOOL] {name}{detail}")
            return

        if ev_type == "user":
            msg = event.get("message", {})
            contents = msg.get("content", []) if isinstance(msg, dict) else []
            for block in contents:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_result":
                    is_err = block.get("is_error", False)
                    raw_content = block.get("content", "")
                    if isinstance(raw_content, list):
                        parts = [
                            str(p.get("text", ""))
                            for p in raw_content
                            if isinstance(p, dict) and p.get("text")
                        ]
                        text = "\n".join(parts)
                    else:
                        text = str(raw_content)
                    tag = "TOOL_ERR" if is_err else "TOOL_OK"
                    task.append_log(f"[{_now_hms()}] [{tag}] {_truncate(text, 280)}")
            return

        if ev_type == "result":
            result_text = str(event.get("result", "")).strip()
            if result_text:
                task.summary = result_text
            is_error = bool(event.get("is_error", False))
            if is_error and not task.error:
                task.error = result_text or "Claude CLI reported an error"
            cost = event.get("total_cost_usd")
            dur = event.get("duration_ms")
            meta_parts = []
            if dur is not None:
                meta_parts.append(f"duration={dur}ms")
            if cost is not None:
                meta_parts.append(f"cost=${cost:.4f}")
            meta = f" ({', '.join(meta_parts)})" if meta_parts else ""
            task.append_log(f"[{_now_hms()}] [RESULT]{meta} {_truncate(result_text, 600)}")

    @staticmethod
    def _summarize_tool_input(name: str, inp: Any) -> str:
        if not isinstance(inp, dict) or not inp:
            return ""
        for key in ("command", "file_path", "path", "pattern", "query", "description"):
            if key in inp and inp[key]:
                return f" -> {key}={_truncate(str(inp[key]), 180)}"
        keys = ", ".join(list(inp.keys())[:4])
        return f" ({keys})"

    def get_task(self, task_id: str) -> ClaudeTask:
        task = self.tasks.get(task_id)
        if not task:
            raise KeyError(f"未找到 task_id={task_id}")
        return task

    def get_logs(self, task_id: str, tail: int = 80, offset: int = 0) -> dict[str, Any]:
        task = self.get_task(task_id)
        total = len(task.logs)
        if offset > 0:
            sliced = task.logs[offset:]
            if tail > 0:
                sliced = sliced[:tail]
        else:
            sliced = task.logs[-tail:] if tail > 0 else list(task.logs)
        return {
            "task_id": task.task_id,
            "status": task.status,
            "total_lines": total,
            "returned_lines": len(sliced),
            "lines": sliced,
        }

    def list_tasks(self, limit: int = 10) -> list[dict[str, Any]]:
        items = list(self.tasks.values())
        items.sort(key=lambda t: t.created_at, reverse=True)
        return [
            {
                "task_id": t.task_id,
                "status": t.status,
                "cwd": t.cwd,
                "session_id": t.session_id,
                "created_at": t.created_at,
                "finished_at": t.finished_at,
                "prompt": _truncate(t.prompt, 120),
            }
            for t in items[:limit]
        ]

    def cancel_task(self, task_id: str) -> ClaudeTask:
        task = self.get_task(task_id)
        if task.status != "running" or task.process is None:
            return task
        task.status = "cancelled"
        task.finished_at = _now_iso()
        try:
            task.process.terminate()
        except ProcessLookupError:
            pass
        task.append_log(f"[{_now_hms()}] [CANCELLED] Task terminated by user.")
        return task
