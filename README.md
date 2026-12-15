# Antigravity + Codex 协作桥 v1.2.1

Antigravity 拆需求、写任务单、验收改动。Codex CLI 负责改代码和跑测试。实时监工看板把交接过程放在一个窗口里，随时能看到派了什么活、正在做什么、最后交了什么。

~~~mermaid
flowchart LR
    U["你提出需求"] --> A["Antigravity 拆任务并写验收标准"]
    A -->|"MCP 派单"| C["Codex CLI 改代码、跑测试"]
    C -->|"写入本机派单记录"| M["实时监工看板"]
    C -->|"交活报告"| R["Antigravity 核对改动和测试"]
    R -->|"有遗漏，继续原会话"| C
    R -->|"验收通过"| U
~~~

## 一键安装

准备 Python 3.10+、Antigravity 和已完成登录设置的 Codex CLI。使用并行工作树还需要 Git。下载或克隆本仓库后，在仓库根目录运行对应命令。

| 系统 | 安装 | 卸载 |
| --- | --- | --- |
| Windows PowerShell | `py -3 install.py` | `py -3 install.py --uninstall` |
| macOS | `python3 install.py` | `python3 install.py --uninstall` |
| Linux | `python3 install.py` | `python3 install.py --uninstall` |

Windows 若没有 `py`，可用已加入 PATH 的 `python`。安装器按当前 Python 和插件的位置生成 MCP 配置，并检查 MCP 握手、工具列表和 Codex CLI 版本。安装后重启 Antigravity，启用 **Codex Planner & Executor**。若宿主需要手动添加 MCP 服务，可在其 MCP 设置里合并安装器在 `~/.gemini/config/plugins/codex-executor/mcp_config.json` 生成的 `codex-executor` 条目。

- 加 `--with-desktop-shortcut` 可创建看板快捷方式。Linux 上若 Python 能加载 GTK 4，快捷方式会打开原生窗口，否则打开网页版。
- 加 `--target-home <目录>` 可安装到其他用户目录或临时目录。卸载时使用同一个目录。
- 安装会备份已有的同名旧插件。卸载会恢复该备份，并保留派单记录和工作树。

## 派第一单

打开要改的项目，在 Antigravity 说「请先列出修复方案和验收标准，等我确认后交给 Codex 实现」。Antigravity 可以通过 `codex_execute` 派单、用 `codex_task_status` 查看进度、用 `codex_resume` 把验收反馈送回原会话，或用 `codex_parallel` 分发并行任务。

MCP 派单、续单和并行批次默认等待 120 秒，查询状态默认等待 30 秒。单次调用最多等待 150 秒，为宿主的 180 秒超时留出余量。收到 `RUNNING` 时任务仍在后台执行，用返回的 `task_id` 调用 `codex_task_status` 续等，无需重新派单。命令行不受此上限限制，例如 `codex-dispatch exec --wait 600 --goal "检查测试结果"`。

Gemini 用 `design_intent` 说明为什么能化简、哪些性质必须保留。Codex 对照代码核验假设，遇到阻断问题给出证据。若核心思路成立，优先给出解耦或补齐边界校验的最小改法。交付前，Gemini 检查多余分支、无用兼容层和吞错逻辑，打回原会话精简并复测。

`codex_execute` 和 `codex_parallel` 都接受可选的 `design_intent`。命令行用 `exec --intent` 或 `parallel --intent`，可覆盖 JSON 文件里的顶层意图。并行子任务可单独指定意图，未指定时继承批次设置。

独立模块验收后全部合入。若同一需求要对比创新化简和稳健基线，先确认工作区干净，两路从同一 `HEAD` 提交出发，每个子任务显式传 `isolate_worktree=true`。隔离失败就停止，按同一标准验收后只合入胜者，立即清理淘汰分支及其工作树。

终端也可以用 `codex-dispatch doctor` 和 `codex-dispatch status`。如果终端找不到命令，直接调用安装器打印的启动器绝对路径，或把用户目录下的 `.local/bin` 加入 PATH。Windows 的启动器叫 `codex-dispatch.cmd`。

规划师在新对话首次派单前调用 `codex_list_models`，从本机 Codex 模型缓存查看可选模型及其支持的推理档位。命令行可用 `codex-dispatch models` 查看清单，或用 `codex-dispatch models --json` 获取 JSON 数组。缓存位于 `$CODEX_HOME/models_cache.json`，默认路径为 `~/.codex/models_cache.json`，内容随本机 Codex 刷新。

每次派单、续单或并行拆单前，规划师结合任务的真实难度、风险、上下文和模型特点自主动态选型，不套固定分档表。仅在所选模型支持时使用 `persistent`。清单为空时可省略选型参数，沿用 Codex 配置。

MCP 派单、续单和并行都接受 `model` 与 `reasoning_effort`。命令行的 `exec` / `resume` / `parallel` 都接受 `--model` 与 `--reasoning-effort`。并行指令里的模型和档位用于整批任务，单个子任务可以覆盖。

~~~sh
codex-dispatch exec --goal "把保存按钮的文案改得更清楚" --reasoning-effort low
~~~

