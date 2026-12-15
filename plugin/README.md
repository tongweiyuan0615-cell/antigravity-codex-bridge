# Codex Planner & Executor v1.2.1 (`codex-executor`)

**Antigravity 负责架构规划与代码验收，OpenAI Codex 负责落地编码与跑测。**

开启本插件后，Antigravity 会自动进入 **Planner + Reviewer（规划师 + 验收人）** 模式，将具体代码编写、重构和测试执行派发给本地 Codex CLI。

---

## 工作流程

1. **需求分析与规划（Antigravity）**
   - **复杂/跨模块任务**：我先只读分析项目代码，输出清晰的拆解方案与验收标准，**等你确认后**再派发给 Codex。
   - **明确的小任务**：我直接生成结构化任务规范（Spec）派发给 Codex 执行。
   - **设计意图**　Gemini 用 `design_intent` 讲清为什么能化简，把乐观假设交给 Codex 核验。若思路成立但代码耦合或边界风险阻碍落地，Codex 仍判 `BLOCK`，给出证据和保留核心思路的最小修正。
   - **动态选型**　新对话首次派单前调用 `codex_list_models`。每次派单、续单或并行拆单时，根据任务难度、风险、上下文和模型特点选择 `model` 与 `reasoning_effort`，不套固定分档表。仅在模型支持时使用 `persistent`，清单为空时沿用 Codex 配置。
   - **只读预审**　复杂方案可先用 `codex_execute` 传 `sandbox="read-only"`，让 Codex 对照代码给出 `PASS` 或 `BLOCK`。该沙箱自动启用预审提示词。显式传入 `audit_only=true`（命令行 `exec --audit`）只切换提示词，沙箱权限保持不变。
2. **代码实现与自测（Codex CLI）**
   - 默认运行在 `workspace-write` 沙箱中（允许在目标项目内读写代码、运行构建与测试命令）。
   - 独立模块并行开发，验收后全部合入。双路赛马时，从同一干净的 `HEAD` 提交出发，每个候选显式传 `isolate_worktree=true`，隔离失败即报错。用相同标准比较创新化简与稳健基线，只合入胜者，立即清理淘汰分支及其工作树。
3. **自动验收与打回重做（Antigravity -> Codex）**
   - Gemini 核对 `git diff` 和测试退出码，打回多余的补丁分支、无用兼容层和吞错的 `try/except`，保留必要的边界校验。
   - 若发现漏改、边界 Bug 或测试未过，我会通过 `codex_resume` 在**同一个 Codex 上下文会话**中精准打回返工，直到验收通过。

---

## 包含组件

- **全局规则 (`rules/AGENTS.md`)**：插件开启时自动生效；想临时恢复由 Antigravity 自己写代码时，在插件管理页一键关闭本插件，或在对话中说一句“你直接改，不用调 codex”即可。
- **MCP 工具服务 (`bin/codex_mcp_server.py`)**：
  - `codex_list_models` 从本地 Codex 缓存列出可选模型和各自支持的推理档位，无需参数。
  - `codex_execute` 派发结构化单任务，可选填 `design_intent`（命令行 `exec --intent`）。
  - `codex_resume`：基于 `task_id` 或 `codex_thread_id` 继续会话/打回修改
  - `codex_parallel` 并发调度。子任务继承批次的 `design_intent`（命令行 `parallel --intent`），也可单独覆盖。
  - `codex_task_status`：查看历史任务、等待长耗时后台任务、取消任务或清理 worktree
  - `wait_seconds`：派单、续单和并行批次默认等待 120 秒，查询状态默认等待 30 秒，单次 MCP 调用最多等待 150 秒。未完成的任务返回 `RUNNING`，用 `task_id` 调用 `codex_task_status` 续等或传 `cancel=true` 取消。
- **命令行工具 (`codex-dispatch`)**：运行仓库根目录的安装器后，用户目录下的 `.local/bin` 会有启动器（Windows 为 `codex-dispatch.cmd`）。你也可以从终端直接调度：
  ```bash
  codex-dispatch doctor
  codex-dispatch models
  codex-dispatch status
  codex-dispatch exec -C /path/to/repo -s read-only --audit --goal "检查登录重试方案是否会导致重复请求"
  codex-dispatch exec -C /path/to/repo --goal "修复登录超时" --intent "只在网关重试幂等请求，消除重复重试"
  codex-dispatch resume "<task_id>" "补充空指针单测并重跑 pytest"
  ```
- **运行日志与审计目录**：`~/.gemini/antigravity/plugin_data/codex-executor/runs/<task_id>/`（保存每次派发的 `prompt.md`、`events.jsonl`、`last_message.md` 与 `result.json`）。
