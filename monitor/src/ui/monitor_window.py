"""派单看板和实时刷新。"""

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from gi.repository import Gdk, Gio, GLib, Gtk, Pango

from ..run_reader import (
    LOW_QUOTA_PERCENT, NO_QUOTA, RunsRepository, get_today_usage_summary, read_codex_quota,
    task_configuration, task_token_text,
)

STATUSES = {
    "running": "🟢 干活中", "completed": "✅ 已完成", "failed": "❌ 失败",
    "cancelled": "⏹️ 已取消", "pending": "⚪ 等待开工",
}
TABS = ("💬 对话与干活直播", "📋 我给它派的任务单", "📊 交活报告与改动")
EMPTY = ("还没有直播记录。", "还没有收到任务单。", "还没有交活报告。")
CSS = """
.dashboard { padding: 16px; }
.stat { padding: 9px 14px; border-radius: 10px; font-weight: bold;
        background: alpha(@theme_fg_color, 0.07); }
.stat-running { color: @accent_color; }
.stat-failed { color: @error_color; }
.quota-low { color: @error_color; }
.quota-low progress { background-color: @error_color; }
.tasks row { margin: 3px 6px; border-radius: 10px; }
.tasks row:selected { background: alpha(@accent_color, 0.17); color: @theme_fg_color;
                     box-shadow: inset 3px 0 @accent_color; }
.task-card { padding: 10px 13px; }
.task-title { font-weight: bold; }
.task-meta { opacity: 0.72; font-size: 0.9em; }
.details > header tabs tab { padding: 8px 10px; }
.details textview { font-family: monospace; }
"""


def task_counts(tasks, today):
    return (
        sum(task.status == "running" for task in tasks),
        sum(task.status == "completed" and task.completed_at is not None
            and task.completed_at.date() == today for task in tasks),
        sum(task.status == "failed" for task in tasks),
    )


def report_text(task, report):
    lines = [STATUSES.get(task.status, "⚪ 状态未知")]
    if task.stale:
        lines.append("Codex 进程已退出，日志里还没有最终结果。")
    if task.status != "running" and report.get("duration_seconds") is not None:
        lines.append(f"用时 {task.duration_seconds:g} 秒")
    if report.get("exit_code") is not None:
        lines.append(f"退出码 {report['exit_code']}")
    if report.get("final_message"):
        lines.extend(["", "💬 最终汇报", str(report["final_message"])])
    if report.get("errors"):
        errors = report["errors"]
        if isinstance(errors, list):
            errors = "\n".join(str(error) for error in errors)
        lines.extend(["", "❌ 遇到的问题", str(errors)])
    git = report.get("git")
    if isinstance(git, dict):
        lines.extend(["", "📝 Git 改动"])
        if git.get("is_git_repo") is False:
            lines.append("工作目录没有 Git 仓库。")
        else:
            for key, label in (
                ("branch", "分支"), ("status_short", "文件状态"),
                ("diff_stat", "改动统计"), ("diff", "改动详情"),
            ):
                if git.get(key):
                    lines.extend([label, str(git[key])])
            if not any(git.get(key) for key in ("status_short", "diff_stat", "diff")):
                lines.append("日志没有记录待提交的改动。")
    return "\n".join(lines)


def update_buffer(buffer, old, new):
    if old == new:
        return
    if new.startswith(old):
        buffer.insert(buffer.get_end_iter(), new[len(old):])
        return
    prefix = 0
    while prefix < min(len(old), len(new)) and old[prefix] == new[prefix]:
        prefix += 1
    old_end, new_end = len(old), len(new)
    while old_end > prefix and new_end > prefix and old[old_end - 1] == new[new_end - 1]:
        old_end -= 1
        new_end -= 1
    buffer.delete(buffer.get_iter_at_offset(prefix), buffer.get_iter_at_offset(old_end))
    buffer.insert(buffer.get_iter_at_offset(prefix), new[prefix:new_end])


