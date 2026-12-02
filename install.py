#!/usr/bin/env python3
"""Install the Antigravity bridge and its local monitor."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
MARKER = ".antigravity-codex-bridge"
DATA_ENV = "ANTIGRAVITY_CODEX_DATA_DIR"


def is_present(path):
    return path.exists() or path.is_symlink()


def is_managed(path):
    return path.is_dir() and not path.is_symlink() and (path / MARKER).is_file()


def is_launcher(path):
    return (
        path.is_file() and not path.is_symlink()
        and MARKER in path.read_bytes()[:256].decode("utf-8", errors="replace")
    )


def launcher(command, windows, env=None):
    if windows:
        def quote(value):
            if any(char in value for char in '"\r\n'):
                raise ValueError("Windows 启动路径不能含有引号或换行。")
            return '"' + value.replace("%", "%%") + '"'

        lines = ["@echo off", f"rem {MARKER}", "setlocal DisableDelayedExpansion", "chcp 65001 >nul"]
        if env:
            lines.append(f"set {quote('='.join(env))}")
        lines.append(" ".join(map(quote, command)) + " %*")
        return "\r\n".join(lines) + "\r\n"
    prefix = f"export {env[0]}={shlex.quote(env[1])}\n" if env else ""
    return f'#!/bin/sh\n# {MARKER}\n{prefix}exec {shlex.join(command)} "$@"\n'


def supports_gtk4():
    # Use the same Python command as monitor/run.sh.
    try:
        return subprocess.run(
            ["python3", "-c", 'import gi; gi.require_version("Gtk", "4.0"); from gi.repository import Gtk'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def shortcut(home, web_command, windows, monitor=None):
    desktop = home / "Desktop"
    if windows and home == Path.home() and (profile := os.environ.get("USERPROFILE")):
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                value, _ = winreg.QueryValueEx(key, "Desktop")
        except FileNotFoundError:
            value = ""
        desktop = Path(os.path.expandvars(value)) if value else Path(profile) / "Desktop"
    if sys.platform == "darwin":
        return desktop / "Codex Monitor.command", launcher(web_command, False)
    if windows:
        return desktop / "Codex Monitor.cmd", launcher(web_command, True)

    if monitor is not None and sys.platform.startswith("linux") and supports_gtk4():
        content = desktop_entry([str(monitor / "run.sh")], icon=monitor / "assets/icon.svg")
    else:
        content = desktop_entry(web_command, terminal=True)
    localized = home / "桌面"
    if localized.is_dir():
        return localized / "Codex实时监工.desktop", content
    return desktop / "codex-bridge-monitor.desktop", content


def desktop_entry(command, terminal=False, icon=None):
    # Desktop Entry Exec uses its own quoting and percent field codes.
    def desktop_quote(value):
        if any(char in value for char in "\r\n"):
            raise ValueError("桌面快捷方式的路径不能含有换行。")
        escaped = value.replace("%", "%%")
        for char in ('\\', '"', '`', '$'):
            escaped = escaped.replace(char, '\\' + char)
        return '"' + escaped.replace('\\', '\\\\') + '"'

    command = " ".join(map(desktop_quote, command))
    icon_line = "Icon=" + str(icon).replace("\\", "\\\\") + "\n" if icon is not None else ""
    return (
        f"[Desktop Entry]\n# {MARKER}\nType=Application\n"
        f"Name=Codex 实时监工\nExec={command}\nTerminal={'true' if terminal else 'false'}\n"
        f"{icon_line}"
    )


def write_launcher(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        staged = Path(temporary.name)
        temporary.write(content.encode("utf-8"))
    try:
        staged.chmod(0o755)
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


def health_check(server_config, dispatch):
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    env = {**os.environ, **server_config["env"], "PYTHONDONTWRITEBYTECODE": "1"}
    result = subprocess.run(
        [server_config["command"], *server_config["args"]],
        input="".join(json.dumps(message) + "\n" for message in requests),
        capture_output=True, encoding="utf-8", timeout=15, check=True, env=env,
    )
    replies = {reply["id"]: reply["result"] for reply in map(json.loads, result.stdout.splitlines())}
    if replies[1]["serverInfo"]["name"] != "codex-executor" or not replies[2]["tools"]:
        raise ValueError("MCP 返回的插件信息不完整。")
    return subprocess.run(
        [sys.executable, str(dispatch), "doctor"],
        capture_output=True, encoding="utf-8", errors="replace", timeout=15, env=env,
    ).returncode == 0


@contextmanager
def install_tree(staged, destination, backup, temporary):
    previous = None
    if is_present(destination):
        previous = temporary / "previous" if is_managed(destination) else backup
        if is_present(previous):
            raise FileExistsError(f"已有备份，请先检查：{previous}")
        destination.rename(previous)
    try:
        staged.rename(destination)
        yield
    except BaseException:
        if is_managed(destination):
            shutil.rmtree(destination)
        if previous is not None:
            previous.rename(destination)
        raise


def main():
    parser = argparse.ArgumentParser(description="安装或卸载 Antigravity + Codex 协作工具")
    parser.add_argument("--target-home", type=Path, default=Path.home())
    parser.add_argument("--uninstall", action="store_true")
    parser.add_argument("--with-desktop-shortcut", action="store_true")
    args = parser.parse_args()

    home = args.target_home.expanduser().resolve()
    plugins = home / ".gemini/config/plugins"
    destination = plugins / "codex-executor"
    backup = plugins.parent / "codex-executor.before-bridge"
    windows = os.name == "nt"
    command = home / ".local/bin" / ("codex-dispatch.cmd" if windows else "codex-dispatch")
    dispatch = destination / "bin/codex-dispatch"
    data = home / ".gemini/antigravity/plugin_data/codex-executor"
    web = [sys.executable, str(destination / "monitor/src/web_monitor.py"), "--runs-dir", str(data / "runs")]
    linux_desktop = not windows and sys.platform != "darwin"
    application = home / ".local/share/applications/codex-live-monitor.desktop"

    try:
        desktop, desktop_content = shortcut(
            home, web, windows, None if args.uninstall else destination / "monitor",
        ) if (
            args.uninstall or args.with_desktop_shortcut
        ) else (None, None)
        if args.uninstall:
            if is_managed(destination):
                shutil.rmtree(destination)
            if not is_present(destination) and is_present(backup):
                backup.rename(destination)
            shortcuts = [command, desktop]
            if linux_desktop:
                shortcuts.extend((application, home / "桌面/Codex实时监工.desktop",
                                  home / "Desktop/codex-bridge-monitor.desktop"))
            for path in shortcuts:
                if is_launcher(path):
                    path.unlink()
            print("卸载完成。派单记录和工作树保留在原处。")
            return 0

        if destination.is_symlink() or (is_present(destination) and not destination.is_dir()):
            raise FileExistsError(f"安装位置已被其他文件占用：{destination}")
        legacy_link = command.is_symlink() and command.resolve() == dispatch
        launchers = {command: launcher([sys.executable, str(dispatch)], windows, (DATA_ENV, str(data)))}
        if legacy_link:
            del launchers[command]
        if desktop is not None:
            launchers[desktop] = desktop_content
            if linux_desktop:
                launchers[application] = desktop_entry([str(destination / "monitor/run.sh")])
        for path in launchers:
            if is_present(path) and not is_launcher(path):
                raise FileExistsError(f"启动文件已存在：{path}")

        config = {
            "command": sys.executable,
            "args": [str(destination / "bin/codex_mcp_server.py")],
            "env": {DATA_ENV: str(data), "PYTHONUTF8": "1"},
        }
        plugins.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=plugins, prefix=".bridge-") as scratch:
            temporary = Path(scratch)
            staged = temporary / "plugin"
            ignore = shutil.ignore_patterns("__pycache__", "*.pyc", ".git", "runs", "mcp_config.json")
            shutil.copytree(ROOT / "plugin", staged, ignore=ignore)
            shutil.copytree(ROOT / "monitor", staged / "monitor", ignore=ignore)
            (staged / MARKER).touch()
            (staged / "mcp_config.json").write_text(
                json.dumps({"mcpServers": {"codex-executor": config}}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            with install_tree(staged, destination, backup, temporary):
                codex_ok = health_check(config, dispatch)
                installed = []
                try:
                    for path, content in launchers.items():
                        previous = path.read_bytes() if is_launcher(path) else None
                        link = os.readlink(path) if path.is_symlink() else None
                        write_launcher(path, content)
                        installed.append((path, previous, link))
                except BaseException:
                    for path, previous, link in reversed(installed):
                        path.unlink()
                        if previous is not None:
                            write_launcher(path, previous.decode("utf-8"))
                        elif link is not None:
                            path.symlink_to(link)
                    raise
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(f"操作失败：{exc}", file=sys.stderr)
        return 1

    print("安装完成，MCP 握手与工具列表自检通过。请重启 Antigravity。")
    if is_present(backup):
        print(f"原插件已备份，卸载时会恢复：{backup}")
    if codex_ok:
        print("Codex CLI 版本自检通过。")
    else:
        print("Codex CLI 版本自检未通过。请先安装 Codex CLI，或通过 CODEX_BIN 指定其位置。")
    print(f"终端启动器：{command}")
    print(f"网页看板：{shlex.join(web) if not windows else subprocess.list2cmdline(web)}")
    return 0


if __name__ == "__main__":
    if sys.version_info < (3, 10):
        raise SystemExit("需要 Python 3.10 或更新版本。")
    raise SystemExit(main())
