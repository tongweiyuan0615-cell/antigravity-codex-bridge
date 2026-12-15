---
name: codex-orchestration
description: >-
  Playbook for orchestrating OpenAI Codex CLI as the implementation executor under Antigravity's
  planning and code review. Use when crafting multi-step or parallel Git worktree execution specs,
  merging parallel Codex branches, or invoking the codex-dispatch CLI directly.
---

# Codex Orchestration Playbook

Use this skill when decomposing engineering work for Codex (`codex_execute`, `codex_resume`, `codex_parallel`, `codex_task_status`) or driving `codex-dispatch` via shell.

## 1. Writing High-Precision Task Specs

Because Codex runs non-interactively (`-a never`), ambiguity in your spec wastes turns or causes drift. Always ground your spec by reading relevant files first, then populate:

- **`workdir`**: Exact absolute project root (if creating a brand-new scratch project with no active workspace, resolve `~/.gemini/antigravity/scratch/<project-name>` against the current user home).
- **`title`** & **`goal`**: One-sentence outcome statement.
- **`design_intent`** 由 Gemini 说明为什么能化简、要保留什么性质。例如“网关能识别幂等请求，由它统一重试，消除客户端和网关的重试叠加”。把“所有写请求都有幂等键”等乐观假设列入 `context`，交给 Codex 核验。
- **`context`**: File paths, function/type signatures, existing conventions, and root-cause findings you already discovered so Codex does not have to re-search the repo from scratch.
- **`target_files`**: Explicit files to create or update.
- **`steps`** 写关键步骤和依赖顺序，避免用机械伪代码锁死实现。
- **`constraints`**: What *not* to touch (e.g., public API compatibility, forbidden dependencies, formatting rules).
- **`acceptance_criteria`**: Exact commands Codex must execute and pass (e.g., `pytest -q tests/test_auth.py`, `npm run typecheck`).

### 复杂设计与科研方案的只读预审

对新算法、奖励或损失函数、物理假设、核心重构和长实验设计，先用高推理档位派 `codex_execute`，传 `sandbox="read-only"`。在 `constraints` 中写明“对照真实代码，只报能推翻方案或结论的硬伤，给出证据和最小修正；跳过风格意见和支线补实验”。若外层已隔离的 Linux 宿主遇到嵌套 `bwrap` 的 `RTM_NEWADDR: Operation not permitted`，传 `sandbox="danger-full-access"` 和 `audit_only=true`（CLI 用 `exec -s danger-full-access --audit`）。此时禁写由提示词约束。

让 Codex 沿调用链找反例。若数学、物理和数据前提成立，只有现有耦合或边界风险挡住实现，仍须判 `BLOCK`，列出具体证据。优先给出保留核心意图的最小解耦或边界校验方案，避免给旧抽象叠补丁。核实修正后再发编码单。

实验代码的 `constraints` 可写“必填配置缺失、维度或单位不匹配、出现 NaN/Inf 时立即报错退出，禁止静默兜底。回执只报影响正确性或结论的风险”。

## 2. Iterative Review & Rework (`codex_resume`)

1. After `codex_execute` finishes, inspect both the report's `Git Workspace Snapshot` and the actual diff (`git -C <workdir> diff` or `read_file`).
2. Gemini 对照 `design_intent` 做削繁就简终审。检查旧抽象上的补丁分支、无人调用的兼容层、吞掉内部不变量错误的宽泛 `try/except`。保留外部 I/O、网络和用户输入边界的校验和明确报错。
3. 若有冗余、漏改或测试失败，用原任务打回，给出具体化简方向并复验。例如“删除客户端的第二层重试，保留网络超时上报，重跑重复提交测试”。
   - Call `codex_resume(target="<task_id>", instructions="...")` with line-level feedback.
   - `target` accepts either our `task_id` (recommended — auto-restores `workdir` and `sandbox`) or raw `codex_thread_id`.

## 3. Parallel Subtasks with Git Worktree Isolation (`codex_parallel`)

先用 `git rev-parse --verify HEAD` 确认基线提交，用 `git status --porcelain` 确认工作区干净。并行期间保持基线不变。批次的 `design_intent` 由各任务继承，子任务可用自己的非空值覆盖。

- **独立模块并行**。用 `codex_parallel` 传 `use_worktrees=true`，给每个模块划清文件边界。逐项验收后全部合入。
- **双路赛马**。对同一目标分别派创新化简和稳健基线，两路共用输入、验收命令和判定标准。没有干净的 `HEAD` 就不启动。两个子任务都必须显式设置 `isolate_worktree=true`。批次的 `use_worktrees=true` 只在条件允许时自动隔离，不能替代逐项强制隔离。任一路隔离失败立即报错，严禁回退到同一目录执行。

逐个核对返回的 `worktree_root` 和 `codex/<task_id>` 分支，在各自目录检查 `git status`、`git diff` 和测试结果。赛马**只合入胜出分支**，两路都不达标就都不合入。确认淘汰任务已停止，立即调用 `codex_task_status(task_id="<task_id>", cleanup_worktree=true, delete_branch=true)` 删除其 worktree 和分支。

对通过验收且获准合入的分支，在对应 worktree 提交已核对的改动，再在主工作区合并。

```bash
git -C <worktree_root> add -- <reviewed_files>
git -C <worktree_root> commit -m "feat: <subtask>"
git -C <main_workdir> merge --no-ff codex/<task_id> -m "Merge codex/<task_id>"
```

在主工作区跑完整集成测试，通过后用同一清理命令移除已合入的临时工作树和分支。

## 4. Direct CLI Usage (`codex-dispatch`)

Use `codex-dispatch` (in `~/.local/bin/codex-dispatch`) whenever MCP tools have not reloaded yet or when running a very long background job via `run_command`:

```bash
# Health check
codex-dispatch doctor

# Single structured execution
codex-dispatch exec -C /path/to/project \
  --title "Add LRU cache" \
  --goal "Implement thread-safe TTL LRU cache and unit tests" \
  --intent "Keep expiry and eviction in one cache so entries cannot diverge" \
  --file "src/cache.py" --file "tests/test_cache.py" \
  --step "Implement TTLCache with RLock and monotonic clock injection" \
  --step "Write pytest suite covering eviction, expiry, and concurrency" \
  --accept "pytest -q tests/test_cache.py exits 0"

# Resume a previous task with review feedback
codex-dispatch resume <task_id> "Handle maxsize <= 0 by raising ValueError and add a test."

# Parallel execution from a JSON batch file
codex-dispatch parallel -C /path/to/repo --spec /path/to/batch.json --intent "共用一份过期策略"

# List recent tasks or clean up a worktree
codex-dispatch status
codex-dispatch status <task_id> --cleanup-worktree --delete-branch
```

All run logs, prompts, raw Codex JSONL events, and result summaries are persisted under:
`~/.gemini/antigravity/plugin_data/codex-executor/runs/<task_id>/`
