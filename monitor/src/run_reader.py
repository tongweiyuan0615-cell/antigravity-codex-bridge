"""读取派单记录，保留正在写入的日志进度。"""

import json
import math
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from heapq import nlargest
from pathlib import Path
import re
import stat


USAGE_KEYS = ("input_tokens", "cached_input_tokens", "output_tokens")
NO_QUOTA = "暂无额度记录（执行一次 Codex 后自动显示）"
LOW_QUOTA_PERCENT = 20
EFFORT_LABELS = {
    "low": "低", "medium": "中", "high": "高", "xhigh": "超高", "max": "极高", "ultra": "极限",
    "persistent": "持久",
}
COMMAND_ACTIONS = (
    (r"git\s+commit\b", "💾 保存代码提交"),
    (r"git\s+add\b", "📌 把改动列入下次提交"),
    (r"(?:pytest|unittest|(?:python[\w.]*|py)\s+(?:-\S+\s+)*-m\s+(?:unittest|pytest)|"
     r"(?:npm|pnpm|yarn)\s+(?:run\s+)?test|(?:cargo|go|make)\s+test)\b", "🧪 运行自动化测试"),
    (r"(?:apply_patch|tee|touch|mkdir|cp|mv|rm)\b|sed\s+[^;&|]*-i\b|"
     r"(?:cat|printf|echo)\s+[^;&|]*>{1,2}", "📝 编写或修改代码"),
    (r"git\s+(?:status|diff|log|show|branch)\b", "🔍 检查代码改动和提交记录"),
    (r"(?:rg|grep|find|ls|cat|head|tail|sed|less|nl|git\s+ls-files)\b", "🔍 查看项目文件"),
    (r"(?:pwd|which|where|uname|env|printenv|git\s+rev-parse)\b|"
     r"[\w.-]+\s+(?:--version|-V)\b", "⚙️ 检查运行环境"),
    (r"(?:node\s+--check|python[\w.]*\s+-m\s+(?:py_compile|compileall))\b", "🧪 检查代码语法"),
)


def summarize_command_plain_zh(command: str) -> str:
    command = re.sub(
        r"""^\s*["']?(?:[^"'\s]*/)?(?:bash|zsh|sh|fish)["']?\s+-[a-z]*c\s+["']?""",
        "", command, count=1,
    )
    for pattern, description in COMMAND_ACTIONS:
        if re.search(rf"(?:^|[;&|\n])\s*(?:\w+=\S+\s+)*(?:{pattern})", command):
            return description
    return "🛠️ 运行项目命令"


def summarize_prompt(prompt, fallback):
    sections = re.split(r"(?m)^## +(.+)$", prompt)
    brief = dict(zip(sections[1::2], sections[2::2]))
    priorities = ("Goal", "Core Design Intent", "Detailed Instructions", "Implementation Steps")
    preferred = [brief[name] for name in priorities if name in brief]
    if not preferred:
        if not sections[0].startswith(("# Execution Spec:", "# Design & Risk Audit Spec:")):
            preferred.append(sections[0])
        preferred.extend(body for name, body in brief.items()
                         if name not in ("Required Final Summary", "Audit Verdict"))
    summary = " ".join(" ".join(preferred).split()) or fallback
    return summary[:360] + ("…" if len(summary) > 360 else "")


def token_count(usage, key):
    count = usage.get(key)
    return count if type(count) is int and count >= 0 else 0


def get_today_usage_summary(tasks, today=None):
    today = datetime.now().astimezone().date() if today is None else today
    totals = dict.fromkeys(USAGE_KEYS, 0)
    for task in tasks:
        timestamp = task.completed_at or task.started_at or task.created_at
        if timestamp and timestamp.date() == today:
            for key in totals:
                totals[key] += getattr(task, key)
    totals["cache_hit_rate"] = (
        totals["cached_input_tokens"] / totals["input_tokens"] if totals["input_tokens"] else 0
    )
    return totals


