"""启动实时监工看板。"""

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gio, GLib, Gtk

from .run_reader import RunsRepository
from .ui.monitor_window import MonitorWindow, TABS


class MonitorApplication(Gtk.Application):
    def __init__(self, repository=None, self_check=False):
        super().__init__(
            application_id="local.antigravity.codexmonitor",
            flags=Gio.ApplicationFlags.NON_UNIQUE if self_check else Gio.ApplicationFlags.DEFAULT_FLAGS,
        )
        self.repository = repository
        self.self_check = self_check
        self.check_passed = False

    def do_activate(self):
        window = self.get_active_window()
        if window is None:
            window = MonitorWindow(self, self.repository)
        window.present()
        if self.self_check:
            GLib.timeout_add(20, self._check, window, 0)
            self.deadline = GLib.timeout_add_seconds(10, self._timeout, window)

    def _timeout(self, window):
        print("自检超时", file=sys.stderr)
        window.close()
        return GLib.SOURCE_REMOVE

    def _check(self, window, page):
        if window.future is not None:
            return GLib.SOURCE_CONTINUE
        if window.error is not None:
            print(f"自检刷新失败：{window.error}", file=sys.stderr)
            self._finish_check(window)
        elif page < len(TABS):
            window.notebook.set_current_page(page)
            GLib.timeout_add(20, self._check, window, page + 1)
        elif page == len(TABS):
            window.tick()
            GLib.timeout_add(20, self._check, window, page + 1)
        else:
            try:
                for index, title in enumerate(TABS):
                    label = window.notebook.get_tab_label(window.notebook.get_nth_page(index))
                    assert label.get_label() == title and not label.get_wrap() and not label.get_selectable()
                for (view, _), expected in zip(window.views, ("检查运行环境 · 已完成", "自检任务单", "自检已交活")):
                    buffer = view.get_buffer()
                    assert expected in buffer.get_text(*buffer.get_bounds(), False)
                assert "缓存命中率 25.0%" in window.today_usage.get_label()
                assert "自检模型 · 中" in window.banner.get_label()
                assert "输入 20 · 缓存 5 · 输出 4 Token" in window.banner.get_label()
                assert window.selected == "sample"
                self.check_passed = True
            except AssertionError:
                print("自检页面内容不符合预期", file=sys.stderr)
            self._finish_check(window)
        return GLib.SOURCE_REMOVE

    def _finish_check(self, window):
        GLib.source_remove(self.deadline)
        window.close()


def sample_repository(root):
    folder = root / "sample"
    folder.mkdir()
    now = datetime.now().astimezone().isoformat()
    spec = {"task_id": "sample", "title": "看板自检", "mode": "exec",
            "workdir": str(root), "created_at": now,
            "model": "自检模型", "reasoning_effort": "medium"}
    result = {"status": "running", "pid": os.getpid(), "started_at": now}
    (folder / "spec.json").write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    (folder / "result.json").write_text(json.dumps(result), encoding="utf-8")
    (folder / "prompt.md").write_text("自检任务单", encoding="utf-8")
    (folder / "last_message.md").write_text("自检已交活", encoding="utf-8")
    events = [
        {"type": kind, "item": {
            "type": "command_execution", "id": "item_0", "command": "pwd", "exit_code": code
        }}
        for kind, code in (("item.started", None), ("item.completed", 0))
    ]
    events.append({
        "type": "turn.completed",
        "usage": {"input_tokens": 20, "cached_input_tokens": 5, "output_tokens": 4},
    })
    (folder / "events.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
    )
    return RunsRepository(root)


def main():
    parser = argparse.ArgumentParser(description="Codex 实时监工")
    parser.add_argument("--self-check", action="store_true", help="用临时样例检查看板")
    args = parser.parse_args()
    if not args.self_check:
        return MonitorApplication().run([sys.argv[0]])
    with TemporaryDirectory() as folder:
        app = MonitorApplication(sample_repository(Path(folder)), self_check=True)
        status = app.run([sys.argv[0]])
        if status == 0 and app.check_passed:
            print("SELF_CHECK_OK")
            return 0
        return status or 1


if __name__ == "__main__":
    raise SystemExit(main())
