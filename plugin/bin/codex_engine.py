#!/usr/bin/env python3
"""Core dispatch engine for Antigravity (Planner) -> Codex CLI (Executor)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import uuid


PLUGIN_DATA_DIR = Path(os.environ.get("ANTIGRAVITY_CODEX_DATA_DIR") or (
    Path.home() / ".gemini" / "antigravity" / "plugin_data" / "codex-executor"
))
RUNS_DIR = PLUGIN_DATA_DIR / "runs"
WORKTREES_DIR = PLUGIN_DATA_DIR / "worktrees"
REASONING_EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
USAGE_KEYS = ("input_tokens", "cached_input_tokens", "output_tokens")


def list_available_models(codex_home: Path | None = None) -> list[dict]:
    """Return the selectable models from the local Codex cache."""
    if codex_home is None:
        configured_home = os.environ.get("CODEX_HOME")
        codex_home = Path(configured_home) if configured_home else Path.home() / ".codex"
    cache_path = codex_home.expanduser() / "models_cache.json"
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []

    entries = cache.get("models") if isinstance(cache, dict) else None
    if not isinstance(entries, list):
        return []

    models = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("visibility") not in (None, "list", "public", "default"):
            continue
        slug = entry.get("slug")
        if not isinstance(slug, str) or not slug.strip():
            continue
        levels = entry.get("supported_reasoning_levels")
        efforts = []
        if isinstance(levels, list):
            for level in levels:
                effort = level.get("effort") if isinstance(level, dict) else None
                if isinstance(effort, str) and effort and effort not in efforts:
                    efforts.append(effort)
        models.append({
            "slug": slug,
            "display_name": entry.get("display_name") or slug,
            "description": entry.get("description") or "",
            "efforts": efforts,
        })
    return models


def format_models_report(models: list[dict]) -> str:
    if not models:
        return "No visible models found in the local Codex cache (models_cache.json)."

    lines = ["Available models from the local Codex cache:"]
    for model in models:
        efforts = ", ".join(model["efforts"]) or "not listed"
        lines.append(f"- {model['slug']} ({model['display_name']}) — reasoning efforts: {efforts}")
        if model["description"]:
            lines.append(f"  {model['description']}")
    return "\n".join(lines)


def validate_reasoning_effort(value: str) -> None:
    if value != "" and value not in REASONING_EFFORTS:
        raise ValueError(f"reasoning_effort must be one of {', '.join(REASONING_EFFORTS)}.")


def codex_bin_dirs() -> list[str]:
    home = Path.home()
    if os.name == "nt":
        dirs = [home / ".local/bin", home / "scoop/shims"]
        if appdata := os.environ.get("APPDATA"):
            dirs.append(Path(appdata) / "npm")
        if local := os.environ.get("LOCALAPPDATA"):
            dirs.append(Path(local) / "Microsoft/WinGet/Links")
        if programs := os.environ.get("ProgramFiles"):
            dirs.append(Path(programs) / "nodejs")
        return [str(path) for path in dirs]

    dirs = [str(home / ".local/bin"), str(home / ".npm-global/bin")]
    if sys.platform == "darwin":
        dirs.extend([
            "/opt/homebrew/bin",
            "/Applications/ChatGPT.app/Contents/Resources",
            str(home / "Applications/ChatGPT.app/Contents/Resources"),
        ])
    elif sys.platform.startswith("linux"):
        dirs.extend(["/usr/lib/chatgpt/resources", "/usr/lib/chatgpt/resources/cua_node/bin"])
    return dirs + ["/usr/local/bin", "/usr/bin", "/bin"]


VALID_SANDBOXES = {"read-only", "workspace-write", "danger-full-access"}


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def _slugify(text: str, max_len: int = 28) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", text.strip().lower()).strip("-")
    return (cleaned[:max_len].rstrip("-")) or "task"


def _new_task_id(title: str = "") -> str:
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    short = uuid.uuid4().hex[:6]
    slug = _slugify(title, 20) if title else "exec"
    return f"{stamp}-{slug}-{short}"


def build_child_env() -> dict[str, str]:
    """Ensure ~/.local/bin and standard tool directories are on PATH for Codex."""
    env = os.environ.copy()
    current = env.get("PATH", "").split(os.pathsep)
    paths = dict.fromkeys(path for path in current + codex_bin_dirs() if path)
    env["PATH"] = os.pathsep.join(paths)
    return env


def resolve_codex_bin() -> str:
    """Locate the codex CLI executable across env, PATH, and standard install paths."""
    override = os.environ.get("CODEX_BIN", "").strip()
    if override:
        path = Path(override).expanduser().absolute()
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)

    names = ("codex.exe", "codex.cmd") if os.name == "nt" else ("codex",)
    search_path = build_child_env()["PATH"]
    for name in names:
        for directory in search_path.split(os.pathsep):
            candidate = Path(directory) / name
            if candidate.is_absolute() and candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)

    raise FileNotFoundError(
        "Codex CLI executable not found. Set CODEX_BIN or install codex on PATH."
    )


def codex_command(binary: str, *args: str) -> list[str] | str:
    if os.name != "nt" or Path(binary).suffix.lower() != ".cmd":
        return [binary, *args]
    # Use a TOML literal string for this allowlisted override through the Windows shim.
    effort_overrides = {f'model_reasoning_effort="{effort}"' for effort in REASONING_EFFORTS}
    args = tuple(
        value.replace('"', "'")
        if index > 0 and args[index - 1] == "-c"
        and value in effort_overrides
        else value
        for index, value in enumerate(args)
    )
    # cmd expands % even inside quotes. Quote every argument and keep expansion disabled.
    if any(re.search(r'["%\r\n]', value) for value in (binary, *args)):
        raise ValueError("Use native codex.exe for arguments containing quotes or percent signs.")
    shell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/cmd.exe"
    command = " ".join(f'"{value}"' for value in (binary, *args))
    return f'"{shell}" /d /v:off /s /c "{command}"'


def build_execution_prompt(
    *,
    title: str = "",
    goal: str = "",
    prompt: str = "",
    context: str = "",
    steps: list[str] | None = None,
    target_files: list[str] | None = None,
    acceptance_criteria: list[str] | None = None,
    constraints: list[str] | None = None,
) -> str:
    """Compose a structured engineering brief for Codex from Planner inputs."""
    if prompt and not any([goal, context, steps, target_files, acceptance_criteria, constraints]):
        return prompt.strip()

    sections: list[str] = []
    heading = title.strip() or "Implementation Task"
    sections.append(f"# Execution Spec: {heading}")
    sections.append(
        "You are operating as the **Code Executor** paired with an **Architect/Planner**.\n"
        "Execute the specification below directly and thoroughly. Do NOT pause to ask interactive "
        "questions; resolve minor implementation details idiomatically within the stated constraints, "
        "run verification checks before finishing, and report concrete outcomes."
    )

    if goal.strip():
        sections.append(f"## Goal\n{goal.strip()}")
    if prompt.strip():
        sections.append(f"## Detailed Instructions\n{prompt.strip()}")
    if context.strip():
        sections.append(f"## Planner Context & Codebase Findings\n{context.strip()}")
    if target_files:
        items = "\n".join(f"- `{f}`" for f in target_files if str(f).strip())
        if items:
            sections.append(f"## Target Files\n{items}")
    if steps:
        items = "\n".join(
            f"{idx}. {s.strip()}" for idx, s in enumerate(steps, 1) if str(s).strip()
        )
        if items:
            sections.append(f"## Implementation Steps\n{items}")
    if constraints:
        items = "\n".join(f"- {c.strip()}" for c in constraints if str(c).strip())
        if items:
            sections.append(f"## Constraints & Guardrails\n{items}")
    if acceptance_criteria:
        items = "\n".join(f"- [ ] {a.strip()}" for a in acceptance_criteria if str(a).strip())
        if items:
            sections.append(f"## Acceptance Criteria & Verification\n{items}")

    sections.append(
        "## Required Final Summary\n"
        "Conclude with a concise markdown summary covering:\n"
        "1. **Changes Made**: Files created/modified and key implementation decisions.\n"
        "2. **Verification**: Exact test/build/check commands executed and their pass/fail output.\n"
        "3. **Follow-ups / Risks**: Any remaining blockers, assumptions, or edge cases."
    )
    return "\n\n".join(sections) + "\n"


def _run_git(workdir: str, args: list[str], timeout: float = 10.0) -> tuple[int, str, str]:
    try:
        res = subprocess.run(
            ["git", "-C", workdir, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=build_child_env(),
        )
        return res.returncode, res.stdout.strip(), res.stderr.strip()
    except Exception as exc:
        return 1, "", str(exc)


def collect_git_snapshot(workdir: str) -> dict[str, Any]:
    """Capture concise git status and diff stat for Planner review."""
    if not os.path.isdir(workdir):
        return {"is_git_repo": False}

    rc, inside, _ = _run_git(workdir, ["rev-parse", "--is-inside-work-tree"])
    if rc != 0 or inside != "true":
        return {"is_git_repo": False}

    _, branch, _ = _run_git(workdir, ["symbolic-ref", "--short", "HEAD"])
    if not branch:
        _, branch, _ = _run_git(workdir, ["rev-parse", "--abbrev-ref", "HEAD"])
    _, status_short, _ = _run_git(workdir, ["status", "--short"])
    rc_head, _, _ = _run_git(workdir, ["rev-parse", "--verify", "HEAD"])
    if rc_head == 0:
        _, diff_stat, _ = _run_git(workdir, ["diff", "--stat", "HEAD"])
    else:
        _, diff_stat, _ = _run_git(workdir, ["diff", "--stat"])

    return {
        "is_git_repo": True,
        "branch": branch or "(unborn)",
        "status_short": _truncate(status_short, 4000),
        "diff_stat": _truncate(diff_stat, 4000),
    }


def create_isolated_worktree(workdir: str, task_id: str) -> dict[str, str]:
    """Create a dedicated Git worktree & branch so parallel Codex workers never collide."""
    rc, toplevel, err = _run_git(workdir, ["rev-parse", "--show-toplevel"])
    if rc != 0 or not toplevel:
        raise RuntimeError(
            f"Cannot create isolated git worktree: '{workdir}' is not inside a Git repository ({err})."
        )
    rc_head, head_sha, _ = _run_git(toplevel, ["rev-parse", "--verify", "HEAD"])
    if rc_head != 0 or not head_sha:
        raise RuntimeError(
            f"Cannot create isolated git worktree: repository '{toplevel}' has no commits (HEAD) yet."
        )

    rel_subdir = os.path.relpath(os.path.realpath(workdir), os.path.realpath(toplevel))
    WORKTREES_DIR.mkdir(parents=True, exist_ok=True)
    wt_root = WORKTREES_DIR / task_id
    branch_name = f"codex/{task_id}"

    rc_wt, _, err_wt = _run_git(
        toplevel,
        ["worktree", "add", "-b", branch_name, str(wt_root), "HEAD"],
        timeout=30.0,
    )
    if rc_wt != 0:
        raise RuntimeError(f"git worktree add failed: {err_wt}")

    effective_workdir = (
        str(wt_root) if rel_subdir in (".", "") else str(wt_root / rel_subdir)
    )
    return {
        "repo_toplevel": os.path.realpath(toplevel),
        "worktree_root": str(wt_root),
        "effective_workdir": effective_workdir,
        "worktree_branch": branch_name,
        "base_commit": head_sha,
    }


def remove_isolated_worktree(
    repo_toplevel: str,
    worktree_root: str,
    worktree_branch: str | None = None,
    delete_branch: bool = False,
) -> dict[str, Any]:
    """Cleanly remove a task's temporary Git worktree."""
    rc, out, err = _run_git(
        repo_toplevel, ["worktree", "remove", "--force", worktree_root], timeout=30.0
    )
    branch_deleted = False
    if delete_branch and worktree_branch:
        rc_b, _, _ = _run_git(repo_toplevel, ["branch", "-D", worktree_branch])
        branch_deleted = rc_b == 0
    return {
        "removed": rc == 0 or not os.path.exists(worktree_root),
        "stdout": out,
        "stderr": err,
        "branch_deleted": branch_deleted,
    }