def task_configuration(task):
    effort = EFFORT_LABELS.get(task.reasoning_effort, task.reasoning_effort or "默认档")
    return f"{task.model or '默认模型'} · {effort}"


def task_token_text(task):
    return (f"输入 {task.input_tokens:,} · 缓存 {task.cached_input_tokens:,}"
            f" · 输出 {task.output_tokens:,} Token")


@dataclass(frozen=True)
class TaskSummary:
    task_id: str
    title: str
    mode: str
    workdir: str
    status: str
    created_at: datetime | None
    started_at: datetime | None
    completed_at: datetime | None
    duration_seconds: float
    parent_task_id: str | None = None
    stale: bool = False
    model: str | None = None
    reasoning_effort: str | None = None
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    prompt_summary: str = ""


@dataclass(frozen=True)
class TimelineEntry:
    kind: str
    title: str
    detail: str = ""
    item_id: str | None = None


@dataclass
class EventLog:
    signature: tuple = ()
    offset: int = 0
    entries: list[TimelineEntry] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=lambda: dict.fromkeys(USAGE_KEYS, 0))
    items: dict[str, tuple[int, dict]] = field(default_factory=dict)


def parse_time(value):
    try:
        return datetime.fromisoformat(value).astimezone()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


@dataclass(frozen=True)
class QuotaWindow:
    name: str
    remaining_percent: float
    window_minutes: int
    resets_at: datetime | None

    @property
    def reset_text(self):
        if self.resets_at is None:
            return "重置时间未知"
        if datetime.now().astimezone() >= self.resets_at:
            return "已到重置时间，下次调用后刷新"
        return f"{self.resets_at:%m月%d日 %H:%M} 重置"


@dataclass(frozen=True)
class CodexQuota:
    plan_type: str | None
    primary: QuotaWindow | None
    secondary: QuotaWindow | None
    credits: dict | None
    updated_at: datetime

    @property
    def update_text(self):
        plan = f"{self.plan_type} 套餐" if self.plan_type else "套餐未知"
        return f"{plan} · 更新于 {self.updated_at:%m月%d日 %H:%M:%S}"


def _quota_window(data, default_minutes):
    if not isinstance(data, dict):
        return None
    used = data.get("used_percent")
    if type(used) not in (int, float) or not -math.inf < used < math.inf:
        return None
    minutes = data.get("window_minutes")
    if type(minutes) is not int or minutes <= 0:
        minutes = default_minutes
    names = {300: "5小时额度", 10080: "7天周额度"}
    try:
        resets_at = datetime.fromtimestamp(data.get("resets_at"), timezone.utc).astimezone()
    except (TypeError, ValueError, OverflowError, OSError):
        resets_at = None
    return QuotaWindow(names.get(minutes, f"{minutes}分钟额度"),
                       max(0.0, min(100.0, 100.0 - used)), minutes, resets_at)


def _reverse_lines(stream):
    position = stream.seek(0, os.SEEK_END)
    fragments = []
    while position:
        size = min(position, 65536)
        position -= size
        stream.seek(position)
        first, *lines = stream.read(size).split(b"\n")
        if lines:
            yield b"".join([lines.pop(), *reversed(fragments)])
            yield from reversed(lines)
            fragments.clear()
        fragments.append(first)
    if fragments:
        yield b"".join(reversed(fragments))


