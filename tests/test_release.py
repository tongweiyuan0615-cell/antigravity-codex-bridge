from contextlib import redirect_stdout
from datetime import datetime
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, build_opener

from monitor.src.run_reader import stale_pid
from monitor.src.web_monitor import MonitorServer

ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
TOOLS = {"codex_execute", "codex_resume", "codex_parallel", "codex_task_status", "codex_list_models"}


def run(*args, **kwargs):
    return subprocess.run(
        [PYTHON, *map(str, args)], cwd=ROOT, capture_output=True,
        encoding="utf-8", timeout=35, check=True,
        env={**os.environ, "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"}, **kwargs,
    )


def load_engine():
    spec = importlib.util.spec_from_file_location("release_engine", ROOT / "plugin/bin/codex_engine.py")
    engine = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(engine)
    return engine


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="bridge test ")
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()

    def test_repository_privacy(self):
        ignored = {".git", "__pycache__"}
        private_user = bytes.fromhex("797477")
        private_path = b"/" + b"home/" + private_user
        user_pattern = re.compile(rb"(?<![\w-])" + private_user + rb"(?![\w-])", re.I)
        secret_pattern = re.compile(rb"(?:sk-(?:proj-)?[A-Za-z0-9_-]{24,}|gh[pousr]_[A-Za-z0-9]{30,}|BEGIN (?:RSA |OPENSSH |EC )?PRIVATE KEY)")
        for folder, dirs, files in os.walk(ROOT):
            dirs[:] = [name for name in dirs if name not in ignored]
            with self.subTest(folder=Path(folder).relative_to(ROOT)):
                self.assertTrue({"runs", "worktrees", ".codex", "plugin_data", "qq-group-broadcaster"}.isdisjoint(dirs))
            for name in files:
                path = Path(folder) / name
                with self.subTest(file=path.relative_to(ROOT)):
                    self.assertNotIn(name, {"auth.json", "mcp_config.json", "events.jsonl", "stderr.log"})
                    self.assertFalse(path.is_symlink())
                    raw = path.read_bytes()
                    self.assertNotIn(private_path, raw)
                    self.assertIsNone(user_pattern.search(raw))
                    self.assertIsNone(secret_pattern.search(raw))

    def test_install_update_uninstall(self):
        plugin = self.home / ".gemini/config/plugins/codex-executor"
        plugin.mkdir(parents=True)
        old = plugin / "local-settings.txt"
        old.write_text("existing installation", encoding="utf-8")
        install = (ROOT / "install.py", "--target-home", self.home)
        for _ in range(2):
            installed = run(*install, "--with-desktop-shortcut")
            self.assertIn("MCP 握手与工具列表自检通过", installed.stdout)
        data = self.home / ".gemini/antigravity/plugin_data/codex-executor"
        config = json.loads((plugin / "mcp_config.json").read_text(encoding="utf-8"))["mcpServers"]["codex-executor"]
        self.assertEqual(config["command"], PYTHON)
        self.assertEqual(config["args"], [str(plugin / "bin/codex_mcp_server.py")])
        self.assertEqual(config["env"]["ANTIGRAVITY_CODEX_DATA_DIR"], str(data))
        self.assertTrue((plugin / "monitor/src/dashboard.html").is_file())
        cmd = self.home / ".local/bin" / ("codex-dispatch.cmd" if os.name == "nt" else "codex-dispatch")
        self.assertTrue(cmd.is_file())
        dispatch = subprocess.run([str(cmd), "--help"], capture_output=True, timeout=15, check=True)
        self.assertIn(b"codex-dispatch", dispatch.stdout)
        desktop, = (self.home / "Desktop").iterdir()
        self.assertTrue(desktop.is_file())
        preserved = data / "test-marker"
        preserved.write_text("preserve", encoding="utf-8")
        run(*install, "--uninstall")
        run(*install, "--uninstall")
        self.assertFalse(cmd.exists())
        self.assertFalse(desktop.exists())
        self.assertTrue(preserved.is_file())
        self.assertEqual(old.read_text(encoding="utf-8"), "existing installation")
        self.assertFalse((plugin / "mcp_config.json").exists())
        old.unlink()
        plugin.rmdir()
        run(*install)
        run(*install, "--uninstall")
        self.assertFalse(plugin.exists())

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux .desktop 快捷方式")
    def test_install_localized_desktop_shortcut(self):
        localized = self.home / "桌面"
        localized.mkdir()
        install = (ROOT / "install.py", "--target-home", self.home)
        icon = localized / "Codex实时监工.desktop"
        application = self.home / ".local/share/applications/codex-live-monitor.desktop"
        monitor = self.home / ".gemini/config/plugins/codex-executor/monitor"
        gi = self.home / "gi"
        gi.mkdir()
        (gi / "repository.py").write_text("Gtk = object()\n", encoding="utf-8")
        with patch.dict(os.environ, {"PYTHONPATH": str(self.home)}):
            (gi / "__init__.py").write_text(
                "def require_version(name, version):\n    raise ValueError(name)\n", encoding="utf-8",
            )
            run(*install, "--with-desktop-shortcut")
            fallback = icon.read_text(encoding="utf-8").splitlines()
            self.assertIn(f'"{monitor / "src/web_monitor.py"}"', next(
                line for line in fallback if line.startswith("Exec=")
            ))
            self.assertIn("Terminal=true", fallback)

            (gi / "__init__.py").write_text(
                "def require_version(name, version):\n    assert (name, version) == ('Gtk', '4.0')\n",
                encoding="utf-8",
            )
            run(*install, "--with-desktop-shortcut")
        native = icon.read_text(encoding="utf-8").splitlines()
        self.assertIn(f'Exec="{monitor / "run.sh"}"', native)
        self.assertIn(f"Icon={monitor / 'assets/icon.svg'}", native)
        self.assertIn("Terminal=false", native)
        self.assertIn(f'Exec="{monitor / "run.sh"}"', application.read_text(encoding="utf-8"))
        self.assertTrue(os.access(monitor / "run.sh", os.X_OK))
        self.assertTrue((monitor / "assets/icon.svg").is_file())
        self.assertFalse((self.home / "Desktop").exists())
        run(*install, "--uninstall")
        self.assertFalse(icon.exists())
        self.assertFalse(application.exists())

    def test_mcp_protocol(self):
        messages = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/list"},
        ]
        wire = "".join(json.dumps({"jsonrpc": "2.0", **message}) + "\n" for message in messages)
        result = subprocess.run(
            [PYTHON, str(ROOT / "plugin/bin/codex_mcp_server.py")],
            input=wire, capture_output=True, encoding="utf-8", check=True, timeout=15,
            env={**os.environ, "ANTIGRAVITY_CODEX_DATA_DIR": str(self.home), "PYTHONDONTWRITEBYTECODE": "1"},
        )
        initialize, tools = map(json.loads, result.stdout.splitlines())
        self.assertEqual(initialize["id"], 1)
        self.assertEqual(initialize["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(initialize["result"]["serverInfo"]["name"], "codex-executor")
        manifest = json.loads((ROOT / "plugin/plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], "1.2.1")
        for readme in (ROOT / "README.md", ROOT / "plugin/README.md"):
            self.assertIn(f"v{manifest['version']}", readme.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(initialize["result"]["serverInfo"]["version"], manifest["version"])
        self.assertEqual(tools["id"], 2)
        self.assertEqual({tool["name"] for tool in tools["result"]["tools"]}, TOOLS)
        efforts = ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"]
        for tool in tools["result"]["tools"]:
            properties = tool["inputSchema"]["properties"]
            if tool["name"] != "codex_list_models":
                wait = properties["wait_seconds"]
                self.assertEqual(wait["default"], 30 if tool["name"] == "codex_task_status" else 120)
                self.assertIn("150", wait["description"])
            if tool["name"] == "codex_execute":
                self.assertEqual(properties["audit_only"]["type"], "boolean")
                self.assertIs(properties["audit_only"]["default"], False)
                self.assertNotIn("audit_only", tool["inputSchema"]["required"])
            if tool["name"] in {"codex_execute", "codex_resume", "codex_parallel"}:
                self.assertEqual(properties["reasoning_effort"]["enum"], efforts)
            if tool["name"] in {"codex_execute", "codex_parallel"}:
                self.assertEqual(properties["design_intent"]["type"], "string")
                self.assertNotIn("design_intent", tool["inputSchema"]["required"])
            if tool["name"] == "codex_parallel":
                fields = properties["tasks"]["items"]["properties"]
                self.assertEqual(fields["reasoning_effort"]["enum"], efforts)
                self.assertEqual(fields["design_intent"]["type"], "string")
                self.assertNotIn("design_intent", properties["tasks"]["items"]["required"])
            if tool["name"] == "codex_list_models":
                self.assertEqual(properties, {})
                self.assertFalse(tool["inputSchema"].get("required"))

    def test_mcp_version_follows_manifest_and_handles_invalid_metadata(self):
        script = self.home / "bin/codex_mcp_server.py"
        script.parent.mkdir()
        script.write_bytes((ROOT / "plugin/bin/codex_mcp_server.py").read_bytes())
        request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}) + "\n"
        with patch.dict(os.environ, {
            "PYTHONPATH": str(ROOT / "plugin/bin"), "ANTIGRAVITY_CODEX_DATA_DIR": str(self.home),
        }):
            for content, expected in ((None, "1.2.1"), ('{"version":"9.8.7"}', "9.8.7"),
                                      ("{", "1.2.1"), ('{"version":null}', "1.2.1")):
                with self.subTest(content=content):
                    if content is not None:
                        (self.home / "plugin.json").write_text(content, encoding="utf-8")
                    reply = json.loads(run(script, input=request).stdout)
                    self.assertEqual(reply["result"]["serverInfo"]["version"], expected)

    def write_models_cache(self):
        cache = self.home / "models_cache.json"
        cache.write_text(json.dumps({"models": [
            {
                "slug": "example-coding",
                "display_name": "示例编码模型",
                "description": "适合复杂代码任务",
                "visibility": "list",
                "supported_reasoning_levels": [
                    {"effort": "medium", "description": "Balanced"},
                    {"effort": "xhigh"},
                ],
            },
            {"slug": "example-hidden", "visibility": "hide"},
            {"slug": "example-public", "visibility": "public"},
            {"slug": "example-default", "visibility": "default"},
            {"slug": "example-unspecified"},
            {"display_name": "Missing slug"},
        ]}, ensure_ascii=False), encoding="utf-8")
        return cache

    def test_list_available_models(self):
        engine = runpy.run_path(str(ROOT / "plugin/bin/codex_engine.py"))
        list_models = engine["list_available_models"]
        self.assertEqual(list_models(self.home), [])
        cache = self.write_models_cache()
        with patch.dict(os.environ, {"CODEX_HOME": str(self.home)}):
            models = list_models()
            self.assertEqual(list_models(self.home / "missing"), [])
        self.assertEqual([model["slug"] for model in models], [
            "example-coding", "example-public", "example-default", "example-unspecified",
        ])
        self.assertEqual(models[0], {
            "slug": "example-coding", "display_name": "示例编码模型",
            "description": "适合复杂代码任务", "efforts": ["medium", "xhigh"],
        })
        self.assertEqual(models[-1]["efforts"], [])
        default_home = self.home / ".codex"
        default_home.mkdir()
        cache = cache.rename(default_home / cache.name)
        with patch.dict(os.environ, {"CODEX_HOME": ""}), patch.object(Path, "home", return_value=self.home):
            self.assertEqual(list_models(), models)
        cache.write_text("{", encoding="utf-8")
        self.assertEqual(list_models(default_home), [])

    def test_codex_list_models(self):
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "codex_list_models"}}
        with patch.dict(os.environ, {
            "CODEX_HOME": str(self.home), "ANTIGRAVITY_CODEX_DATA_DIR": str(self.home),
        }):
            for has_cache in (False, True):
                with self.subTest(has_cache=has_cache):
                    if has_cache:
                        self.write_models_cache()
                    response = run("plugin/bin/codex_mcp_server.py", input=json.dumps(request) + "\n")
                    result = json.loads(response.stdout)["result"]
                    self.assertFalse(result["isError"])
                    report = result["content"][0]["text"]
                    if has_cache:
                        self.assertIn("example-coding (示例编码模型)", report)
                        self.assertIn("medium, xhigh", report)
                        self.assertNotIn("example-hidden", report)
                    else:
                        self.assertIn("No visible models", report)

    def test_cli_models(self):
        cli = ("plugin/bin/codex-dispatch", "models")
        with patch.dict(os.environ, {"CODEX_HOME": str(self.home)}):
            self.assertEqual(json.loads(run(*cli, "--json").stdout), [])
            self.assertIn("No visible models", run(*cli).stdout)
            self.write_models_cache()
            models = json.loads(run(*cli, "--json").stdout)
            report = run(*cli).stdout
        self.assertEqual(models[0]["slug"], "example-coding")
        self.assertEqual(models[0]["efforts"], ["medium", "xhigh"])
        self.assertIn("适合复杂代码任务", report)
        self.assertNotIn("example-hidden", report)

    def test_cli_and_mcp_forward_dispatch_options(self):
        cli = runpy.run_path(str(ROOT / "plugin/bin/codex-dispatch"))
        mcp = runpy.run_path(str(ROOT / "plugin/bin/codex_mcp_server.py"))
        batch = self.home / "batch.json"
        batch.write_text('{"tasks":[{"reasoning_effort":"low"}]}', encoding="utf-8")
        dispatcher_class = cli["CodexDispatcher"]
        with (
            patch.object(dispatcher_class, "__init__", return_value=None),
            patch.object(dispatcher_class, "start_exec") as start,
            patch.object(dispatcher_class, "run_parallel", return_value=[]) as parallel,
            patch.object(dispatcher_class, "resolve_target", return_value={
                "workdir": str(self.home), "codex_thread_id": "example",
            }),
            patch.object(dispatcher_class, "wait_for_task", return_value={"status": "completed"}) as wait,
            patch("builtins.print"),
        ):
            server = mcp["CodexMCPServer"]()
            self.addCleanup(server._pool.shutdown)
            parser = cli["build_parser"]()
            args = parser.parse_args(["exec", "--goal", "测试", "--reasoning-effort", "persistent"])
            cli["cmd_exec"](args)
            self.assertEqual(start.call_args.kwargs["reasoning_effort"], "persistent")
            for name, arguments, handler in (
                ("exec", ["--goal", "测试", "--audit", "-s", "danger-full-access"], start),
                ("resume", ["example", "测试"], start),
                ("parallel", ["--spec", str(batch)], parallel),
            ):
                args = parser.parse_args([name, "--wait", "600", "--reasoning-effort", "max", *arguments])
                cli[f"cmd_{name}"](args)
                waiter = parallel if name == "parallel" else wait
                self.assertEqual(waiter.call_args.kwargs["wait_seconds"], 600.0)
                self.assertEqual(handler.call_args.kwargs["reasoning_effort"], "max")
                if name == "exec":
                    self.assertIs(start.call_args.kwargs["audit_only"], True)
                    self.assertEqual(start.call_args.kwargs["sandbox"], "danger-full-access")
            for name, arguments, handler in (
                ("codex_execute", {"workdir": str(self.home), "goal": "审计", "audit_only": True,
                                   "sandbox": "danger-full-access"}, start),
                ("codex_resume", {"target": "example", "instructions": "测试"}, start),
                ("codex_parallel", {"workdir": str(self.home)}, parallel),
            ):
                server._execute_tool(1, name, {**arguments, "reasoning_effort": "ultra"})
                self.assertEqual(handler.call_args.kwargs["reasoning_effort"], "ultra")
                if name == "codex_execute":
                    self.assertIs(start.call_args.kwargs["audit_only"], True)
                    self.assertEqual(start.call_args.kwargs["sandbox"], "danger-full-access")

    def test_mcp_wait_defaults_and_cap(self):
        mcp = runpy.run_path(str(ROOT / "plugin/bin/codex_mcp_server.py"))
        server_type = mcp["CodexMCPServer"]
        dispatcher = Mock(spec=mcp["CodexDispatcher"])
        with patch.dict(server_type.__init__.__globals__, CodexDispatcher=lambda: dispatcher):
            server = server_type()
        self.addCleanup(server._pool.shutdown)
        running = {"task_id": "sample", "status": "running"}
        dispatcher.start_exec.return_value = SimpleNamespace(task_id="sample")
        dispatcher.resolve_target.return_value = {"workdir": str(self.home), "codex_thread_id": "example"}
        dispatcher.wait_for_task.return_value = running
        dispatcher.run_parallel.return_value = [running]
        for name, arguments, default in (
            ("codex_execute", {"workdir": str(self.home), "goal": "测试"}, 120),
            ("codex_resume", {"target": "example", "instructions": "继续"}, 120),
            ("codex_parallel", {"workdir": str(self.home), "tasks": [{"goal": "测试"}]}, 120),
            ("codex_task_status", {"task_id": "sample"}, 30),
        ):
            waiter = dispatcher.run_parallel if name == "codex_parallel" else dispatcher.wait_for_task
            for seconds, expected in ((None, default), (45.5, 45.5), (300, 150.0), (600, 150.0)):
                with self.subTest(tool=name, seconds=seconds):
                    waiter.reset_mock()
                    args = arguments if seconds is None else {**arguments, "wait_seconds": seconds}
                    report, failed = server._execute_tool(1, name, args)
                    waiter.assert_called_once()
                    self.assertEqual(waiter.call_args.kwargs["wait_seconds"], expected)
                    self.assertFalse(failed)
                    self.assertIn("RUNNING", report)
                    self.assertIn('task_id="sample"', report)
                    self.assertEqual(server._inflight_tasks, {})
        dispatcher.cancel_task.assert_not_called()
        dispatcher.start_exec.reset_mock()
        for invalid in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "wait_seconds"):
                server._execute_tool(2, "codex_execute", {
                    "workdir": str(self.home), "goal": "测试", "wait_seconds": invalid,
                })
        dispatcher.start_exec.assert_not_called()

    def test_parallel_shares_wait_budget_and_polls_without_delay(self):
        engine = load_engine()
        engine.RUNS_DIR = self.home
        dispatcher = engine.CodexDispatcher()
        handles = []
        for task_id in ("first", "second", "third"):
            folder = self.home / task_id
            folder.mkdir()
            result = {"task_id": task_id, "status": "running"}
            (folder / "result.json").write_text(json.dumps(result), encoding="utf-8")
            handle = SimpleNamespace(task_id=task_id, done_event=Mock())
            dispatcher._active[task_id] = handle
            handles.append(handle)
        with (
            patch.object(engine, "time") as clock,
            patch.object(dispatcher, "start_exec", side_effect=handles),
        ):
            clock.monotonic.side_effect = [10.0, 10.25, 11.0, 11.5]
            results = dispatcher.run_parallel(
                workdir=str(self.home), tasks=[{}, {}, {}], use_worktrees=False,
                max_concurrency=1, wait_seconds=1.0,
            )
        self.assertEqual([result["task_id"] for result in results], ["first", "second", "third"])
        self.assertEqual(handles[0].done_event.wait.call_args_list, [call(timeout=0.75), call(timeout=0.0)])
        for handle in handles[1:]:
            handle.done_event.wait.assert_called_once_with(timeout=0.0)

    def test_dead_loopback_proxy(self):
        engine = load_engine()
        for url, host, port in (
            ("http://127.0.0.1:8080", "127.0.0.1", 8080),
            ("https://localhost", "localhost", 443),
            ("socks5h://[::1]:1080", "::1", 1080),
        ):
            with self.subTest(url=url), patch.object(engine, "_proxy_listens", return_value=False) as listens:
                self.assertTrue(engine._dead_loopback_proxy(url))
                listens.assert_called_once_with(host, port)
                listens.return_value = True
                self.assertFalse(engine._dead_loopback_proxy(url))
        with patch.object(engine, "_proxy_listens") as listens:
            for url in ("http://proxy.example:8080", "http://192.0.2.1:8080", "http://localhost:bad"):
                self.assertFalse(engine._dead_loopback_proxy(url))
            listens.assert_not_called()

    def test_proxy_cleanup_without_gsettings(self):
        engine = load_engine()
        proxy = "http://127.0.0.1:8080"
        env = {
            "HTTP_PROXY": proxy, "https_proxy": proxy, "ALL_PROXY": proxy,
            "NO_PROXY": "localhost", "no_proxy": "localhost", "PATH": "keep",
        }
        with (
            patch.object(subprocess, "run", side_effect=FileNotFoundError),
            patch.object(engine, "_proxy_listens", return_value=False) as listens,
        ):
            engine._sync_gnome_proxy(env)
            listens.assert_called_once_with("127.0.0.1", 8080)
            self.assertEqual(env, {"PATH": "keep"})
            env["HTTP_PROXY"] = "http://proxy.example:8080"
            engine._sync_gnome_proxy(env)
            self.assertEqual(env["HTTP_PROXY"], "http://proxy.example:8080")

    def test_linux_child_syncs_gnome_proxy(self):
        engine = load_engine()
        settings = (
            "org.gnome.system.proxy mode 'manual'\n"
            "org.gnome.system.proxy.http host '127.0.0.1'\n"
            "org.gnome.system.proxy.http port 3128\n"
        )
        inherited = {
            "HTTP_PROXY": "http://old.example:8080", "NO_PROXY": "*,intranet", "no_proxy": "intranet,dev",
        }
        with (
            patch.object(sys, "platform", "linux"),
            patch.dict(os.environ, inherited),
            patch.object(subprocess, "run", return_value=SimpleNamespace(stdout=settings)) as gsettings,
            patch.object(engine, "_proxy_listens", return_value=True) as listens,
        ):
            child = engine.build_child_env()
            self.assertEqual(os.environ["HTTP_PROXY"], inherited["HTTP_PROXY"])
            self.assertEqual(gsettings.call_args.args[0], ["gsettings", "list-recursively", "org.gnome.system.proxy"])
            listens.assert_called_once_with("127.0.0.1", 3128)
            for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy",
                        "SYS_PROXY_URL"):
                self.assertEqual(child[key], "http://127.0.0.1:3128")
            self.assertEqual(child["SYS_PROXY_MANAGED"], "1")
            self.assertEqual(child["NO_PROXY"], child["no_proxy"])
            self.assertEqual(child["NO_PROXY"].split(","), [
                "localhost", "127.0.0.1", "::1", ".local", "10.0.0.0/8", "172.16.0.0/12",
                "192.168.0.0/16", "intranet", "dev",
            ])
            gsettings.return_value.stdout = "org.gnome.system.proxy mode 'none'\n"
            engine._sync_gnome_proxy(child)
            self.assertNotIn("HTTP_PROXY", child)
            self.assertNotIn("SYS_PROXY_MANAGED", child)
            self.assertNotIn("SYS_PROXY_URL", child)

    def test_web_read_only_api_and_live_updates(self):
        folder = self.home / "sample"
        folder.mkdir()
        (folder / "spec.json").write_text(json.dumps({
            "title": "原型", "model": "sample-model", "reasoning_effort": "medium",
            "created_at": datetime.now().astimezone().isoformat(),
        }), encoding="utf-8")
        (folder / "prompt.md").write_text("任务内容 <script>", encoding="utf-8")
        (folder / "last_message.md").write_text("已交活", encoding="utf-8")
        codex_home = self.home / "codex"
        with patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}), MonitorServer(0, self.home) as server:
            self.assertEqual(server.server_address[0], "127.0.0.1")
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                opener = build_opener(ProxyHandler({}))

                def get(path):
                    with opener.open(server.url + path, timeout=5) as response:
                        self.assertEqual(response.headers["Cache-Control"], "no-store")
                        return response.read()

                page = get("/").decode()
                for label in ("对话与干活直播", "任务单", "交活报告", "GPT 剩余额度"):
                    self.assertIn(label, page)
                listing = json.loads(get("/api/tasks"))
                self.assertIsNone(listing["quota"])
                task, = listing["tasks"]
                self.assertEqual(task["task_id"], "sample")
                sessions = codex_home / "sessions"
                sessions.mkdir(parents=True)
                (sessions / "rollout-test.jsonl").write_text(json.dumps({
                    "rate_limits": {
                        "plan_type": "plus",
                        "primary": {"used_percent": 90, "window_minutes": 300, "resets_at": 1},
                        "secondary": {"used_percent": 10, "window_minutes": 10080},
                    },
                    "unrelated": "会话私有内容",
                }), encoding="utf-8")
                body = get("/api/tasks").decode()
                quota = json.loads(body)["quota"]
                self.assertEqual(quota["plan_type"], "plus")
                self.assertEqual(quota["primary"]["remaining_percent"], 10)
                self.assertTrue(quota["primary"]["low"])
                self.assertEqual(quota["primary"]["reset_text"], "已到重置时间，下次调用后刷新")
                self.assertEqual(quota["secondary"]["remaining_percent"], 90)
                self.assertFalse(quota["secondary"]["low"])
                self.assertNotIn("会话私有内容", body)
                detail = json.loads(get("/api/task/sample"))
                self.assertEqual((task["model"], task["reasoning_effort"]), ("sample-model", "medium"))
                self.assertEqual(detail["task"]["input_tokens"], 0)
                self.assertEqual(detail["timeline"][0]["kind"], "planner")
                self.assertEqual(detail["prompt"], "任务内容 <script>")
                self.assertEqual(detail["report"]["final_message"], "已交活")
                (folder / "events.jsonl").write_text(
                    '{"type":"error","message":"测试事件"}\n'
                    '{"type":"turn.completed","usage":{"input_tokens":20,"cached_input_tokens":5,'
                    '"output_tokens":4}}\n', encoding="utf-8",
                )
                detail = json.loads(get("/api/task/sample"))
                self.assertEqual(detail["timeline"][1]["detail"], "测试事件")
                self.assertEqual(detail["task"]["input_tokens"], 20)
                self.assertEqual(json.loads(get("/api/usage/today")), {
                    "input_tokens": 20, "cached_input_tokens": 5, "output_tokens": 4, "cache_hit_rate": 0.25,
                })
                for invalid in ("absent", "%2e%2e", "%5csecret"):
                    with self.assertRaises(HTTPError) as error:
                        get(f"/api/task/{invalid}")
                    self.assertEqual(error.exception.code, 404)
                    error.exception.close()
                connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                try:
                    connection.request("GET", "/api/tasks", headers={"Host": "example.invalid"})
                    response = connection.getresponse()
                    self.assertEqual(response.status, 403)
                    response.read()
                finally:
                    connection.close()
            finally:
                server.shutdown()
                thread.join(timeout=5)

    def test_live_and_exited_process_detection(self):
        self.assertFalse(stale_pid(os.getpid()))
        with subprocess.Popen([PYTHON, "-c", "pass"]) as process:
            process.wait(timeout=10)
            self.assertTrue(stale_pid(process.pid))

    def test_execution_prompt_modes(self):
        build = runpy.run_path(str(ROOT / "plugin/bin/codex_engine.py"))["build_execution_prompt"]
        brief = dict(title="奖励设计", goal="核对得分", design_intent="  只按新增进度计分  ",
                     steps=["追踪奖励计算"], constraints=["保持接口兼容"])
        coding = build(**brief)
        self.assertTrue(coding.startswith("# Execution Spec: 奖励设计\n"))
        for guardrail in ("BLOCKING DESIGN RISK", "Fail fast", "NaN/Inf", "silent fallbacks",
                          "Omit unrelated experiments", "defensive bloat", "obsolete abstractions",
                          "unused compatibility shims", "internal invariant violations", "broad try/except",
                          "external I/O, network, and user input boundaries"):
            self.assertIn(guardrail, coding)
        self.assertEqual(build(**brief, sandbox="danger-full-access"), coding)

        audit = build(**brief, sandbox="read-only")
        self.assertEqual(build(**brief, audit_only=True, sandbox="danger-full-access"), audit)
        self.assertTrue(audit.startswith("# Design & Risk Audit Spec: 奖励设计\n"))
        for requirement in ("Do not modify any repository files", "or run any command that writes",
                            "PASS or BLOCK", "minimum correction", "追踪奖励计算", "保持接口兼容",
                            "Challenge optimistic assumptions", "coupling or boundary risks",
                            "still report BLOCK", "decouples the code", "preserves the core design intent"):
            self.assertIn(requirement, audit)
        self.assertNotIn("Changes Made", audit)
        for prompt in (coding, audit):
            self.assertIn("## Goal\n核对得分\n\n## Core Design Intent\n只按新增进度计分\n\n", prompt)
        self.assertNotIn("## Core Design Intent", build(goal="核对得分", design_intent="  "))

    def test_plain_prompt_passthrough_and_explicit_audit(self):
        build = runpy.run_path(str(ROOT / "plugin/bin/codex_engine.py"))["build_execution_prompt"]
        raw = "\n  复核结论\n\n  保留缩进  \n"
        self.assertEqual(build(prompt=raw), raw.strip())
        self.assertEqual(build(title="续单", prompt=raw, sandbox="danger-full-access"), raw.strip())
        structured = build(prompt=raw, design_intent="保留原始证据")
        self.assertIn("## Core Design Intent\n保留原始证据", structured)
        self.assertIn(f"## Detailed Instructions\n{raw.strip()}", structured)
        for options in ({"sandbox": "read-only"}, {"sandbox": "danger-full-access", "audit_only": True}):
            with self.subTest(options=options):
                audit = build(prompt=raw, **options)
                self.assertTrue(audit.startswith("# Design & Risk Audit Spec:"))
                self.assertIn(raw.strip(), audit)

    def echo_codex(self, dispatcher_type):
        """Keep the real dispatcher and replace only the external CLI with a stdin echo."""
        echo_prompt = (
            "import json, sys\n"
            "print(json.dumps({'type': 'item.completed', 'item': "
            "{'type': 'agent_message', 'text': sys.stdin.read()}}))"
        )
        return patch.dict(dispatcher_type.start_exec.__globals__, {
            "RUNS_DIR": self.home / "runs",
            "WORKTREES_DIR": self.home / "worktrees",
            "resolve_codex_bin": lambda: PYTHON,
            "codex_command": lambda *args: [PYTHON, "-X", "utf8", "-c", echo_prompt],
        })

    def assert_dispatched_intent(self, result, expected):
        self.assertEqual(result["status"], "completed")
        run_dir = Path(result["run_dir"])
        spec = json.loads((run_dir / "spec.json").read_text(encoding="utf-8"))
        self.assertEqual(spec["design_intent"], expected)
        prompt = (run_dir / "prompt.md").read_text(encoding="utf-8")
        self.assertEqual(result["final_message"], prompt.strip())
        if expected:
            self.assertEqual(prompt.count("## Core Design Intent"), 1)
            self.assertIn(f"## Core Design Intent\n{expected.strip()}\n\n", prompt)
        else:
            self.assertNotIn("## Core Design Intent", prompt)
        return spec

    def test_dispatch_persists_and_sends_audit_prompt(self):
        dispatcher_type = load_engine().CodexDispatcher
        with self.echo_codex(dispatcher_type):
            dispatcher = dispatcher_type()
            for sandbox, options in (("read-only", {}), ("danger-full-access", {"audit_only": True})):
                with self.subTest(sandbox=sandbox):
                    handle = dispatcher.start_exec(
                        workdir=str(self.home), sandbox=sandbox, goal="核对方案", design_intent="  复用校验器  ",
                        reasoning_effort="persistent", **options,
                    )
                    result = dispatcher.wait_for_task(handle.task_id, wait_seconds=10)
                    spec = self.assert_dispatched_intent(result, "  复用校验器  ")
                    prompt = result["final_message"]
                    self.assertTrue(prompt.startswith("# Design & Risk Audit Spec:"))
                    self.assertIn("核对方案", prompt)
                    cmd = spec["command"]
                    self.assertEqual(cmd[cmd.index("-s") + 1], sandbox)
                    self.assertEqual(cmd[cmd.index("-c") + 1], 'model_reasoning_effort="persistent"')

    def test_dispatch_preserves_explicit_intent_on_follow_up(self):
        dispatcher_type = load_engine().CodexDispatcher
        with self.echo_codex(dispatcher_type):
            dispatcher = dispatcher_type()
            handle = dispatcher.start_exec(
                workdir=str(self.home), resume_thread_id="example",
                prompt="移除重复校验", design_intent="只在入口校验一次",
            )
            result = dispatcher.wait_for_task(handle.task_id, wait_seconds=10)
            self.assert_dispatched_intent(result, "只在入口校验一次")
            self.assertIn("## Detailed Instructions\n移除重复校验", result["final_message"])

    def test_cli_design_intent_through_dispatch(self):
        cli = runpy.run_path(str(ROOT / "plugin/bin/codex-dispatch"))
        parser = cli["build_parser"]()
        spec = self.home / "spec.json"
        single = {"goal": "简化登录", "design_intent": "统一重试入口"}
        tasks = [{"goal": "检查网关"}, {"goal": "检查客户端", "design_intent": "移除重复请求"}]
        batch = {"tasks": tasks, "design_intent": "只重试一次"}
        with self.echo_codex(cli["CodexDispatcher"]):
            for command, payload, flags, expected in (
                ("exec", single, [], "统一重试入口"),
                ("exec", single, ["--intent", "复用网关"], "复用网关"),
                ("parallel", tasks, [], ""),
                ("parallel", tasks, ["--intent", "数组批次"], "数组批次"),
                ("parallel", batch, [], "只重试一次"),
                ("parallel", batch, ["--intent", "覆盖批次"], "覆盖批次"),
            ):
                with self.subTest(command=command, expected=expected):
                    spec.write_text(json.dumps(payload), encoding="utf-8")
                    if command == "parallel":
                        flags = ["--no-worktrees", *flags]
                    args = parser.parse_args([
                        command, "-C", str(self.home), "--spec", str(spec), "--json", *flags,
                    ])
                    with redirect_stdout(io.StringIO()) as output:
                        self.assertEqual(cli[f"cmd_{command}"](args), 0)
                    result = json.loads(output.getvalue())
                    if command == "exec":
                        self.assert_dispatched_intent(result, expected)
                    else:
                        inherited, overridden = result
                        self.assert_dispatched_intent(inherited, expected)
                        self.assert_dispatched_intent(overridden, "移除重复请求")

    def test_mcp_design_intent_through_dispatch(self):
        mcp = runpy.run_path(str(ROOT / "plugin/bin/codex_mcp_server.py"))
        with self.echo_codex(mcp["CodexDispatcher"]):
            server = mcp["CodexMCPServer"]()
            self.addCleanup(server._pool.shutdown)
            report, failed = server._execute_tool(1, "codex_execute", {
                "workdir": str(self.home), "goal": "简化登录", "design_intent": "统一重试入口",
            })
            self.assertFalse(failed)
            self.assertIn("## Core Design Intent\n统一重试入口", report)
            report, failed = server._execute_tool(2, "codex_parallel", {
                "workdir": str(self.home), "design_intent": "批次意图", "use_worktrees": False,
                "tasks": [
                    {"title": "网关", "goal": "检查重试", "design_intent": ""},
                    {"title": "客户端", "goal": "检查请求", "design_intent": "子任务意图"},
                ],
            })
            self.assertFalse(failed)
            self.assertEqual(report.count("## Core Design Intent\n批次意图"), 1)
            self.assertEqual(report.count("## Core Design Intent\n子任务意图"), 1)

    def test_explicit_worktree_isolation_never_falls_back(self):
        engine = load_engine()
        with self.echo_codex(engine.CodexDispatcher), patch.dict(os.environ, {
            "GIT_CEILING_DIRECTORIES": str(self.home.parent),
        }):
            dispatcher = engine.CodexDispatcher()
            with self.assertRaisesRegex(RuntimeError, "Cannot create isolated git worktree"):
                dispatcher.run_parallel(
                    workdir=str(self.home), use_worktrees=False,
                    tasks=[{"goal": "候选方案", "isolate_worktree": True}],
                )
            self.assertFalse(list(engine.RUNS_DIR.glob("*/prompt.md")))

    def test_dispatch_records_unicode_and_cancels_active_process(self):
        engine = load_engine()
        fake = self.home / "fake_codex.py"
        fake.write_text(
            "import json, sys, time\n"
            "assert sys.stdin.read().strip() == '验收任务'\n"
            "print(json.dumps({'type': 'item.completed', 'item': "
            "{'type': 'agent_message', 'text': '完成'}}), flush=True)\n"
            "for count in (10, 20):\n"
            "    print(json.dumps({'type': 'turn.completed', 'usage': "
            "{'input_tokens': count, 'cached_input_tokens': 2, 'output_tokens': 3}}), flush=True)\n"
            "if len(sys.argv) > 1: time.sleep(30)\n",
            encoding="utf-8",
        )
        exec_command = [PYTHON, "-X", "utf8", str(fake)]
        with (
            patch.object(engine, "RUNS_DIR", self.home / "runs"),
            patch.object(engine, "resolve_codex_bin", return_value=PYTHON),
            patch.object(engine, "codex_command", side_effect=[exec_command, exec_command + ["wait"]]) as command,
        ):
            dispatcher = engine.CodexDispatcher()
            with self.assertRaisesRegex(ValueError, "reasoning_effort"):
                dispatcher.start_exec(workdir=str(self.home), reasoning_effort="invalid")
            first = dispatcher.start_exec(
                workdir=str(self.home), prompt="验收任务", resume_thread_id="fake-id",
                model="sample-model", reasoning_effort="xhigh",
            )
            done = dispatcher.wait_for_task(first.task_id, wait_seconds=10)
            self.assertEqual((done["status"], done["final_message"]), ("completed", "完成"))
            argv = command.call_args.args
            self.assertEqual(argv[argv.index("-c") + 1], 'model_reasoning_effort="xhigh"')
            usage = {"input_tokens": 30, "cached_input_tokens": 4, "output_tokens": 6}
            for record in (done, json.loads((first.run_dir / "spec.json").read_text(encoding="utf-8"))):
                self.assertEqual((record["model"], record["reasoning_effort"]), ("sample-model", "xhigh"))
                self.assertEqual(record["usage"], usage)
            second = dispatcher.start_exec(workdir=str(self.home), prompt="验收任务", resume_thread_id="fake-id")
            try:
                stopped = dispatcher.cancel_task(second.task_id)
                self.assertEqual(stopped["status"], "cancelled")
                self.assertIsNotNone(second.proc.poll())
            finally:
                if second.proc.poll() is None:
                    second.proc.kill()
                second.proc.wait(timeout=10)
                second.done_event.wait(timeout=10)

            with (
                patch.object(dispatcher, "start_exec", return_value=SimpleNamespace(task_id="example")) as start,
                patch.object(dispatcher, "wait_for_task", return_value={"status": "completed"}),
            ):
                dispatcher.run_parallel(
                    workdir=str(self.home), tasks=[{}, {"reasoning_effort": "low"}],
                    use_worktrees=False, max_concurrency=1, reasoning_effort="high",
                )
                self.assertEqual([call.kwargs["reasoning_effort"] for call in start.call_args_list],
                                 ["high", "low"])

    def test_web_command_line(self):
        script = ROOT / "monitor/src/web_monitor.py"
        self.assertIn("--no-browser", run(script, "--help").stdout)
        self.assertIn("--runs-dir", run(script, "--help").stdout)
