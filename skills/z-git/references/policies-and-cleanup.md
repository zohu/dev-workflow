# 分支策略、PR 流程与磁盘清理参考

## 1. `.agents/workflow.json` 字段说明

```json
{
  "schema_version": 1,
  "default_branch": "main",
  "main_policy": "local",
  "merge_strategy": "squash",
  "workspace_mode": "auto",
  "worktree_root": ".workflow/worktrees",
  "remote": "origin",
  "cleanup": {
    "always": [".workflow/runtime", "coverage", ".pytest_cache", "dist", "build"],
    "cache": {
      "mode": "threshold",
      "threshold_mb": 2048,
      "targets": [".workflow/cache", "target"]
    },
    "custom_commands": [],
    "protected": [".env", ".env.*"]
  }
}
```

| 字段 | 可选值 | 含义 |
| --- | --- | --- |
| `main_policy` | `local` / `pr` | `local` 允许通过 `workflow.py finish` 本地合入 `main`；`pr` 禁止本地合入和直推 `main`，强制经 PR 合并后收尾 |
| `merge_strategy` | `squash` / `rebase-ff` | 均保持 `main` 严格线性历史，无分叉气泡。默认 `squash`（1 迭代 = 1 提交） |
| `workspace_mode` | `auto` / `branch` / `worktree` | `auto` 在主工作区干净时原地切分支，主工作区有未提交改动或已处于其他分支工作态时按需在项目内隔离 `worktree` |
| `worktree_root` | `.workflow/` 内相对路径（默认 `.workflow/worktrees`） | 隔离 worktree 根目录，**硬禁止**逃逸到 `.workflow/` 外（拒 `~/`、绝对路径、`..`、符号链接、`.workflow/runtime`、`.workflow/cache`、`.workflow/tasks` 及非 `.workflow/` 路径，且大小写不敏感校验） |
| `cleanup.cache.mode` | `threshold` / `always` / `manual` | `threshold` 在重型缓存总占用达到 `threshold_mb` 时自动清理；`always` 每次合入必清；`manual` 仅显式 `--clean-cache` 时清 |

## 2. 目录边界（项目自包含，零外部逃逸）

- `.workflow/`（整目录写入 `.gitignore`，不进 Git）：全项目唯一的本地易失工作流根目录：
  - `.workflow/runtime/`：临时日志、截图、测试夹具（每次 `finish` 与 `post-merge` 自动清空内容，保留空目录）
  - `.workflow/tasks/`：多切片任务过程态（`<slug>/spec.md` 与 `tasks/`；未完结任务受硬保护，仅严格验通 `Status: completed` 后在 `finish`/`cleanup` 或 `taskctl.py clean` 中清理）
  - `.workflow/cache/`：本地工具/测试缓存（按 `cleanup.cache.mode` 或 `--clean-cache` 清空内容，保留空目录）
  - `.workflow/worktrees/`：项目内隔离工作树（受清理引擎硬保护，仅由 `workflow.py finish` 证明合入后移除）
- `docs/`（跟随 Git）：项目永久文档根目录，仅存放代码与测试无法表达的 Why 决策、外部/运维事实、`verify.md` 与暂无法机检的极简红线（`docs/README.md`、`docs/rules/`、`docs/agents/`、`docs/adr/`），严禁复述代码实现或落盘时效性任务文档。
- `mise.toml`（跟随 Git）：统一遵循标准 **TOML 1.0**（与 Python `tomllib` 及 3.9/3.10 回退解析器严格对齐，单任务 ≤ 2 行）。
- 技能脚本统一以 `python3 -B` 运行且内置 `sys.dont_write_bytecode = True`，杜绝向技能目录写入 `__pycache__`。

## 3. 保护模式切换

项目随时可修改 `.agents/workflow.json` 中的 `main_policy`：
- 从 `local` 改为 `pr`：已安装的 `.githooks/pre-commit` 与 `.githooks/pre-push` 立即生效，阻断直接提交和直推 `main`，`workflow.py finish` 自动转为远端合入校验模式。
- 首次初始化提交或极端应急时，可显式设置 `ALLOW_MAIN_COMMIT=1` 或 `ALLOW_MAIN_PUSH=1` 临时放行单次命令。

## 4. 各语言默认清理白名单（由 `z-init` 自动探测）