class MonitorWindow(Gtk.ApplicationWindow):
    def __init__(self, application, repository=None):
        super().__init__(application=application, title="Codex实时监工看板")
        self.set_default_size(1120, 740)
        self.repository = repository if repository is not None else RunsRepository()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="runs-reader")
        self.closed = False
        self.future = None
        self.refresh_pending = False
        self.error = None
        self.tasks = {}
        self.rows = {}
        self.latest = None
        self.selected = None
        self.detail_task = None
        self.updating_rows = False
        self.contents = [""] * len(TABS)
        self.views = []

        self.css = Gtk.CssProvider()
        self.css.load_from_data(CSS.encode())
        Gtk.StyleContext.add_provider_for_display(
            self.get_display(), self.css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        root.add_css_class("dashboard")
        self.set_child(root)

        summary = Gtk.Box(spacing=8)
        root.append(summary)
        self.stats = []
        for label, style in (
            ("正在干活", "stat-running"), ("今日已完成", "stat-completed"), ("失败", "stat-failed")
        ):
            card = Gtk.Label(label=f"{label} 0 个")
            card.add_css_class("stat")
            card.add_css_class(style)
            summary.append(card)
            self.stats.append((card, label))

        self.today_usage = Gtk.Label(xalign=0, wrap=True)
        self.today_usage.add_css_class("stat")
        root.append(self.today_usage)

        quota_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        quota_card.add_css_class("stat")
        root.append(quota_card)
        quota_card.append(Gtk.Label(label="GPT 剩余额度", xalign=0))
        self.quota_status = Gtk.Label(label=NO_QUOTA, xalign=0, wrap=True)
        quota_card.append(self.quota_status)
        quota_row = Gtk.Box(spacing=16, homogeneous=True)
        quota_card.append(quota_row)
        self.quota_windows = []
        for name in ("5小时额度", "7天周额度"):
            column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, visible=False)
            label = Gtk.Label(xalign=0, wrap=True)
            bar = Gtk.ProgressBar()
            bar.update_property([Gtk.AccessibleProperty.LABEL], [name])
            reset = Gtk.Label(xalign=0, wrap=True)
            for widget in (label, bar, reset):
                column.append(widget)
            quota_row.append(column)
            self.quota_windows.append((name, column, label, bar, reset))

        controls = Gtk.Box(spacing=12)
        controls.set_valign(Gtk.Align.CENTER)
        root.append(controls)
        auto_label = Gtk.Label(label="自动实时刷新")
        controls.append(auto_label)
        self.auto = Gtk.Switch(active=True, valign=Gtk.Align.CENTER)
        self.auto.update_property([Gtk.AccessibleProperty.LABEL], ["自动实时刷新"])
        self.auto.connect("notify::active", self._auto_changed)
        controls.append(self.auto)
        self.running = Gtk.CheckButton(label="只看正在干活")
        self.running.connect("toggled", lambda *_: self._update_rows())
        controls.append(self.running)
        self.follow = Gtk.CheckButton(label="自动跟随最新派单", active=True)
        controls.append(self.follow)
        spacer = Gtk.Box(hexpand=True)
        controls.append(spacer)
        refresh = Gtk.Button(label="立即刷新")
        refresh.connect("clicked", lambda *_: self.refresh())
        controls.append(refresh)
        folder = Gtk.Button(label="打开日志目录")
        folder.connect("clicked", self._open_folder)
        controls.append(folder)

        split = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, position=320, vexpand=True)
        split.set_resize_start_child(False)
        split.set_shrink_start_child(False)
        root.append(split)
        left = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, min_content_width=250)
        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.listbox.add_css_class("tasks")
        self.listbox.set_placeholder(Gtk.Label(label="没有符合条件的派单"))
        self.listbox.set_sort_func(self._sort_rows)
        self.listbox.connect("row-selected", self._selection_changed)
        left.set_child(self.listbox)
        split.set_start_child(left)

        self.notebook = Gtk.Notebook(scrollable=True, hexpand=True)
        self.notebook.add_css_class("details")
        detail = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.banner = Gtk.Label(xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR)
        self.banner.add_css_class("stat")
        detail.append(self.banner)
        self.notebook.set_vexpand(True)
        detail.append(self.notebook)
        split.set_end_child(detail)
        for title in TABS:
            scroll = Gtk.ScrolledWindow()
            view = Gtk.TextView(editable=False, cursor_visible=False, wrap_mode=Gtk.WrapMode.WORD_CHAR)
            view.set_left_margin(16)
            view.set_right_margin(16)
            view.set_top_margin(16)
            view.set_bottom_margin(16)
            view.set_pixels_below_lines(3)
            scroll.set_child(view)
            self.views.append((view, scroll))
            self.notebook.append_page(scroll, Gtk.Label(label=title))
        self.notice = Gtk.Label(xalign=0, visible=False)
        root.append(self.notice)
        self._show_detail(None, EMPTY)
        self.connect("close-request", self._close)
        self.timer = GLib.timeout_add(800, self.tick)
        self.refresh()

    def _open_folder(self, _button):
        try:
            Gio.AppInfo.launch_default_for_uri(self.repository.runs_dir.absolute().as_uri(), None)
        except GLib.Error:
            self.notice.set_label("打不开日志目录，请确认目录已经创建。")
            self.notice.set_visible(True)

    def _close(self, *_):
        self.closed = True
        GLib.source_remove(self.timer)
        self.executor.shutdown(wait=False, cancel_futures=True)
        Gtk.StyleContext.remove_provider_for_display(self.get_display(), self.css)
        return False

    def _auto_changed(self, *_):
        if self.auto.get_active():
            self.refresh()

    def tick(self):
        if self.auto.get_active() and self.future is None:
            self.refresh()
        return GLib.SOURCE_CONTINUE

    def refresh(self):
        if self.future is not None:
            self.refresh_pending = True
            return
        self.future = self.executor.submit(
            self._snapshot, self.selected, self.latest, self.follow.get_active(), self.running.get_active()
        )
        self.future.add_done_callback(lambda future: GLib.idle_add(self._apply, future))

    def _snapshot(self, selected, last_latest, follow, running):
        tasks = self.repository.list_tasks(limit=None)
        quota = read_codex_quota()
        visible = [task for task in tasks if not running or task.status == "running"][:60]
        latest = tasks[0].task_id if tasks else None
        by_id = {task.task_id: task for task in visible}
        target = latest if follow and latest != last_latest and latest in by_id else selected
        if target not in by_id:
            target = visible[0].task_id if visible else None
        if target is None:
            return tasks, target, EMPTY, quota
        timeline = self.repository.load_timeline(target, by_id[target])
        prompt = self.repository.load_prompt(target)
        report = self.repository.load_report(target)
        return tasks, target, (
            "\n\n".join(entry.title + ("\n" + entry.detail if entry.detail else "")
                        for entry in timeline) or EMPTY[0],
            "🧭 规划师交代的任务\n\n" + prompt if prompt else EMPTY[1],
            report_text(by_id[target], report),
        ), quota

    def _show_quota(self, quota):
        self.quota_status.set_label(quota.update_text if quota else NO_QUOTA)
        windows = (quota.primary, quota.secondary) if quota else (None, None)
        for (name, column, label, bar, reset), window in zip(self.quota_windows, windows):
            column.set_visible(quota is not None)
            if window is None:
                column.remove_css_class("quota-low")
                label.set_label(f"{name} · 暂无记录")
                bar.set_visible(False)
                reset.set_visible(False)
                continue
            label.set_label(f"{window.name} · 剩余 {window.remaining_percent:g}%")
            bar.set_fraction(window.remaining_percent / 100)
            bar.update_property([Gtk.AccessibleProperty.LABEL], [window.name])
            reset.set_label(window.reset_text)
            bar.set_visible(True)
            reset.set_visible(True)
            if window.remaining_percent < LOW_QUOTA_PERCENT:
                column.add_css_class("quota-low")
            else:
                column.remove_css_class("quota-low")

    def _apply(self, future):
        self.future = None
        if self.closed:
            return GLib.SOURCE_REMOVE
        try:
            tasks, target, details, quota = future.result()
            self._show_quota(quota)
            for (label, name), count in zip(self.stats, task_counts(tasks, datetime.now().date())):
                label.set_label(f"{name} {count} 个")
            usage = get_today_usage_summary(tasks)
            self.today_usage.set_label(
                f"今日 Token 用量  ·  输入 {usage['input_tokens']:,}"
                f"  ·  缓存命中率 {usage['cache_hit_rate']:.1%}  ·  输出 {usage['output_tokens']:,}"
            )
            self.tasks = {task.task_id: task for task in tasks}
            self.latest = tasks[0].task_id if tasks else None
            if not self.refresh_pending:
                self.selected = target
            self._update_rows()
            if target == self.selected:
                self._show_detail(target, details)
            self.error = None
        except Exception as error:
            self.error = error
            logging.exception("刷新派单失败")
            self.notice.set_label("这次刷新失败，稍后会再试。")
            self.notice.set_visible(True)
        if self.refresh_pending:
            self.refresh_pending = False
            self.refresh()
        return GLib.SOURCE_REMOVE

    def _sort_rows(self, first, second):
        return first.rank - second.rank

    def _update_rows(self):
        tasks = [task for task in self.tasks.values()
                 if not self.running.get_active() or task.status == "running"][:60]
        visible = {task.task_id for task in tasks}
        self.updating_rows = True
        for task_id in self.rows.keys() - visible:
            self.listbox.remove(self.rows.pop(task_id))
        for rank, task in enumerate(tasks):
            row = self.rows.get(task.task_id)
            if row is None:
                row = Gtk.ListBoxRow()
                row.task_id = task.task_id
                row.rank = rank
                row.set_tooltip_text(task.title)
                card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
                card.add_css_class("task-card")
                row.labels = []
                for style in ("", "task-title", "task-meta", "task-meta", "task-meta", "task-meta"):
                    label = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
                    if style:
                        label.add_css_class(style)
                    card.append(label)
                    row.labels.append(label)
                row.set_child(card)
                self.rows[task.task_id] = row
                self.listbox.append(row)
            if row.rank != rank:
                row.rank = rank
                row.changed()
            status = STATUSES.get(task.status, "⚪ 状态未知")
            if task.mode == "resume":
                status += "   🔁 打回返工"
            started = task.started_at.strftime("%m月%d日 %H:%M:%S") if task.started_at else "时间未知"
            values = (status, task.title, Path(task.workdir).name or "项目目录未知",
                      f"{started}  ·  {int(task.duration_seconds)} 秒",
                      task_configuration(task), task_token_text(task))
            row.set_tooltip_text("\n".join((task.title, *values[-2:])))
            for label, value in zip(row.labels, values):
                if label.get_label() != value:
                    label.set_label(value)
        if self.selected not in visible:
            self.selected = tasks[0].task_id if tasks else None
            self._show_detail(self.selected, EMPTY)
            self.refresh()
        self.listbox.select_row(self.rows.get(self.selected))
        self.updating_rows = False

    def _selection_changed(self, _list, row):
        if not self.updating_rows and row is not None and self.selected != row.task_id:
            self.selected = row.task_id
            self._show_detail(self.selected, ("正在读取直播…", "正在读取任务单…", "正在读取报告…"))
            self.refresh()

    def _show_detail(self, task_id, details):
        task = self.tasks.get(task_id)
        self.banner.set_visible(task is not None)
        if task:
            self.banner.set_label(
                f"{task_configuration(task)} · 用时 {int(task.duration_seconds)} 秒\n"
                f"{task_token_text(task)}"
            )
        changed_task = self.detail_task != task_id
        self.detail_task = task_id
        for index, ((view, scroll), new) in enumerate(zip(self.views, details)):
            new = new.replace("\x00", "�")
            if changed_task:
                view.get_buffer().set_text(new)
                scroll.get_vadjustment().set_value(0)
            else:
                update_buffer(view.get_buffer(), self.contents[index], new)
            self.contents[index] = new