def _truncate(text: str, limit: int = 8000) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2 - 40
    return (
        f"{text[:half]}\n"
        f"... [truncated {len(text) - limit} chars] ...\n"
        f"{text[-half:]}"
    )


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(payload, ensure_ascii=False, indent=2)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
    try:
        tmp.write_text(content, encoding="utf-8")
        for attempt in range(6):
            try:
                tmp.replace(path)
                break
            except PermissionError:
                # Windows readers may briefly hold the destination open.
                if os.name != "nt" or attempt == 5:
                    raise
                time.sleep(0.025)
    finally:
        tmp.unlink(missing_ok=True)


def _pid_is_alive(pid: int | None) -> bool:
    if type(pid) is not int or not 0 < pid <= 0xFFFFFFFF:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER
        try:
            return kernel.WaitForSingleObject(handle, 0) != 0  # WAIT_OBJECT_0
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return False


class ActiveTaskHandle:
    """In-memory handle for a running Codex subprocess."""

    def __init__(self, task_id: str, run_dir: Path, proc: subprocess.Popen[str]):
        self.task_id = task_id
        self.run_dir = run_dir
        self.proc = proc
        self.done_event = threading.Event()
        self.cancelled = False


class CodexDispatcher:
    """Manages synchronous and background Codex CLI executions and persisted state."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: dict[str, ActiveTaskHandle] = {}
        RUNS_DIR.mkdir(parents=True, exist_ok=True)

    def resolve_target(self, target: str) -> dict[str, Any]:
        """Resolve either a task_id or a raw codex_thread_id to prior metadata if available."""
        target = target.strip()
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", target):
            raise ValueError("Invalid task or thread ID")
        direct_result = RUNS_DIR / target / "result.json"
        if direct_result.is_file():
            data = json.loads(direct_result.read_text(encoding="utf-8"))
            thread_id = data.get("codex_thread_id")
            if not thread_id:
                raise ValueError(
                    f"Task '{target}' does not have a recorded codex_thread_id yet "
                    f"(status={data.get('status')})."
                )
            return {
                "codex_thread_id": thread_id,
                "parent_task_id": target,
                "workdir": data.get("effective_workdir") or data.get("workdir"),
                "sandbox": data.get("sandbox"),
                "model": data.get("model"),
            }

        # Search recent runs for matching codex_thread_id
        for run_dir in sorted(RUNS_DIR.iterdir(), reverse=True)[:100]:
            res_file = run_dir / "result.json"
            if res_file.is_file():
                try:
                    data = json.loads(res_file.read_text(encoding="utf-8"))
                    if data.get("codex_thread_id") == target:
                        return {
                            "codex_thread_id": target,
                            "parent_task_id": data.get("task_id"),
                            "workdir": data.get("effective_workdir") or data.get("workdir"),
                            "sandbox": data.get("sandbox"),
                            "model": data.get("model"),
                        }
                except Exception:
                    continue

        return {
            "codex_thread_id": target,
            "parent_task_id": None,
            "workdir": None,
            "sandbox": None,
            "model": None,
        }

    def start_exec(
        self,
        *,
        workdir: str,
        title: str = "",
        goal: str = "",
        prompt: str = "",
        context: str = "",
        steps: list[str] | None = None,
        target_files: list[str] | None = None,
        acceptance_criteria: list[str] | None = None,
        constraints: list[str] | None = None,
        sandbox: str = "workspace-write",
        isolate_worktree: bool = False,
        add_dirs: list[str] | None = None,
        model: str = "",
        reasoning_effort: str = "",
        search: bool = False,
        create_workdir: bool = True,
        resume_thread_id: str = "",
        parent_task_id: str | None = None,
    ) -> ActiveTaskHandle:
        validate_reasoning_effort(reasoning_effort)
        if sandbox not in VALID_SANDBOXES:
            raise ValueError(
                f"Invalid sandbox '{sandbox}'. Must be one of {sorted(VALID_SANDBOXES)}."
            )

        abs_workdir = os.path.abspath(os.path.expanduser(workdir))
        if not os.path.isdir(abs_workdir):
            if create_workdir and not resume_thread_id:
                os.makedirs(abs_workdir, exist_ok=True)
            else:
                raise FileNotFoundError(f"Working directory does not exist: {abs_workdir}")

        codex_bin = resolve_codex_bin()
        task_id = _new_task_id(title or ("resume" if resume_thread_id else "exec"))
        run_dir = RUNS_DIR / task_id
        run_dir.mkdir(parents=True, exist_ok=True)

        worktree_meta: dict[str, str] | None = None
        effective_workdir = abs_workdir
        if isolate_worktree and not resume_thread_id:
            worktree_meta = create_isolated_worktree(abs_workdir, task_id)
            effective_workdir = worktree_meta["effective_workdir"]

        if resume_thread_id:
            rendered_prompt = prompt.strip() or goal.strip()
            if not rendered_prompt:
                raise ValueError("Follow-up instructions are required when resuming a Codex session.")
        else:
            rendered_prompt = build_execution_prompt(
                title=title,
                goal=goal,
                prompt=prompt,
                context=context,
                steps=steps,
                target_files=target_files,
                acceptance_criteria=acceptance_criteria,
                constraints=constraints,
            )

        (run_dir / "prompt.md").write_text(rendered_prompt, encoding="utf-8")
        last_msg_path = run_dir / "last_message.md"
        events_path = run_dir / "events.jsonl"
        stderr_path = run_dir / "stderr.log"

        cmd: list[str] = [
            codex_bin,
            "-a",
            "never",
            "-s",
            sandbox,
            "-C",
            effective_workdir,
        ]
        if search:
            cmd.append("--search")
        if model.strip():
            cmd.extend(["-m", model.strip()])
        if reasoning_effort:
            cmd.extend(["-c", f'model_reasoning_effort="{reasoning_effort}"'])
        for extra_dir in add_dirs or []:
            if str(extra_dir).strip():
                cmd.extend(["--add-dir", os.path.abspath(os.path.expanduser(str(extra_dir).strip()))])

        if resume_thread_id:
            cmd.extend([
                "exec",
                "resume",
                "--skip-git-repo-check",
                "--json",
                "-o",
                str(last_msg_path),
                resume_thread_id,
                "-",
            ])
        else:
            cmd.extend([
                "exec",
                "--skip-git-repo-check",
                "--json",
                "-o",
                str(last_msg_path),
                "-",
            ])

        spec_payload = {
            "task_id": task_id,
            "mode": "resume" if resume_thread_id else "exec",
            "title": title,
            "workdir": abs_workdir,
            "effective_workdir": effective_workdir,
            "sandbox": sandbox,
            "model": model.strip() or None,
            "reasoning_effort": reasoning_effort or None,
            "usage": dict.fromkeys(USAGE_KEYS, 0),
            "search": search,
            "isolate_worktree": isolate_worktree,
            "worktree": worktree_meta,
            "resume_thread_id": resume_thread_id or None,
            "parent_task_id": parent_task_id,
            "command": cmd,
            "created_at": _now_iso(),
        }
        _atomic_write_json(run_dir / "spec.json", spec_payload)

        process_group = (
            {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
            if os.name == "nt" else {"start_new_session": True}
        )
        proc = subprocess.Popen(
            codex_command(*cmd),
            cwd=effective_workdir,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=build_child_env(),
            **process_group,
        )

        assert proc.stdin is not None
        proc.stdin.write(rendered_prompt)
        proc.stdin.close()

        initial_result: dict[str, Any] = {
            "task_id": task_id,
            "mode": spec_payload["mode"],
            "title": title or None,
            "status": "running",
            "pid": proc.pid,
            "codex_thread_id": resume_thread_id or None,
            "parent_task_id": parent_task_id,
            "workdir": abs_workdir,
            "effective_workdir": effective_workdir,
            "sandbox": sandbox,
            "model": model.strip() or None,
            "reasoning_effort": reasoning_effort or None,
            "usage": dict.fromkeys(USAGE_KEYS, 0),
            "worktree": worktree_meta,
            "started_at": _now_iso(),
            "completed_at": None,
            "duration_seconds": 0.0,
            "exit_code": None,
            "commands_run": [],
            "files_changed": [],
            "errors": [],
            "final_message": "",
            "git": None,
            "run_dir": str(run_dir),
        }
        _atomic_write_json(run_dir / "result.json", initial_result)

        handle = ActiveTaskHandle(task_id=task_id, run_dir=run_dir, proc=proc)
        with self._lock:
            self._active[task_id] = handle

        monitor_thread = threading.Thread(
            target=self._monitor_process,
            args=(handle, initial_result, spec_payload, events_path, stderr_path, last_msg_path),
            daemon=True,
            name=f"codex-monitor-{task_id}",
        )
        monitor_thread.start()
        return handle

    def _monitor_process(
        self,
        handle: ActiveTaskHandle,
        state: dict[str, Any],
        spec: dict[str, Any],
        events_path: Path,
        stderr_path: Path,
        last_msg_path: Path,
    ) -> None:
        start_ts = time.monotonic()
        proc = handle.proc
        stderr_lines: list[str] = []

        def _drain_stderr() -> None:
            assert proc.stderr is not None
            with proc.stderr, stderr_path.open("w", encoding="utf-8") as ferr:
                for line in proc.stderr:
                    ferr.write(line)
                    ferr.flush()
                    if len(stderr_lines) < 200:
                        stderr_lines.append(line.rstrip("\n"))

        stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        stderr_thread.start()

        last_agent_msg = ""
        last_checkpoint = time.monotonic()

        try:
            assert proc.stdout is not None
            with proc.stdout, events_path.open("w", encoding="utf-8") as fevents:
                for raw_line in proc.stdout:
                    fevents.write(raw_line)
                    fevents.flush()
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        evt = json.loads(line)
                    except json.JSONDecodeError:
                        continue

                    if not isinstance(evt, dict):
                        continue
                    etype = evt.get("type", "")
                    if etype == "thread.started":
                        tid = evt.get("thread_id") or evt.get("session_id")
                        if tid:
                            state["codex_thread_id"] = tid
                            _atomic_write_json(handle.run_dir / "result.json", state)
                    elif etype == "item.completed":
                        item = evt.get("item") or {}
                        itype = item.get("type", "")
                        if itype == "command_execution":
                            cmd_entry = {
                                "command": _truncate(str(item.get("command", "")), 500),
                                "exit_code": item.get("exit_code"),
                            }
                            state["commands_run"].append(cmd_entry)
                        elif itype == "file_change":
                            changes = item.get("changes") or item.get("files") or []
                            if changes:
                                state["files_changed"].extend(changes)
                        elif itype == "agent_message":
                            txt = item.get("text") or item.get("content") or ""
                            if isinstance(txt, str) and txt.strip():
                                last_agent_msg = txt.strip()
                    elif etype == "turn.completed":
                        usage = evt.get("usage")
                        if isinstance(usage, dict):
                            for key in USAGE_KEYS:
                                count = usage.get(key)
                                if type(count) is int and count >= 0:
                                    state["usage"][key] += count
                            _atomic_write_json(handle.run_dir / "result.json", state)
                    elif etype in ("error", "turn.failed"):
                        err_msg = (
                            evt.get("message")
                            or (evt.get("error") or {}).get("message")
                            or json.dumps(evt, ensure_ascii=False)
                        )
                        state["errors"].append(str(err_msg))

                    if time.monotonic() - last_checkpoint >= 2.0:
                        state["duration_seconds"] = round(time.monotonic() - start_ts, 2)
                        _atomic_write_json(handle.run_dir / "result.json", state)
                        last_checkpoint = time.monotonic()

            exit_code = proc.wait()
            stderr_thread.join(timeout=3.0)
        except Exception as exc:
            exit_code = proc.poll() if proc.poll() is not None else -1
            state["errors"].append(f"Monitor error: {exc}")

        final_msg = ""
        if last_msg_path.is_file():
            try:
                final_msg = last_msg_path.read_text(encoding="utf-8").strip()
            except Exception:
                pass
        if not final_msg:
            final_msg = last_agent_msg

        if not final_msg and stderr_lines:
            final_msg = "Codex produced no final message. Stderr:\n" + "\n".join(stderr_lines[-30:])

        state["exit_code"] = exit_code
        state["duration_seconds"] = round(time.monotonic() - start_ts, 2)
        state["completed_at"] = _now_iso()
        if handle.cancelled:
            state["status"] = "cancelled"
        elif exit_code == 0:
            state["status"] = "completed"
        else:
            state["status"] = "failed"
            if stderr_lines and not state["errors"]:
                state["errors"].append("\n".join(stderr_lines[-20:]))

        state["final_message"] = _truncate(final_msg, 16000)
        state["git"] = collect_git_snapshot(state["effective_workdir"])
        _atomic_write_json(handle.run_dir / "spec.json", spec | {"usage": state["usage"]})
        _atomic_write_json(handle.run_dir / "result.json", state)

        handle.done_event.set()
        with self._lock:
            self._active.pop(handle.task_id, None)

    def wait_for_task(self, task_id: str, wait_seconds: float = 180.0) -> dict[str, Any]:
        """Wait up to wait_seconds for a task (in-memory or external PID) and return state."""
        with self._lock:
            handle = self._active.get(task_id)

        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", task_id):
            raise ValueError("Invalid task ID")
        res_file = RUNS_DIR / task_id / "result.json"
        if handle is not None:
            handle.done_event.wait(timeout=max(0.1, wait_seconds))
            return json.loads(res_file.read_text(encoding="utf-8"))

        if not res_file.is_file():
            raise FileNotFoundError(f"Unknown task_id: '{task_id}'")

        deadline = time.monotonic() + max(0.0, wait_seconds)
        while True:
            data = json.loads(res_file.read_text(encoding="utf-8"))
            if data.get("status") != "running":
                return data
            pid = data.get("pid")
            if not _pid_is_alive(pid):
                data["status"] = "failed"
                data["errors"] = list(data.get("errors") or []) + [
                    f"Codex process (PID {pid}) exited unexpectedly."
                ]
                _atomic_write_json(res_file, data)
                return data
            if time.monotonic() >= deadline:
                return data
            time.sleep(0.5)

    def cancel_task(self, task_id: str) -> dict[str, Any]:
        """Terminate a running Codex task cleanly via process group signal."""
        with self._lock:
            handle = self._active.get(task_id)

        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", task_id):
            raise ValueError("Invalid task ID")
        res_file = RUNS_DIR / task_id / "result.json"
        if not res_file.is_file():
            raise FileNotFoundError(f"Unknown task_id: '{task_id}'")

        data = json.loads(res_file.read_text(encoding="utf-8"))
        if handle is not None:
            handle.cancelled = True
            try:
                if handle.proc.poll() is None:
                    if os.name == "nt":
                        if isinstance(handle.proc.args, str):
                            # A .cmd shim has a shell child. Try signalling its group first.
                            try:
                                handle.proc.send_signal(signal.CTRL_BREAK_EVENT)
                                handle.proc.wait(timeout=1)
                            except (OSError, subprocess.TimeoutExpired):
                                handle.proc.terminate()
                        else:
                            handle.proc.terminate()
                    else:
                        os.killpg(handle.proc.pid, signal.SIGTERM)
            except OSError:
                pass
            handle.done_event.wait(timeout=5.0)
            return json.loads(res_file.read_text(encoding="utf-8"))

        pid = data.get("pid")
        if data.get("status") == "running" and _pid_is_alive(pid):
            if os.name == "nt":
                raise RuntimeError("Cancel this task from the MCP server that started it.")
            try:
                os.killpg(int(pid), signal.SIGTERM)
            except OSError:
                pass
            data["status"] = "cancelled"
            data["completed_at"] = _now_iso()
            _atomic_write_json(res_file, data)
        return data

    def list_recent_tasks(self, limit: int = 15) -> list[dict[str, Any]]:
        if not RUNS_DIR.is_dir():
            return []
        items: list[dict[str, Any]] = []
        for run_dir in sorted(RUNS_DIR.iterdir(), reverse=True):
            res_file = run_dir / "result.json"
            if not res_file.is_file():
                continue
            try:
                data = json.loads(res_file.read_text(encoding="utf-8"))
                if data.get("status") == "running" and not _pid_is_alive(data.get("pid")):
                    data["status"] = "failed"
                items.append(
                    {
                        "task_id": data.get("task_id"),
                        "title": data.get("title"),
                        "mode": data.get("mode"),
                        "status": data.get("status"),
                        "codex_thread_id": data.get("codex_thread_id"),
                        "workdir": data.get("effective_workdir") or data.get("workdir"),
                        "duration_seconds": data.get("duration_seconds"),
                        "started_at": data.get("started_at"),
                    }
                )
            except Exception:
                continue
            if len(items) >= limit:
                break
        return items

    def run_parallel(
        self,
        *,
        workdir: str,
        tasks: list[dict[str, Any]],
        use_worktrees: bool = True,
        max_concurrency: int = 3,
        default_sandbox: str = "workspace-write",
        default_model: str = "",
        reasoning_effort: str = "",
        wait_seconds: float = 240.0,
    ) -> list[dict[str, Any]]:
        """Dispatch multiple independent tasks concurrently, optionally isolated via Git worktrees."""
        if not tasks:
            raise ValueError("tasks list must not be empty.")
        validate_reasoning_effort(reasoning_effort)
        for spec in tasks:
            validate_reasoning_effort(spec.get("reasoning_effort", ""))

        abs_workdir = os.path.abspath(os.path.expanduser(workdir))
        can_worktree = False
        if use_worktrees and os.path.isdir(abs_workdir):
            rc, toplevel, _ = _run_git(abs_workdir, ["rev-parse", "--show-toplevel"])
            if rc == 0 and toplevel:
                rc_h, _, _ = _run_git(toplevel, ["rev-parse", "--verify", "HEAD"])
                can_worktree = rc_h == 0

        start_ts = time.monotonic()

        def _launch_one(spec: dict[str, Any]) -> str:
            t_workdir = spec.get("workdir") or abs_workdir
            t_isolate = spec.get("isolate_worktree")
            if t_isolate is None:
                t_isolate = can_worktree
            handle = self.start_exec(
                workdir=t_workdir,
                title=spec.get("title", ""),
                goal=spec.get("goal", ""),
                prompt=spec.get("prompt", ""),
                context=spec.get("context", ""),
                steps=spec.get("steps"),
                target_files=spec.get("target_files"),
                acceptance_criteria=spec.get("acceptance_criteria"),
                constraints=spec.get("constraints"),
                sandbox=spec.get("sandbox") or default_sandbox,
                isolate_worktree=bool(t_isolate),
                add_dirs=spec.get("add_dirs"),
                model=spec.get("model") or default_model,
                reasoning_effort=spec.get("reasoning_effort") or reasoning_effort,
                search=bool(spec.get("search", False)),
            )
            elapsed = time.monotonic() - start_ts
            remaining = max(1.0, wait_seconds - elapsed)
            self.wait_for_task(handle.task_id, wait_seconds=remaining)
            return handle.task_id

        concurrency = max(1, min(int(max_concurrency), len(tasks), 8))
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            task_ids = list(pool.map(_launch_one, tasks))

        return [self.wait_for_task(tid, wait_seconds=0.1) for tid in task_ids]


def format_task_report(result: dict[str, Any]) -> str:
    """Render a crisp Markdown execution report for the Planner agent."""
    lines: list[str] = []
    title = result.get("title") or result.get("task_id")
    status = str(result.get("status", "unknown")).upper()
    lines.append(f"## Codex Execution Report: {title}")
    lines.append(f"- **Status**: `{status}`")
    lines.append(f"- **Task ID**: `{result.get('task_id')}`")
    if result.get("codex_thread_id"):
        lines.append(f"- **Codex Thread ID** (for `codex_resume`): `{result['codex_thread_id']}`")
    lines.append(f"- **Working Directory**: `{result.get('effective_workdir') or result.get('workdir')}`")
    lines.append(
        f"- **Sandbox**: `{result.get('sandbox')}` | **Duration**: `{result.get('duration_seconds')}s`"
        + (f" | **Exit Code**: `{result.get('exit_code')}`" if result.get("exit_code") is not None else "")
    )

    wt = result.get("worktree")
    if wt:
        lines.append(
            f"- **Isolated Git Worktree**: `{wt.get('worktree_root')}` (branch `{wt.get('worktree_branch')}`)"
        )

    if result.get("status") == "running":
        lines.append(
            "\n> Task is still running in the background. Call `codex_task_status` with "
            f"`task_id=\"{result.get('task_id')}\"` and `wait_seconds=120` to wait further."
        )

    cmds = result.get("commands_run") or []
    if cmds:
        lines.append(f"\n### Commands Executed by Codex ({len(cmds)})")
        for c in cmds[-20:]:
            lines.append(f"- `[exit={c.get('exit_code')}]` `{c.get('command')}`")
        if len(cmds) > 20:
            lines.append(f"- *(+{len(cmds) - 20} earlier commands in `{result.get('run_dir')}/events.jsonl`)*")

    git_info = result.get("git") or {}
    if git_info.get("is_git_repo"):
        lines.append(f"\n### Git Workspace Snapshot (branch `{git_info.get('branch')}`)")
        if git_info.get("status_short"):
            lines.append("```text\n" + git_info["status_short"] + "\n```")
        else:
            lines.append("- Working tree clean (no uncommitted file changes).")
        if git_info.get("diff_stat"):
            lines.append("**Diff Stat (`HEAD`)**:\n```text\n" + git_info["diff_stat"] + "\n```")

    errors = result.get("errors") or []
    if errors:
        lines.append("\n### Errors / Diagnostics")
        for err in errors:
            lines.append(f"- {err}")

    final_msg = (result.get("final_message") or "").strip()
    if final_msg:
        lines.append("\n### Codex Final Summary\n" + final_msg)

    return "\n".join(lines) + "\n"