@lru_cache(maxsize=32)
def _read_quota_file(path, mtime_ns, size, ctime_ns, inode):
    with path.open("rb") as stream:
        for line in _reverse_lines(stream):
            if b"rate_limits" not in line:
                continue
            record = decode_record(line)
            payload = record.get("payload")
            for container in (payload, record):
                limits = container.get("rate_limits") if isinstance(container, dict) else None
                if not isinstance(limits, dict) or limits.get("limit_id") not in (None, "codex"):
                    continue
                primary = _quota_window(limits.get("primary"), 300)
                secondary = _quota_window(limits.get("secondary"), 10080)
                if primary is None and secondary is None:
                    continue
                plan = limits.get("plan_type")
                plan = plan if isinstance(plan, str) else None
                credits = limits.get("credits")
                if isinstance(credits, dict):
                    credits = {key: credits[key] for key, kind in (
                        ("has_credits", bool), ("balance", str), ("unlimited", bool),
                    ) if type(credits.get(key)) is kind}
                else:
                    credits = None
                updated_at = parse_time(record.get("timestamp")) or (
                    datetime.fromtimestamp(mtime_ns / 1e9, timezone.utc).astimezone()
                )
                return CodexQuota(plan, primary, secondary, credits, updated_at)
    return None


def _quota_files(sessions):
    if sessions.is_symlink():
        return
    for folder, _, names in os.walk(sessions):
        for name in names:
            if not name.endswith(".jsonl"):
                continue
            path = Path(folder) / name
            try:
                info = path.lstat()
                if stat.S_ISREG(info.st_mode):
                    yield info.st_mtime_ns, path, info.st_size, info.st_ctime_ns, info.st_ino
            except OSError:
                continue


def read_codex_quota(codex_home: Path | None = None) -> CodexQuota | None:
    """Return the newest usable quota record from up to ten session logs."""
    home = codex_home
    if home is None:
        home = os.environ.get("CODEX_HOME") or Path.home() / ".codex"
    files = nlargest(10, _quota_files(Path(home).expanduser() / "sessions"), key=lambda item: item[0])
    for mtime_ns, path, size, ctime_ns, inode in files:
        try:
            quota = _read_quota_file(path, mtime_ns, size, ctime_ns, inode)
        except OSError:
            continue
        if quota is not None:
            return quota
    return None


def stale_pid(pid):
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
            return ctypes.get_last_error() == 87  # ERROR_INVALID_PARAMETER
        try:
            return kernel.WaitForSingleObject(handle, 0) == 0  # WAIT_OBJECT_0
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return True
    except OSError:
        pass
    return False


def decode_record(raw):
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError):
        return {}
    return value if isinstance(value, dict) else {}


def item_entry(item, pending):
    kind = item.get("type")
    if not isinstance(kind, str):
        kind = "item"
    detail = item.get("text") or item.get("message") or ""
    if kind == "command_execution":
        code = item.get("exit_code")
        detail = str(item.get("command") or "")
        action = summarize_command_plain_zh(detail)
        outcome = "已结束"
        if pending:
            outcome = "进行中"
        elif code is not None:
            outcome = "已完成" if code == 0 else "失败"
        title = f"{action} · {outcome}"
        if pending:
            detail += "\n⏳ 正在执行…"
        else:
            output = str(item.get("aggregated_output") or "").strip()
            if code is not None:
                detail += f"\n退出码 {code}"
            if output:
                detail += "\n" + output[:700] + ("…" if len(output) > 700 else "")
    elif kind == "file_change":
        title = "📝 正在修改文件" if pending else (
            "❌ 文件修改失败" if item.get("status") == "failed" else "📝 修改了文件"
        )
        names = {"add": "新增", "update": "修改", "delete": "删除"}
        changes = item.get("changes")
        if not isinstance(changes, list):
            changes = []
        detail = "\n".join(
            f"{names.get(str(change.get('kind')), '改动')}  {change.get('path', '')}"
            for change in changes if isinstance(change, dict)
        )
    elif kind == "web_search":
        title = "🔍 联网查资料"
        action = item.get("action")
        detail = item.get("query") or (
            action.get("query") or action.get("url") if isinstance(action, dict) else ""
        )
    elif kind == "mcp_tool_call":
        title = "🧰 正在调用工具" if pending else (
            "❌ 工具调用失败" if item.get("error") else "🧰 工具调用结束"
        )
        detail = f"{item.get('server', '')} / {item.get('tool', '')}"
    else:
        title = {
            "agent_message": "💬 Codex 汇报",
            "reasoning": "💭 Codex 正在梳理思路",
            "error": "❌ 遇到问题",
        }.get(kind, "🔧 处理任务步骤")
    return TimelineEntry(kind or "item", title, str(detail or ""), item.get("id"))


