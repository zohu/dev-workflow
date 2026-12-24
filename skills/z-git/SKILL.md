---
name: z-git
description: 基于主干的短命分支迭代、最终交付与自动清理流程。在三类分支触发：(1) 仍在默认主干开始代码迭代前切出短命分支；(2) 迭代完成后同步主干、净化代码并按项目 main_policy 走本地合并或 PR；(3) 合入 main 后校验并自动清理旧分支、项目内受管 worktree、临时产物与超阈值缓存。
---

先读取 `<repo>/.agents/workflow.json`（缺失时提示运行 `z-init` 初始化，或暂按默认 `local` + `squash` + `auto` + `.workflow/worktrees` + `threshold` 执行）。所有确定性 Git 与清理动作统一通过 `python3 -B` 调用 [`scripts/workflow.py`](scripts/workflow.py)（绝不向技能目录写 `__pycache__`）；规则细节与语言白名单见 [`references/policies-and-cleanup.md`](references/policies-and-cleanup.md)。

## 1. 起手（离开默认主干）

不在默认主干（`main`）直接开发改动。工作区与并发隔离策略优先尊重当前执行环境（ADE）：

1. 若 ADE 已为本次会话分配特性分支或独立 worktree，直接在其中开发，其工作区生命周期交由 ADE 管理，不重复另建 worktree。
2. 若仍在默认主干（`main`）起步，运行 `python3 -B <skill_dir>/scripts/workflow.py start <type>/<slug>`（如 `feat/login`、`fix/cache-leak`）切出短命特性分支；仅当主工作区有未提交现场且环境未提供隔离时，`auto` 模式会按需在 `<repo>/.workflow/worktrees/<slug>` 创建项目内受管 `worktree`（硬禁止逃逸到 `~/` 或仓库外）。
3. 迭代过程产生的日志、临时库、截图等临时文件统一写入 `<repo>/.workflow/runtime/`，任务过程态写入 `<repo>/.workflow/tasks/`，本地缓存写入 `<repo>/.workflow/cache/`（`.workflow/` 整目录不跟随 Git）。

**完成标准**：位于从最新主干切出的短命特性分支或隔离工作区，未污染 `main` 且无文件逃逸到仓库外。

## 2. 合并前同步与验收

准备合入主干或提 PR 前执行：

1. 运行 `python3 -B <skill_dir>/scripts/workflow.py sync`，将特性分支线性变基到最新主干，提前消化冲突。
2. 运行 `python3 -B <skill_dir>/scripts/workflow.py check`，核验工作区干净、基线最新、`mise.toml` 单任务 ≤ 2 行且 `git diff` 无冲突标记、`.env` 或 `.workflow/` 误提交。
3. 按 `z-verify` 复用已有验收结果：**验收卡或前序验收已标注测试通过，且之后无新代码改动、`sync` 无冲突或交叉变更时，合并与提 PR 直接复用结果、不再重跑测试**；纯文案/注释/非逻辑文档只静态核对 diff、不跑代码测试；确需补测时仅跑新增或交叉影响面的定向测试，**默认禁止在合并或提 PR 前跑全量测试（除非用户明确要求）**。需锁定固定提交与子模块时，可用 `workflow.py verify-candidate --base <完整基线SHA> --sha <完整候选SHA> --json`（额外未改子模块逐一传 `--require-submodule <路径>`）。

**完成标准**：`workflow.py check` 绿灯，且最新合态已完成最小范围验证或静态核对（未越界跑全量）。

## 3. 按 `main_policy` 收口并自动清理

禁止使用 `git clean -fdx` 或未经核验的 `git branch -D`。

- **`main_policy = "local"`（不保护 `main`）**：
  - 运行 `python3 -B <skill_dir>/scripts/workflow.py finish --message "<简洁提交说明>"`（单提交分支可省略 `--message`）。
  - 脚本原子完成：线性合并到 `main`（默认 `squash`，可配 `rebase-ff`）→ 校验树内容完整合入 → 移除项目内受管 `worktree` 与旧分支（绝不触碰 ADE 管理的外部 worktree）→ 按白名单清理 `.workflow/runtime/`、已完结 `.workflow/tasks/<slug>/`、测试/打包产物与超阈值缓存 → 报告释放体积。
- **`main_policy = "pr"`（保护 `main`）**：
  - 推送分支并开/更新 PR：`python3 -B <skill_dir>/scripts/workflow.py pr --title "<标题>" --body "<按参考手册第 6 节填写：Summary 最小视图 + Before/After Evidence + Door/Blast Radius>"`（若分支已推送后经 `sync` 变基，确认远端无协作者新提交后追加 `--force-with-lease` 安全更新）。
  - PR 在远端合入 `main` 后，运行 `python3 -B <skill_dir>/scripts/workflow.py finish`：脚本核验当前提交已合入远端主干后同步本地 `main`，并自动移除 `worktree`、旧分支与配置产物。
- 单独巡检或手动释放缓存时运行 `python3 -B <skill_dir>/scripts/workflow.py doctor [--strict]` 或 `cleanup [--clean-cache] [--prune-branches] [--dry-run]`。

**完成标准**：停留在干净 `main` 上、已合入分支与 `worktree` 已删除、`.workflow/runtime/` 与配置产物已按白名单清理并回报结果。
