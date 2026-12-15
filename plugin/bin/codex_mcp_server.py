#!/usr/bin/env python3
"""Zero-dependency concurrent MCP Stdio Server for Codex Executor plugin."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
import sys
import threading
import traceback
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from codex_engine import (  # noqa: E402
    CodexDispatcher,
    RUNS_DIR,
    REASONING_EFFORTS,
    format_models_report,
    format_task_report,
    list_available_models,
    remove_isolated_worktree,
)

SUPPORTED_PROTOCOLS = ["2025-06-18", "2025-03-26", "2024-11-05"]
DEFAULT_MCP_WAIT_SECONDS = 120
MAX_MCP_WAIT_SECONDS = 150.0


def _mcp_wait_seconds(args: dict[str, Any], minimum: float, default: int = DEFAULT_MCP_WAIT_SECONDS) -> float:
    seconds = float(args.get("wait_seconds", default))
    if not math.isfinite(seconds):
        raise ValueError("wait_seconds must be finite.")
    return max(minimum, min(seconds, MAX_MCP_WAIT_SECONDS))


def plugin_version() -> str:
    try:
        manifest = json.loads((SCRIPT_DIR.parent / "plugin.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        manifest = None
    version = manifest.get("version") if isinstance(manifest, dict) else None
    return version.strip() if isinstance(version, str) and version.strip() else "1.2.1"


DESIGN_INTENT_SCHEMA = {
    "type": "string",
    "description": "Why the design works and what simplification to preserve. A task can override the batch intent.",
}

REASONING_EFFORT_SCHEMA = {
    "type": "string",
    "enum": list(REASONING_EFFORTS),
    "description": "Optional reasoning effort override. Omit to use configured defaults.",
}

WAIT_SECONDS_SCHEMA = {
    "type": "number",
    "default": DEFAULT_MCP_WAIT_SECONDS,
    "description": (
        f"Seconds to wait per MCP call (maximum {MAX_MCP_WAIT_SECONDS:g} seconds, shared across a batch). "
        "Unfinished tasks continue in the background and return RUNNING with a task_id. "
        "Use codex_task_status to wait further."
    ),
}

TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "name": "codex_execute",
        "description": (
            "Dispatch a structured implementation task from the Planner (Antigravity) to Codex CLI "
            "for autonomous code editing, command execution, and verification. Returns task_id, "
            "codex_thread_id (for follow-up fixes via codex_resume), executed commands, git diff "
            "snapshot, and Codex's final summary."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workdir": {
                    "type": "string",
                    "description": "Absolute path to the target project/workspace directory.",
                },
                "title": {
                    "type": "string",
                    "description": "Concise task title (e.g., 'Implement rate limiter middleware').",
                },
                "goal": {
                    "type": "string",
                    "description": "Clear engineering objective describing what Codex must achieve.",
                },
                "design_intent": DESIGN_INTENT_SCHEMA,
                "context": {
                    "type": "string",
                    "description": "Relevant codebase findings, architecture notes, and interfaces gathered by Planner.",
                },
                "steps": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Ordered implementation steps for Codex to follow.",
                },
                "target_files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Files expected to be created or modified.",
                },
                "acceptance_criteria": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Concrete test commands and verification criteria Codex must satisfy.",
                },
                "constraints": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Boundaries/guardrails (e.g., 'Do not alter existing DB schema').",
                },
                "sandbox": {
                    "type": "string",
                    "enum": ["workspace-write", "read-only", "danger-full-access"],
                    "default": "workspace-write",
                    "description": "Codex execution sandbox policy. Default is 'workspace-write'.",
                },
                "audit_only": {
                    "type": "boolean",
                    "default": False,
                    "description": "Request a read-only design audit in the prompt. Sandbox permissions stay as selected.",
                },
                "isolate_worktree": {
                    "type": "boolean",
                    "default": False,
                    "description": "Run inside a dedicated Git worktree & branch (codex/<task_id>).",
                },
                "add_dirs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Extra directories writable alongside workdir.",
                },
                "reasoning_effort": REASONING_EFFORT_SCHEMA,
                "model": {
                    "type": "string",
                    "description": "Optional Codex model override (leave empty to use user default).",
                },
                "search": {
                    "type": "boolean",
                    "default": False,
                    "description": "Enable live web search inside Codex if external docs are needed.",
                },
                "wait_seconds": WAIT_SECONDS_SCHEMA,
            },
            "required": ["workdir", "goal"],
        },
    },
    {
        "name": "codex_resume",
        "description": (
            "Send follow-up instructions, bugfix feedback, or review rework requests to an existing "
            "Codex session (preserving full conversation & file context). Accepts either task_id "
            "returned by codex_execute or raw codex_thread_id."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "Previous task_id or codex_thread_id (UUID) to resume.",
                },
                "instructions": {
                    "type": "string",
                    "description": "Specific review feedback, fix instructions, or next step for Codex.",
                },
                "workdir": {
                    "type": "string",
                    "description": "Optional working directory override (auto-inferred from task_id if omitted).",
                },
                "title": {
                    "type": "string",
                    "description": "Optional short label for this follow-up turn.",
                },
                "sandbox": {
                    "type": "string",
                    "enum": ["workspace-write", "read-only", "danger-full-access"],
                    "description": "Optional sandbox override (defaults to previous task's sandbox).",
                },
                "reasoning_effort": REASONING_EFFORT_SCHEMA,
                "model": {
                    "type": "string",
                    "description": "Optional model override.",
                },
                "wait_seconds": WAIT_SECONDS_SCHEMA,
            },
            "required": ["target", "instructions"],
        },
    },
    {
        "name": "codex_parallel",
        "description": (
            "Run subtasks concurrently. By default, workers use Git worktrees when HEAD exists. "
            "For competing designs, start from a clean HEAD and set isolate_worktree=true on each task."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workdir": {
                    "type": "string",
                    "description": "Base repository or project directory.",
                },
                "design_intent": DESIGN_INTENT_SCHEMA,
                "tasks": {
                    "type": "array",
                    "description": "List of independent subtask specs to run in parallel.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"},
                            "goal": {"type": "string"},
                            "design_intent": DESIGN_INTENT_SCHEMA,
                            "context": {"type": "string"},
                            "steps": {"type": "array", "items": {"type": "string"}},
                            "target_files": {"type": "array", "items": {"type": "string"}},
                            "acceptance_criteria": {"type": "array", "items": {"type": "string"}},
                            "constraints": {"type": "array", "items": {"type": "string"}},
                            "workdir": {"type": "string"},
                            "sandbox": {
                                "type": "string",
                                "enum": ["workspace-write", "read-only", "danger-full-access"],
                            },
                            "model": {"type": "string"},
                            "reasoning_effort": REASONING_EFFORT_SCHEMA,
                            "isolate_worktree": {"type": "boolean"},
                        },
                        "required": ["title", "goal"],
                    },
                },
                "use_worktrees": {
                    "type": "boolean",
                    "default": True,
                    "description": "Isolate each subtask in its own Git worktree when repo has HEAD.",
                },
                "max_concurrency": {
                    "type": "integer",
                    "default": 3,
                    "description": "Maximum concurrent Codex processes (1-8).",
                },
                "sandbox": {
                    "type": "string",
                    "enum": ["workspace-write", "read-only", "danger-full-access"],
                    "default": "workspace-write",
                },
                "reasoning_effort": REASONING_EFFORT_SCHEMA,
                "model": {
                    "type": "string",
                    "description": "Optional Codex model override.",
                },
                "wait_seconds": WAIT_SECONDS_SCHEMA,
            },
            "required": ["workdir", "tasks"],
        },
    },
    {
        "name": "codex_task_status",
        "description": (
            "List recent Codex tasks (when task_id is omitted), wait further on a running background "
            "task_id, cancel a running task, or clean up an isolated Git worktree after merging."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Task ID to inspect/wait/cancel. Omit to list recent tasks.",
                },
                "wait_seconds": {
                    **WAIT_SECONDS_SCHEMA,
                    "default": 30,
                },
                "cancel": {
                    "type": "boolean",
                    "default": False,
                    "description": "Set true to terminate a running Codex task.",
                },
                "cleanup_worktree": {
                    "type": "boolean",
                    "default": False,
                    "description": "Remove the task's temporary Git worktree directory.",
                },
                "delete_branch": {
                    "type": "boolean",
                    "default": False,
                    "description": "When cleanup_worktree=true, also delete the temporary codex/<task_id> branch.",
                },
            },
        },
    },
    {
        "name": "codex_list_models",
        "description": "Read selectable models and their supported reasoning efforts from the local Codex cache.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class CodexMCPServer:
    def __init__(self) -> None:
        self.dispatcher = CodexDispatcher()
        self._write_lock = threading.Lock()
        self._req_lock = threading.Lock()
        self._inflight_tasks: dict[Any, str] = {}
        self._use_content_length = False
        self._pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="mcp-worker")

    def _send(self, message: dict[str, Any]) -> None:
        raw = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        with self._write_lock:
            if self._use_content_length:
                header = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
                sys.stdout.buffer.write(header + raw)
            else:
                sys.stdout.buffer.write(raw + b"\n")
            sys.stdout.buffer.flush()

    def _reply(self, req_id: Any, result: Any) -> None:
        self._send({"jsonrpc": "2.0", "id": req_id, "result": result})

    def _reply_error(self, req_id: Any, code: int, message: str) -> None:
        self._send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": code, "message": message},
            }
        )

    def _read_message(self) -> dict[str, Any] | None:
        while True:
            line = sys.stdin.buffer.readline()
            if not line:
                return None
            stripped = line.strip()
            if not stripped:
                continue

            if stripped.lower().startswith(b"content-length:"):
                self._use_content_length = True
                length = int(stripped.split(b":", 1)[1].strip())
                while True:
                    hdr = sys.stdin.buffer.readline()
                    if not hdr or hdr in (b"\r\n", b"\n"):
                        break
                body = sys.stdin.buffer.read(length)
                if not body:
                    return None
                return json.loads(body.decode("utf-8"))

            return json.loads(stripped.decode("utf-8"))

    def _execute_tool(self, req_id: Any, name: str, args: dict[str, Any]) -> tuple[str, bool]:
        if name == "codex_execute":
            wait_s = _mcp_wait_seconds(args, minimum=5.0)
            handle = self.dispatcher.start_exec(
                workdir=str(args["workdir"]),
                title=str(args.get("title", "")),
                goal=str(args.get("goal", "")),
                design_intent=args.get("design_intent", ""),
                prompt=str(args.get("prompt", "")),
                context=str(args.get("context", "")),
                steps=args.get("steps"),
                target_files=args.get("target_files"),
                acceptance_criteria=args.get("acceptance_criteria"),
                constraints=args.get("constraints"),
                sandbox=str(args.get("sandbox") or "workspace-write"),
                audit_only=args.get("audit_only", False),
                isolate_worktree=bool(args.get("isolate_worktree", False)),
                add_dirs=args.get("add_dirs"),
                model=str(args.get("model", "")),
                reasoning_effort=args.get("reasoning_effort", ""),
                search=bool(args.get("search", False)),
            )
            with self._req_lock:
                self._inflight_tasks[req_id] = handle.task_id
            try:
                res = self.dispatcher.wait_for_task(handle.task_id, wait_seconds=wait_s)
            finally:
                with self._req_lock:
                    self._inflight_tasks.pop(req_id, None)
            is_err = res.get("status") == "failed"
            return format_task_report(res), is_err

        if name == "codex_resume":
            wait_s = _mcp_wait_seconds(args, minimum=5.0)
            resolved = self.dispatcher.resolve_target(str(args["target"]))
            workdir = str(args.get("workdir") or resolved.get("workdir") or "")
            if not workdir:
                raise ValueError(
                    "Could not infer 'workdir' for this thread_id; please pass 'workdir' explicitly."
                )
            sandbox = str(args.get("sandbox") or resolved.get("sandbox") or "workspace-write")
            model = str(args.get("model") or resolved.get("model") or "")
            handle = self.dispatcher.start_exec(
                workdir=workdir,
                title=str(args.get("title") or f"Resume {args['target']}"),
                prompt=str(args["instructions"]),
                sandbox=sandbox,
                model=model,
                reasoning_effort=args.get("reasoning_effort", ""),
                resume_thread_id=str(resolved["codex_thread_id"]),
                parent_task_id=resolved.get("parent_task_id"),
                create_workdir=False,
            )
            with self._req_lock:
                self._inflight_tasks[req_id] = handle.task_id
            try:
                res = self.dispatcher.wait_for_task(handle.task_id, wait_seconds=wait_s)
            finally:
                with self._req_lock:
                    self._inflight_tasks.pop(req_id, None)
            is_err = res.get("status") == "failed"
            return format_task_report(res), is_err

        if name == "codex_parallel":
            wait_s = _mcp_wait_seconds(args, minimum=10.0)
            results = self.dispatcher.run_parallel(
                workdir=str(args["workdir"]),
                tasks=list(args.get("tasks") or []),
                design_intent=args.get("design_intent", ""),
                use_worktrees=bool(args.get("use_worktrees", True)),
                max_concurrency=int(args.get("max_concurrency", 3)),
                default_sandbox=str(args.get("sandbox") or "workspace-write"),
                default_model=str(args.get("model") or ""),
                reasoning_effort=args.get("reasoning_effort", ""),
                wait_seconds=wait_s,
            )
            blocks = [
                f"# Parallel Codex Batch Summary ({len(results)} subtasks)\n"
            ]
            any_failed = False
            for idx, r in enumerate(results, 1):
                if r.get("status") == "failed":
                    any_failed = True
                blocks.append(f"---\n### Subtask {idx}/{len(results)}\n" + format_task_report(r))
            return "\n".join(blocks), any_failed

        if name == "codex_task_status":
            task_id = str(args.get("task_id") or "").strip()
            if not task_id:
                recent = self.dispatcher.list_recent_tasks(limit=15)
                if not recent:
                    return "No Codex tasks recorded yet.", False
                return (
                    "## Recent Codex Tasks\n```json\n"
                    + json.dumps(recent, ensure_ascii=False, indent=2)
                    + "\n```",
                    False,
                )

            if args.get("cancel"):
                res = self.dispatcher.cancel_task(task_id)
            else:
                wait_s = _mcp_wait_seconds(args, minimum=0.1, default=30)
                res = self.dispatcher.wait_for_task(task_id, wait_seconds=wait_s)

            if args.get("cleanup_worktree"):
                wt = res.get("worktree")
                if wt and wt.get("repo_toplevel") and wt.get("worktree_root"):
                    cleanup = remove_isolated_worktree(
                        wt["repo_toplevel"],
                        wt["worktree_root"],
                        wt.get("worktree_branch"),
                        delete_branch=bool(args.get("delete_branch", False)),
                    )
                    res["worktree_cleanup"] = cleanup
                    res_path = RUNS_DIR / task_id / "result.json"
                    if res_path.is_file():
                        res_path.write_text(
                            json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8"
                        )
            return format_task_report(res), res.get("status") == "failed"

        if name == "codex_list_models":
            return format_models_report(list_available_models()), False

        raise ValueError(f"Unknown tool: {name}")

    def _handle_tool_call_worker(self, req_id: Any, params: dict[str, Any]) -> None:
        tool_name = str(params.get("name") or "")
        tool_args = params.get("arguments") or {}
        try:
            text, is_error = self._execute_tool(req_id, tool_name, tool_args)
            self._reply(
                req_id,
                {
                    "content": [{"type": "text", "text": text}],
                    "isError": is_error,
                },
            )
        except Exception as exc:
            tb = traceback.format_exc(limit=4)
            self._reply(
                req_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": f"Tool '{tool_name}' failed: {exc}\n\n```text\n{tb}\n```",
                        }
                    ],
                    "isError": True,
                },
            )

    def serve_forever(self) -> None:
        while True:
            try:
                msg = self._read_message()
            except Exception as exc:
                sys.stderr.write(f"[codex-mcp] Failed reading message: {exc}\n")
                sys.stderr.flush()
                continue

            if msg is None:
                break

            method = msg.get("method", "")
            req_id = msg.get("id")
            params = msg.get("params") or {}

            # Notifications (no id)
            if req_id is None:
                if method == "notifications/cancelled":
                    cancelled_id = params.get("requestId")
                    with self._req_lock:
                        tid = self._inflight_tasks.get(cancelled_id)
                    if tid:
                        try:
                            self.dispatcher.cancel_task(tid)
                        except Exception:
                            pass
                continue

            if method == "initialize":
                requested = str(params.get("protocolVersion") or "")
                negotiated = (
                    requested if requested in SUPPORTED_PROTOCOLS else "2024-11-05"
                )
                self._reply(
                    req_id,
                    {
                        "protocolVersion": negotiated,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {
                            "name": "codex-executor",
                            "version": plugin_version(),
                        },
                    },
                )
            elif method == "ping":
                self._reply(req_id, {})
            elif method == "tools/list":
                self._reply(req_id, {"tools": TOOLS_SCHEMA})
            elif method == "tools/call":
                self._pool.submit(self._handle_tool_call_worker, req_id, params)
            elif method == "resources/list":
                self._reply(req_id, {"resources": []})
            elif method == "prompts/list":
                self._reply(req_id, {"prompts": []})
            else:
                self._reply_error(req_id, -32601, f"Method not found: {method}")


if __name__ == "__main__":
    CodexMCPServer().serve_forever()
