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
- **`context`**: File paths, function/type signatures, existing conventions, and root-cause findings you already discovered so Codex does not have to re-search the repo from scratch.
- **`target_files`**: Explicit files to create or update.
- **`steps`**: Concrete implementation steps in execution order.
- **`constraints`**: What *not* to touch (e.g., public API compatibility, forbidden dependencies, formatting rules).
- **`acceptance_criteria`**: Exact commands Codex must execute and pass (e.g., `pytest -q tests/test_auth.py`, `npm run typecheck`).

### 复杂设计与科研方案的只读预审

对新算法、奖励或损失函数、物理假设、核心重构和长实验设计，先用高推理档位派 `codex_execute`，传 `sandbox="read-only"`。在 `constraints` 中写明“对照真实代码，只报能推翻方案或结论的硬伤，给出证据和最小修正；跳过风格意见和支线补实验”。若外层已隔离的 Linux 宿主遇到嵌套 `bwrap` 的 `RTM_NEWADDR: Operation not permitted`，传 `sandbox="danger-full-access"` 和 `audit_only=true`（CLI 用 `exec -s danger-full-access --audit`）。此时禁写由提示词约束。

核对并修正硬伤后再发编码单。实验代码的 `constraints` 可写“必填配置缺失、维度或单位不匹配、出现 NaN/Inf 时立即报错退出，禁止静默兜底；回执只报影响正确性或结论的风险”。

## 2. Iterative Review & Rework (`codex_resume`)

1. After `codex_execute` finishes, inspect both the report's `Git Workspace Snapshot` and the actual diff (`git -C <workdir> diff` or `read_file`).
2. If any test failed, edge case was missed, or unintended file was modified:
   - Call `codex_resume(target="<task_id>", instructions="...")` with line-level feedback.
   - `target` accepts either our `task_id` (recommended — auto-restores `workdir` and `sandbox`) or raw `codex_thread_id`.

## 3. Parallel Subtasks with Git Worktree Isolation (`codex_parallel`)

When a feature decomposes into **2+ independent modules** inside a Git repository that has at least one commit (`HEAD`):

1. Ensure the working tree has a clean baseline commit (if brand new repo, have a quick initial scaffold committed first so `HEAD` exists).
2. Call `codex_parallel(workdir=..., tasks=[...], use_worktrees=True)`.
   - Each worker runs in `~/.gemini/antigravity/plugin_data/codex-executor/worktrees/<task_id>` on branch `codex/<task_id>`.
   - Ask each worker in `steps` or `constraints` **not** to touch files outside its assigned module so branches merge cleanly.
3. **Inspect & Integrate**:
   - Review each worker's changes: `git -C <worktree_root> status` / `git -C <worktree_root> diff`.
   - Commit inside each worktree (or have Codex commit on its `codex/<task_id>` branch as its final step!), then merge into the main workspace branch:
     ```bash
     git -C <worktree_root> add -A && git -C <worktree_root> commit -m "feat: <subtask>"
     git -C <main_workdir> merge --no-ff codex/<task_id> -m "Merge codex/<task_id>"
     ```
   - Run full integration tests in `<main_workdir>`.
   - Clean up the temporary worktree and branch via `codex_task_status(task_id="<task_id>", cleanup_worktree=True, delete_branch=True)`.

## 4. Direct CLI Usage (`codex-dispatch`)

Use `codex-dispatch` (in `~/.local/bin/codex-dispatch`) whenever MCP tools have not reloaded yet or when running a very long background job via `run_command`:

```bash
# Health check
codex-dispatch doctor

# Single structured execution
codex-dispatch exec -C /path/to/project \
  --title "Add LRU cache" \
  --goal "Implement thread-safe TTL LRU cache and unit tests" \
  --file "src/cache.py" --file "tests/test_cache.py" \
  --step "Implement TTLCache with RLock and monotonic clock injection" \
  --step "Write pytest suite covering eviction, expiry, and concurrency" \
  --accept "pytest -q tests/test_cache.py exits 0"

# Resume a previous task with review feedback
codex-dispatch resume <task_id> "Handle maxsize <= 0 by raising ValueError and add a test."

# Parallel execution from a JSON batch file
codex-dispatch parallel -C /path/to/repo --spec /path/to/batch.json

# List recent tasks or clean up a worktree
codex-dispatch status
codex-dispatch status <task_id> --cleanup-worktree --delete-branch
```

All run logs, prompts, raw Codex JSONL events, and result summaries are persisted under:
`~/.gemini/antigravity/plugin_data/codex-executor/runs/<task_id>/`