复杂方案可先做只读预审，让 Codex 对照代码给出 `PASS` 或 `BLOCK`，并说明阻断问题的证据和最小修正。用 `codex_execute` 时传 `sandbox="read-only"`，命令行用 `-s read-only`，两者都会自动启用预审提示词。也可用 `audit_only=true` 或 `--audit` 显式启用提示词，这两个选项本身不会改变沙箱权限。

~~~sh
codex-dispatch exec -s read-only --audit --goal "检查登录请求是否会重复提交" \
  --intent "由网关统一重试幂等请求，消除客户端和网关的重试叠加"
~~~

## 打开实时监工

从仓库根目录运行下面的命令，或打开安装器创建的桌面启动文件。

~~~sh
python3 monitor/src/web_monitor.py
~~~

Windows 用 `py -3 monitor/src/web_monitor.py`。浏览器会打开 [本机看板](http://127.0.0.1:8765)。左侧选任务，右侧随日志更新 **对话与干活直播**、**任务单** 和 **交活报告**。按 Ctrl+C 停止网页服务。

桌面版和网页版都会把常见命令写成「查看项目文件」「运行自动化测试」等中文动作，并显示规划师的任务摘要和 Codex 的交活总结。任务卡和详情显示模型、推理档位和本单用量。顶部汇总本地当天任务的输入、缓存命中率和输出。已结束的任务按完成日归入统计，其余任务按开始日归入。缓存是输入的一部分，命中率按「缓存 Token ÷ 输入 Token」计算。用量在每轮结束后更新，旧记录缺少汇总时会从事件日志补算。

- **端口被占用**　加 `--port 8766`。
- **只启动服务**　加 `--no-browser`，再打开终端打印的地址。
- **日志在别处**　加 `--runs-dir <目录>`，指向包含各任务文件夹的目录。
- **Linux 原生窗口**　系统安装了 GTK 4 和 Python 的 PyGObject 绑定时，运行 `./monitor/run.sh`。若当前 Python 看不到系统的 `gi`，可在 `monitor/` 内用系统 Python 运行 `-m src.main`。

## 常见问题与安全

- **看板没有任务**　先完成一次派单。默认记录目录是 `~/.gemini/antigravity/plugin_data/codex-executor/runs/`。如果用过 `--target-home`，请用安装器打印的看板命令或指定对应的日志目录。
- **找不到 Codex**　先在终端运行 `codex --version`。也可给启动 Antigravity 的环境设置 `CODEX_BIN`，值为 Codex 可执行文件的绝对路径。
- **Linux 代理**　启动子进程时，插件通过 `gsettings` 读取 GNOME 手动代理。代理端口可连接时会同步代理并合并本地绕过列表。若没有可用配置，且继承的 `HTTP_PROXY` 指向失效的回环端口，插件会清除子进程的代理变量。父进程环境保持不变。
- **Windows 怎么停止任务**　在发起任务的 Antigravity 会话里取消。Windows 的 `codex.cmd` 由命令解释器启动，若需要可靠取消，优先配置原生 `codex.exe`。
- **哪些数据会被看到**　看板只在 IPv4 回环地址提供只读页面。能够访问该本机端口的进程可以读取任务、命令输出和报告。请保管好日志，避免在任务单中写入密钥，并留意 Codex 本身的服务与数据设置。默认派单使用 `workspace-write` 沙箱。

## English quick start

Antigravity plans and reviews. Codex CLI implements the task and runs tests. The local dashboard shows the live timeline, original task brief, and delivery report.

1. Install Python 3.10+, Antigravity and an authenticated Codex CLI. Git is needed for worktree isolation.
2. Run `py -3 install.py` on Windows or `python3 install.py` on macOS/Linux. Restart Antigravity and enable **Codex Planner & Executor**.
3. Run `python3 monitor/src/web_monitor.py` (Windows: `py -3 monitor/src/web_monitor.py`). Add `--with-desktop-shortcut` during installation for a desktop launcher.
4. Run the installer with `--uninstall` to remove it. Task records and worktrees are kept.

The web dashboard and installer use the Python standard library. The optional Linux desktop window uses the system’s GTK 4 and PyGObject.

Before the first dispatch, call `codex_list_models` or run `codex-dispatch models` to see the locally cached models and reasoning levels. Choose the model and effort for each task based on its complexity and risk. Use `persistent` only if the model lists it.

For a read-only design review, set `sandbox="read-only"` on `codex_execute` or run `codex-dispatch exec -s read-only --audit --goal "Review the retry design"`. The read-only sandbox selects the audit prompt automatically. The explicit `audit_only=true` and `--audit` options change only the prompt and leave sandbox permissions unchanged.

## 验证与许可 · Verification and license

~~~sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
PYTHONDONTWRITEBYTECODE=1 ./monitor/run.sh --self-check
~~~

第一条测试安装、MCP、隐私扫描、日志解析和 HTTP 接口。第二条在 Linux 图形会话里用临时数据检查 GTK 窗口的三个页面。Windows 测试可运行 `py -3 -B -m unittest discover -s tests -v`。

MIT，见 [LICENSE](LICENSE)。
