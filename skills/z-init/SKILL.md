---
name: z-init
description: 新项目初始化或已有复杂项目接入个人开发工作流：区分空仓一键初始化与已有项目“净场提交→非结构化文本审计与盲法消融→接入工作流资产”三步走，配置 main 保护、Git Hooks、.agents/workflow.json、.workflow/、docs/、含常驻 Rule 的薄壳 AGENTS.md 与 docs/agents/verify.md。
disable-model-invocation: true
---

本技能仅在初始化新项目、将已有仓库纳入工作流或升级已接入仓库配置/Hook 时手动调用。先判断仓库形态，按对应分支执行：

- **路径 A · 新项目 / 空仓库**（无既有业务代码与历史文档/规则）：直接执行下方步骤 1–4。
- **路径 B · 首次接入已有项目**（含既有代码、文档、`AGENTS.md`/`CLAUDE.md`、项目规则或技能，且尚未完成接入）：先读取 [`references/existing-repo-onboarding.md`](references/existing-repo-onboarding.md) 完成 **三步走前置整理**（① 本地脏改动先提交干净 → ② 审计并代码化非结构化文本 + 盲法消融裁撤冗余文档并提交 → ③ 再执行下方步骤 1–4 写入工作流资产），防止历史噪音污染工作流。
- **路径 C · 已接入项目升级 / 巡检**（已存在有效 `.agents/workflow.json` 与受管 `.githooks/`，且用户未要求重审历史文档）：运行步骤 2，跳过路径 B 的消融。升级时若手册缺失、默认全量或映射过时，按步骤 3 更新。最后执行步骤 4。

## 核心接入步骤（路径 A 直接执行；路径 B 在步骤 ①② 完成后执行）

1. **确认核心开关**（未明确时仅问 1 个问题）：
   - `main_policy`：本仓库 `main` 是否需要保护？
     - `pr`（保护 `main`：禁直提与直推，必须走 PR 合入后收尾）
     - `local`（不保护 `main`：短命分支/worktree 开发，通过 `z-git` 本地线性合入并自动清理）
   - 其余默认：`merge_strategy=squash`、`workspace_mode=auto`、`worktree_root=.workflow/worktrees`、`cleanup.cache.mode=threshold`（2048 MB）。
2. **运行幂等初始化脚本**：
   ```bash
   python3 -B <skill_dir>/scripts/bootstrap.py <repo_path> --main-policy <local|pr>
   ```
   - 空白目录需建仓库时追加 `--init-git`。
   - 脚本自动探测技术栈（Go/Rust/Node/Python/Swift）并幂等落盘：
     - `mise.toml`（工具链与 ≤ 2 行任务骨架；项目长脚本统一放 `scripts/`，部署资源放 `deploy/`）
     - `.agents/workflow.json`（策略与清理白名单；硬禁止 `worktree_root` 逃逸出 `.workflow/`）
     - `.githooks/{pre-commit,pre-push,post-merge}`（含 `mise.toml` ≤ 2 行提交拦截）与 `.gitignore`（忽略 `.workflow/`）
     - `.workflow/{runtime,tasks,cache,worktrees}/`（项目内唯一本地易失工作流目录，不进 Git）
     - `docs/README.md` 与 `docs/rules/README.md`（仅存代码与测试无法表达的决策/外部/运维事实与暂无法机检红线，跟随 Git；严守永久文档三不写）
     - 薄壳 `AGENTS.md`（≤ 20 行；已有 `AGENTS.md` 时自动检查并幂等补入“代码化优先”与“失败固化为门禁”两条常驻 Rule）
3. **补齐项目事实清单**：
   - 按 `z-verify` 分支 C 生成或更新项目验证手册，建立模块、下游与检查命令的映射并试跑。脚本生成的 `mise run check` 仅汇总识别出的测试任务。核实项目实际使用的测试框架和覆盖范围后，单列全量入口。
   - 若项目包含状态机、并发锁、重试幂等、资金账务、原子切换、解析器或 `unsafe`，同步衔接 `z-inv` 建立 `docs/agents/invariants.md`。
4. **健康核验**：
   - 运行 `python3 -B <z-git>/scripts/workflow.py doctor --strict --repo <repo_path>`，确认 `ok: true`（`mise.toml`、Hook、配置、项目内 `worktree_root`、`.gitignore`、`docs/`、非空 `verify.md` 全部就绪）。

**完成标准**：首次接入已有项目已完成前置净场、目录归位与消融整理、`mise.toml` 与 `.githooks` 已启用（未静默覆盖自定义 Hook）、`.workflow/` 与 `docs/` 骨架就绪、`AGENTS.md` 含两条常驻 Rule 且仅留不可机检内容、项目验证手册经试跑核实、`workflow.py doctor --strict` 绿灯。
