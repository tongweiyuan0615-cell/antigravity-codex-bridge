import json
import os
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from monitor.src.run_reader import (
    RunsRepository, get_today_usage_summary, read_codex_quota, stale_pid, summarize_command_plain_zh,
    summarize_prompt, task_configuration,
)

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    from gi.repository import Gtk
except (ImportError, ValueError):
    Gtk = None
else:
    from monitor.src.ui.monitor_window import report_text, task_counts, update_buffer


class QuotaTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.sessions = self.home / "sessions" / "nested"
        self.now = datetime.now().astimezone()

    def test_missing_sessions_and_records(self):
        self.assertIsNone(read_codex_quota(self.home))
        self.sessions.mkdir(parents=True)
        (self.sessions / "rollout-empty.jsonl").write_text("{}\n", encoding="utf-8")
        self.assertIsNone(read_codex_quota(self.home))

    def test_latest_event_windows_and_reset_times(self):
        self.sessions.mkdir(parents=True)
        future = self.now + timedelta(hours=3)
        past = self.now - timedelta(days=1)
        limits = {
            "limit_id": "codex", "plan_type": "plus",
            "primary": {"used_percent": 4.25, "window_minutes": 300, "resets_at": future.timestamp()},
            "secondary": {"used_percent": 104, "window_minutes": 10080, "resets_at": past.timestamp()},
            "credits": {"has_credits": False, "balance": "0", "unlimited": False},
        }
        rollout = self.sessions / "rollout-example.jsonl"
        record = {"timestamp": self.now.isoformat(), "payload": {"rate_limits": limits}}
        rollout.write_text(
            json.dumps({"rate_limits": {"primary": {"used_percent": 1}}}) + "\n"
            + json.dumps(record) + "\n"
            + json.dumps({"rate_limits": dict(limits, limit_id="other")}) + "\n"
            + json.dumps({"message": "字" * 66000}, ensure_ascii=False) + '\n{"payload":',
            encoding="utf-8",
        )
        with patch.dict(os.environ, {"CODEX_HOME": str(self.home)}):
            quota = read_codex_quota()
        self.assertEqual(quota.plan_type, "plus")
        self.assertEqual(quota.updated_at, self.now)
        self.assertEqual(quota.credits, limits["credits"])
        self.assertEqual((quota.primary.name, quota.primary.window_minutes), ("5小时额度", 300))
        self.assertEqual(quota.primary.remaining_percent, 95.75)
        self.assertEqual(quota.primary.resets_at, future)
        self.assertEqual(quota.primary.reset_text, f"{future:%m月%d日 %H:%M} 重置")
        self.assertEqual((quota.secondary.name, quota.secondary.window_minutes), ("7天周额度", 10080))
        self.assertEqual(quota.secondary.remaining_percent, 0)
        self.assertEqual(quota.secondary.reset_text, "已到重置时间，下次调用后刷新")

    def test_mtime_order_and_ten_file_limit(self):
        self.sessions.mkdir(parents=True)
        record = '{"rate_limits":{"primary":{"used_percent":-10}}}'
        for index in range(11):
            path = self.sessions / f"rollout-{index:02}.jsonl"
            path.write_text(record if index == 0 else "{}", encoding="utf-8")
            os.utime(path, (100 + index, 100 + index))
        self.assertIsNone(read_codex_quota(self.home))
        latest = self.sessions / "rollout-00.jsonl"
        os.utime(latest, (111, 111))
        quota = read_codex_quota(self.home)
        self.assertEqual(quota.primary.remaining_percent, 100)
        self.assertEqual(quota.primary.reset_text, "重置时间未知")
        self.assertIsNone(quota.secondary)


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.folder = self.root / "sample"
        self.folder.mkdir()
        self.repository = RunsRepository(self.root)
        self.now = datetime.now().astimezone()
        self.write("spec.json", {
            "task_id": "sample", "title": "修改项目", "mode": "resume",
            "workdir": "/tmp/project", "parent_task_id": "previous",
            "created_at": (self.now - timedelta(seconds=40)).isoformat(),
        })

    def write(self, name, data):
        (self.folder / name).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def event(self, kind, **fields):
        self.append(json.dumps({"type": kind, **fields}, ensure_ascii=False) + "\n")

    def append(self, text):
        with (self.folder / "events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(text)

    def test_command_pairing_updates_original_position(self):
        command = {"id": "item_0", "type": "command_execution", "command": "pwd"}
        self.event("item.started", item=command | {"status": "in_progress", "exit_code": None})
        self.event("item.completed", item={"id": "item_1", "type": "agent_message", "text": "查目录"})
        entries = self.repository.load_timeline("sample")
        self.assertIn("⏳ 正在执行…", entries[1].detail)
        self.event("item.completed", item=command | {
            "exit_code": 0, "aggregated_output": "/tmp/project\n" + "a" * 1000,
        })
        self.event("item.completed", item=command | {"id": "item_2", "exit_code": 2})
        entries = self.repository.load_timeline("sample")
        self.assertEqual([entry.title for entry in entries],
                         ["🔁 规划师打回意见", "⚙️ 检查运行环境 · 已完成",
                          "💬 Codex 汇报", "⚙️ 检查运行环境 · 失败"])
        self.assertIn("/tmp/project", entries[1].detail)
        self.assertTrue(entries[1].detail.endswith("…"))
        self.assertIn("退出码 2", entries[3].detail)

    def test_real_event_shapes(self):
        self.event("thread.started", thread_id="sample-thread")
        self.event("turn.started")
        self.event("item.started", item={"id": "file", "type": "file_change", "status": "in_progress"})
        self.event("item.completed", item={"id": "file", "type": "file_change", "status": "completed",
                                           "changes": [{"path": "src/main.py", "kind": "update"}]})
        self.event("item.completed", item={"type": "web_search", "query": "",
                                           "action": {"type": "search", "query": "GTK 4"}})
        self.event("item.completed", item={"type": "reasoning", "text": "先读日志"})
        self.event("item.completed", item={"type": "error", "message": "命令出错"})
        self.event("error", message="连接中断")
        self.event("turn.completed", usage={"input_tokens": 123, "cached_input_tokens": 10,
                                            "output_tokens": 45})
        entries = self.repository.load_timeline("sample")
        self.assertEqual([entry.detail for entry in entries], [
            "修改项目", "", "", "修改  src/main.py", "GTK 4", "先读日志", "命令出错", "连接中断",
            "读入 123 个词元 · 其中缓存 10 个词元 · 生成 45 个词元",
        ])

    def test_partial_corrupt_and_replaced_logs(self):
        self.event("turn.started")
        self.append('broken\n[]\n{"type":"error","message":"尚未')
        self.assertEqual(len(self.repository.load_timeline("sample")), 2)
        self.append('写完"}\n')
        entries = self.repository.load_timeline("sample")
        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[-1].detail, "尚未写完")
        replacement = self.folder / "replacement"
        replacement.write_text('{"type":"thread.started"}', encoding="utf-8")
        replacement.replace(self.folder / "events.jsonl")
        self.assertEqual([entry.kind for entry in self.repository.load_timeline("sample")],
                         ["planner", "thread.started"])

    def test_plain_command_descriptions(self):
        for command, expected in (
            ("/bin/bash -lc 'rg --files'", "🔍 查看项目文件"),
            ("apply_patch <<'PATCH'", "📝 编写或修改代码"),
            ("PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover", "🧪 运行自动化测试"),
            ("git add file && git commit -m '更新'", "💾 保存代码提交"),
            ("python3 --version", "⚙️ 检查运行环境"),
            ("node --check dashboard.js", "🧪 检查代码语法"),
            ("unknown-operation", "🛠️ 运行项目命令"),
        ):
            with self.subTest(command=command):
                self.assertEqual(summarize_command_plain_zh(command), expected)

    def test_persistent_task_configuration(self):
        self.write("result.json", {"model": "example-model", "reasoning_effort": "persistent"})
        task, = self.repository.list_tasks()
        self.assertEqual(task_configuration(task), "example-model · 持久")

    def test_prompt_summary_prioritizes_design_intent_after_goal(self):
        prompt = (
            "## Detailed Instructions\n检查重试。\n## Goal\n减少请求。\n"
            "## Implementation Steps\n运行测试。\n## Core Design Intent\n统一入口。\n"
            "## Audit Verdict\n输出结论。"
        )
        self.assertEqual(summarize_prompt(prompt, "标题"), "减少请求。 统一入口。 检查重试。 运行测试。")

    def test_prompt_summary_skips_spec_boilerplate_in_fallback(self):
        for title, closing in (
            ("Execution Spec", "Required Final Summary"), ("Design & Risk Audit Spec", "Audit Verdict"),
        ):
            with self.subTest(title=title):
                prompt = f"# {title}: 标题\n\n角色说明\n\n## Context\n检查并发预算。\n\n## {closing}\n格式要求"
                self.assertEqual(summarize_prompt(prompt, "标题"), "检查并发预算。")
        self.assertEqual(summarize_prompt("普通指令", "标题"), "普通指令")

    def test_usage_fallback_snapshot_and_summary(self):
        (self.folder / "prompt.md").write_text(
            "# Execution Spec: 修改项目\n\nYou are operating as the executor.\n\n"
            "## Goal\n更新保存提示。\n\n## Required Final Summary\n套话", encoding="utf-8",
        )
        first = {"input_tokens": 100, "cached_input_tokens": 20, "output_tokens": 10}
        last = {"input_tokens": 60, "cached_input_tokens": 30, "output_tokens": 5}
        self.event("turn.completed", usage=first)
        self.event("error", usage=first)
        self.event("turn.completed", usage=last)
        self.event("item.completed", item={"type": "agent_message", "text": "已改好。"})
        self.write("result.json", {
            "status": "completed", "model": "example-model", "commands_run": [],
            "completed_at": self.now.isoformat(), "final_message": "已改好。", "usage": last,
        })
        task, = self.repository.list_tasks()
        self.assertEqual(task.model, "example-model")
        self.assertEqual(task.prompt_summary, "更新保存提示。")
        self.assertEqual((task.input_tokens, task.cached_input_tokens, task.output_tokens), (160, 50, 15))
        self.assertEqual(get_today_usage_summary([task], self.now.date())["cache_hit_rate"], 50 / 160)
        self.assertEqual(get_today_usage_summary([task], self.now.date() - timedelta(days=1))["input_tokens"], 0)
        entries = self.repository.load_timeline("sample", task)
        self.assertEqual(entries[0].detail, "更新保存提示。")
        self.assertFalse(any(entry.kind == "agent_message" for entry in entries))
        self.assertEqual(entries[-1].title, "💬 Codex 交活总结")
        self.assertIn("输入 160 · 缓存 50 · 输出 15", entries[-1].detail)

        self.write("result.json", {"reasoning_effort": "xhigh", "usage": first})
        task, = self.repository.list_tasks()
        self.assertEqual((task.reasoning_effort, task.input_tokens), ("xhigh", 100))

        self.write("result.json", {"status": "pending"})
        task, = self.repository.list_tasks()
        self.assertEqual(task.input_tokens, 160)

    def test_running_elapsed_uses_started_at(self):
        self.write("result.json", {
            "status": "running", "pid": os.getpid(), "duration_seconds": 0,
            "started_at": (self.now - timedelta(seconds=20)).isoformat(),
        })
        task, = self.repository.list_tasks(only_running=True)
        self.assertGreaterEqual(task.duration_seconds, 20)
        self.assertLess(task.duration_seconds, 40)
        self.assertEqual(task.parent_task_id, "previous")
        self.assertEqual(task.mode, "resume")
        self.assertEqual(self.repository.list_tasks(limit=0), [])

    @unittest.skipIf(os.name == "nt", "POSIX signal-zero behavior")
    def test_stale_pid_and_permission_handling(self):
        self.write("result.json", {"status": "running", "pid": 4242})
        with patch("monitor.src.run_reader.os.kill", side_effect=ProcessLookupError) as kill:
            task, = self.repository.list_tasks()
            self.assertEqual((task.status, task.stale), ("failed", True))
            kill.assert_called_once_with(4242, 0)
            self.assertEqual(self.repository.list_tasks(only_running=True), [])
        with patch("monitor.src.run_reader.os.kill", side_effect=PermissionError) as kill:
            self.assertFalse(stale_pid(4242))
            self.assertFalse(stale_pid(0))
            self.assertFalse(stale_pid(-1))
            kill.assert_called_once_with(4242, 0)

    def test_report_prompt_and_partial_snapshot(self):
        prompt = "## 任务单\n保留原样。\n"
        (self.folder / "prompt.md").write_text(prompt, encoding="utf-8")
        (self.folder / "last_message.md").write_text("已交活", encoding="utf-8")
        self.write("result.json", {
            "status": "completed", "completed_at": self.now.isoformat(),
            "duration_seconds": 12, "exit_code": 0, "errors": ["重试过一次"],
            "git": {"is_git_repo": True, "branch": "main", "diff_stat": "1 file changed"},
        })
        task, = self.repository.list_tasks()
        self.assertEqual(self.repository.load_prompt("sample"), prompt)
        report = self.repository.load_report("sample")
        (self.folder / "result.json").write_text('{"status":', encoding="utf-8")
        self.assertEqual(self.repository.load_report("sample"), report)
        self.assertEqual(report["final_message"], "已交活")
        if Gtk is not None:
            self.assertEqual(task_counts([task], date.today()), (0, 1, 0))
            rendered = report_text(task, report)
            for expected in ("已交活", "1 file changed", "用时 12 秒", "退出码 0", "重试过一次"):
                self.assertIn(expected, rendered)

    @unittest.skipIf(Gtk is None, "GTK 4 is optional")
    def test_buffer_preserves_untouched_selection(self):
        buffer = Gtk.TextBuffer()
        old = "命令正在执行\n后面的汇报"
        new = "命令通过\n后面的汇报"
        buffer.set_text(old)
        buffer.select_range(buffer.get_iter_at_offset(old.index("汇")), buffer.get_end_iter())
        update_buffer(buffer, old, new)
        self.assertEqual(buffer.get_text(*buffer.get_bounds(), False), new)
        self.assertEqual(buffer.get_text(*buffer.get_selection_bounds(), False), "汇报")
        with patch.object(buffer, "delete") as delete:
            update_buffer(buffer, new, new)
            delete.assert_not_called()


if __name__ == "__main__":
    unittest.main()