class RunsRepository:
    def __init__(self, runs_dir: Path | None = None):
        self.runs_dir = Path(runs_dir) if runs_dir is not None else (
            Path.home() / ".gemini/antigravity/plugin_data/codex-executor/runs"
        )
        self._files = {}
        self._logs = {}

    def _path(self, task_id, name):
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", task_id):
            raise ValueError("任务编号无效")
        return self.runs_dir / task_id / name

    def _read(self, path, record=False):
        try:
            if path.is_symlink() or path.parent.is_symlink():
                raise FileNotFoundError(path)
            stat = path.stat()
            signature = (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)
            previous = self._files.get(path)
            if previous and previous[0] == signature:
                return previous[1]
            raw = path.read_bytes()
        except OSError:
            return {} if record else ""
        value = decode_record(raw) if record else raw.decode("utf-8", errors="replace")
        if record and not value and previous:
            return previous[1]
        self._files[path] = (signature, value)
        return value

    def list_tasks(self, only_running=False, limit=60) -> list[TaskSummary]:
        now = datetime.now().astimezone()
        tasks = []
        try:
            folders = list(self.runs_dir.iterdir())
        except OSError:
            return tasks
        for folder in folders:
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", folder.name):
                continue
            spec = self._read(folder / "spec.json", record=True)
            if not spec:
                continue
            result = self._read(folder / "result.json", record=True)
            status = result.get("status") or "pending"
            stale = status == "running" and stale_pid(result.get("pid"))
            if stale:
                status = "failed"
            if only_running and status != "running":
                continue
            created = parse_time(spec.get("created_at"))
            started = parse_time(result.get("started_at")) or created
            completed = parse_time(result.get("completed_at"))
            duration = result.get("duration_seconds")
            if status == "running" and started:
                duration = (now - started).total_seconds()
            usage = self._task_usage(folder.name, result)
            title = spec.get("title") or folder.name
            tasks.append(TaskSummary(
                folder.name, title,
                spec.get("mode") or "exec", spec.get("workdir") or "",
                status, created, started, completed,
                max(0, duration) if isinstance(duration, (int, float)) and math.isfinite(duration) else 0,
                spec.get("parent_task_id"), stale,
                model=result.get("model") or spec.get("model"),
                reasoning_effort=result.get("reasoning_effort") or spec.get("reasoning_effort"),
                prompt_summary=summarize_prompt(self.load_prompt(folder.name), title),
                **usage,
            ))
        tasks.sort(key=lambda task: (
            task.created_at.timestamp() if task.created_at else float("-inf"), task.task_id
        ), reverse=True)
        return tasks if limit is None else tasks[:max(0, limit)]

    def load_prompt(self, task_id) -> str:
        return self._read(self._path(task_id, "prompt.md"))

    def load_report(self, task_id) -> dict:
        report = dict(self._read(self._path(task_id, "result.json"), record=True))
        if not report.get("final_message"):
            report["final_message"] = self._read(self._path(task_id, "last_message.md"))
        return report

    def _task_usage(self, task_id, result):
        usage = result.get("usage")
        # The previous dispatcher stored only the last turn in its result snapshots.
        legacy = "commands_run" in result and "reasoning_effort" not in result
        if not isinstance(usage, dict) or not usage or legacy:
            log = self._load_event_log(task_id)
            if not isinstance(usage, dict) or not usage or any(log.usage.values()):
                usage = log.usage
        return {key: token_count(usage, key) for key in USAGE_KEYS}

    def load_timeline(self, task_id, task=None) -> list[TimelineEntry]:
        spec = self._read(self._path(task_id, "spec.json"), record=True)
        heading = "🔁 规划师打回意见" if spec.get("mode") == "resume" else "🧭 规划师交代的任务"
        summary = (task.prompt_summary if task else
                   summarize_prompt(self.load_prompt(task_id), spec.get("title") or task_id))
        entries = list(self._load_event_log(task_id).entries)
        report = self.load_report(task_id)
        if report.get("status") in {"completed", "failed", "cancelled"} or (task and task.stale):
            final = str(report.get("final_message") or "").strip()
            for index in range(len(entries) - 1, -1, -1):
                entry = entries[index]
                if entry.kind == "agent_message":
                    if final and entry.detail.strip() == final:
                        del entries[index]
                    break
            usage = self._task_usage(task_id, report) if task is None else {
                key: getattr(task, key) for key in USAGE_KEYS
            }
            tokens = " · ".join(f"{label} {usage[key]:,}" for key, label in
                                zip(USAGE_KEYS, ("输入", "缓存", "输出")))
            entries.append(TimelineEntry(
                "summary", "💬 Codex 交活总结",
                f"{final or '本次没有留下交活文字。'}\n\n本单 Token 用量 · {tokens}",
            ))
        return [TimelineEntry("planner", heading, summary), *entries]

    def _load_event_log(self, task_id) -> EventLog:
        path = self._path(task_id, "events.jsonl")
        try:
            if path.is_symlink() or path.parent.is_symlink():
                raise FileNotFoundError(path)
            stat = path.stat()
            signature = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
            log = self._logs.get(task_id)
            if log is None or (log.signature != signature and (
                log.signature[:2] != signature[:2] or stat.st_size <= log.signature[2]
            )):
                log = EventLog()
            if log.signature != signature:
                with path.open("rb") as stream:
                    stream.seek(log.offset)
                    for line in stream:
                        event = decode_record(line)
                        if not line.endswith(b"\n") and not event:
                            break
                        self._record_event(log, event)
                        log.offset += len(line)
                log.signature = signature
                self._logs[task_id] = log
            return log
        except OSError:
            self._logs.pop(task_id, None)
            return EventLog()

    @staticmethod
    def _record_event(log, event):
        kind = event.get("type")
        if not isinstance(kind, str):
            return
        if kind in {"item.started", "item.updated", "item.completed"}:
            item = event.get("item")
            if not isinstance(item, dict):
                return
            item_id = item.get("id")
            pending = kind != "item.completed"
            if isinstance(item_id, str) and item_id in log.items:
                index, previous = log.items[item_id]
                item = previous | item
                log.entries[index] = item_entry(item, pending)
                log.items[item_id] = (index, item)
            else:
                if isinstance(item_id, str):
                    log.items[item_id] = (len(log.entries), item)
                log.entries.append(item_entry(item, pending))
            return
        titles = {
            "thread.started": "🔗 已接上 Codex",
            "turn.started": "▶️ 开始这一轮工作",
            "turn.completed": "🏁 这一轮工作结束",
            "turn.failed": "❌ 这一轮工作失败",
            "error": "❌ 遇到问题",
        }
        if kind in titles:
            detail = event.get("message") or ""
            if kind == "turn.failed" and isinstance(event.get("error"), dict):
                detail = event["error"].get("message") or detail
            usage = event.get("usage")
            if kind == "turn.completed" and isinstance(usage, dict):
                for key in USAGE_KEYS:
                    log.usage[key] += token_count(usage, key)
                detail = " · ".join(
                    f"{label} {usage[key]} 个词元"
                    for key, label in (
                        ("input_tokens", "读入"), ("cached_input_tokens", "其中缓存"),
                        ("output_tokens", "生成"),
                    ) if key in usage
                )
            log.entries.append(TimelineEntry(kind, titles[kind], str(detail)))