| 技术栈 | `cleanup.always`（每次收尾必清） | `cleanup.cache.targets`（按阈值） | `custom_commands` |
| --- | --- | --- | --- |
| Go (`go.mod`) | `.workflow/runtime`, `coverage`, `coverage.out`, `bin` | `.workflow/cache` | — |
| Rust (`Cargo.toml`) | `.workflow/runtime`, `coverage`, `*.profraw` | `.workflow/cache`, `target` | — |
| Node / TS (`package.json`) | `.workflow/runtime`, `coverage`, `dist`, `build`, `.next`, `.nuxt`, `.vite`, `.turbo`, `playwright-report`, `test-results` | `.workflow/cache`, `.cache` | — |
| Python (`pyproject.toml` / `setup.py` / `requirements.txt`) | `.workflow/runtime`, `coverage`, `htmlcov`, `.coverage`, `.pytest_cache`, `.mypy_cache`, `.ruff_cache`, `dist`, `build` | `.workflow/cache` | — |
| Swift (`Package.swift`) | `.workflow/runtime` | `.workflow/cache`, `.build` | — |

## 5. 清理与删分支安全不变量

1. **绝不删除未合入代码**：`squash` 合并后必须核验 `git diff <branch> <default_branch>` 为空；`rebase-ff` 必须核验祖先关系；`pr` 模式必须核验远端主干包含提交、`gh pr` 状态为 `MERGED` 或显式确认。
2. **绝不删除受保护、工作树、未完结任务或已跟踪文件**：清理引擎与 `post-merge` 均采用 fail-closed 索引校验（`git ls-files` 失败即停删）、拒绝穿越符号链接父目录并对字面路径与真实规范路径同时做大小写不敏感核验；硬编码排除 `.git`、`.agents`、`.githooks`、`AGENTS.md`、`CLAUDE.md`、`.env`、`.env.*`、bare `.workflow`、`.workflow/worktrees`、未完结 `.workflow/tasks`、任意已登记活动工作树与 `cleanup.protected`，并跳过全部已跟踪文件。
3. **绝不越界删除或回收外部工作树**：`worktree_root` 必须严格位于 `<repo>/.workflow/` 内（且不与 `runtime`/`cache`/`tasks` 重叠）；`workflow.py finish` 在任何合并或清理前先校验待回收 worktree 属于项目内受管 `worktree_root`，拒绝触碰遗留的外部工作树。
4. **worktree 优先回收**：删除已合入的隔离 worktree 时，其内部的独立 `target/`、`node_modules/`（已识别 Node 项目自动放行）与配置允许的构建产物随目录一次性释放，不影响主工作树的依赖缓存；非白名单 gitignored 本地文件会阻断移除以防误删。

## 6. 高质量 PR 正文规范（`pr` 模式）

调用 `workflow.py pr` 创建或更新 PR 时，**必须**通过 `--body` 传入精炼正文（跳过客套、沿用 `docs/GLOSSARY.md` 领域词汇、砍掉与 diff 重复的文件流水账）：

```bash
python3 -B <skill_dir>/scripts/workflow.py pr \
  --title "<简洁标题>" \
  --body "$(cat <<'EOF'
## Summary

<最小视图：用最能说清本次改动的一种形式——伪代码/状态 diff、调用树、组件树、浅层目录 diff 或 Mermaid 交互图>

- **Why & Decisions:** <根因、外部行为变更、审代码看不出的架构取舍及放弃备选；如沉淀了永久设计文档/ADR 请附上路径>

## Evidence

- **Before:** <旧现象 / 复现红灯测试 / 变更前截图>
- **After:** <同步后最新提交上实跑的门禁命令、退出码与转绿输出 / 变更后截图>
- **Unverified:** <受环境限制未验证的范围；若无则写 none>

## Merge Danger

**Door:** <two-way | one-way>
<two-way 说明可直接 revert；one-way 说明不可逆原因及回滚/降级预案>

**Blast Radius:** <isolated | module | cross-module | public-api | data-schema>
<潜在波及范围、兼容性或回归风险>
EOF
)"
```

### 最小视图选型准则（只选 1–2 种最清楚的，避免堆砌）

- **算法 / 状态流转**：精简伪代码或 `diff` 块展示条件与状态迁移变化。
- **运行时调用链 / 组件结构**：缩进调用树或组件树（可用 `+` / `-` diff 标出新增与移除节点）。
- **跨模块重排 / 多方交互**：浅层目录树 diff（仅列职责变化）或 Mermaid `sequenceDiagram` / `flowchart`。
- **实证优先级**：涉及 UI 优先附 Before/After 截图；逻辑与脚本改动必须给出可复现的 Before/After 命令与结果。
