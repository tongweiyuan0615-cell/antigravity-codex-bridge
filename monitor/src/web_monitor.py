"""Serve the local, read-only Codex monitor."""
from __future__ import annotations

import argparse
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import threading
import webbrowser

if __package__:
    from .run_reader import LOW_QUOTA_PERCENT, RunsRepository, get_today_usage_summary, read_codex_quota
else:
    from run_reader import LOW_QUOTA_PERCENT, RunsRepository, get_today_usage_summary, read_codex_quota


class MonitorServer(ThreadingHTTPServer):
    def __init__(self, port: int, runs_dir: Path | None = None):
        self.repository = RunsRepository(runs_dir)
        self.lock = threading.Lock()
        self.page = Path(__file__).with_name("dashboard.html").read_bytes()
        super().__init__(("127.0.0.1", port), MonitorHandler)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_port}"


class MonitorHandler(BaseHTTPRequestHandler):
    server: MonitorServer

    def log_message(self, *_):
        pass

    def send_payload(self, status, body, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", (
            "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
        ))
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status, data):
        body = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
        self.send_payload(status, body, "application/json; charset=utf-8")

    def do_GET(self):
        host = self.headers.get_all("Host")
        if host != [f"127.0.0.1:{self.server.server_port}"] and host != [
            f"localhost:{self.server.server_port}"
        ]:
            self.send_json(HTTPStatus.FORBIDDEN, {"error": "请使用本机看板地址"})
            return

        path = self.path.partition("?")[0]
        if path == "/":
            self.send_payload(HTTPStatus.OK, self.server.page, "text/html; charset=utf-8")
            return

        repo = self.server.repository
        match = re.fullmatch(r"/api/task/([a-zA-Z0-9][a-zA-Z0-9_-]*)", path)
        if path == "/api/tasks":
            with self.server.lock:
                tasks = [asdict(task) for task in repo.list_tasks()]
            quota = read_codex_quota()
            quota_data = asdict(quota) if quota else None
            if quota_data is not None:
                quota_data["update_text"] = quota.update_text
                for key, window in (("primary", quota.primary), ("secondary", quota.secondary)):
                    if window is not None:
                        quota_data[key]["reset_text"] = window.reset_text
                        quota_data[key]["low"] = window.remaining_percent < LOW_QUOTA_PERCENT
            data = {"tasks": tasks, "quota": quota_data}
        elif path == "/api/usage/today":
            with self.server.lock:
                data = get_today_usage_summary(repo.list_tasks(limit=None))
        elif match:
            task_id = match[1]
            with self.server.lock:
                task = next((task for task in repo.list_tasks(limit=None) if task.task_id == task_id), None)
                data = {
                    "task": asdict(task),
                    "timeline": [asdict(entry) for entry in repo.load_timeline(task_id, task)],
                    "prompt": repo.load_prompt(task_id),
                    "report": repo.load_report(task_id),
                } if task else None
        else:
            data = None
        if data is None:
            self.send_json(HTTPStatus.NOT_FOUND, {"error": "找不到页面或任务"})
        else:
            self.send_json(HTTPStatus.OK, data)


def main():
    parser = argparse.ArgumentParser(description="启动 Codex 实时监工网页版")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--runs-dir", type=Path)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port 必须在 0 至 65535 之间")
    try:
        server = MonitorServer(args.port, args.runs_dir)
    except OSError as exc:
        parser.exit(1, f"启动看板失败：{exc}\n")
    with server:
        print(f"监工看板已启动：{server.url}（Ctrl+C 停止）", flush=True)
        if not args.no_browser:
            threading.Thread(target=webbrowser.open, args=(server.url,), daemon=True).start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
