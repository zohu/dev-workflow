---
name: z-task
description: 需要把规格、依赖或进度落盘到工作流任务态（.workflow/tasks/）来推进任务时自动启用：已约定分阶段交付、跨会话续做或交接；至少两个可分别验收的交付结果需要协调；或关键业务取舍会改变多处验收。单会话可直接验收的单一目标默认跳过。也可显式调用 /z-task。
---

本技能为**自包含多阶段任务工作流**（不依赖任何外部全局技能），按需加载详细模板与切片细则：[`references/spec-and-slices.md`](references/spec-and-slices.md)。所有确定性骨架、校验与 DAG 状态操作统一通过 `python3 -B <skill_dir>/scripts/taskctl.py` 执行。

## 启用与跳过标准

- **启用**：任一项成立即可；用户显式调用 `/z-task` 时也进入流程。
  - 已约定分阶段交付、跨会话续做或交接，需要留下决策、进度和下一步。
  - 至少两个结果可分别验收，且需要协调前置依赖、共享接口、上线顺序或已确定的分工。
  - 业务行为有多种合理选择，且取舍会改变多处验收标准（如历史数据迁移与客户端展示各要验什么），需要先澄清并留下共同依据。
- **跳过**：没有上述信号，且当前会话能用一组明确检查验收一个目标。文件数、模块数、工时或风险单独出现均不足以触发；高风险单点改动按需走 `z-inv` 和 `z-verify`。只差一个答案即可界定的任务，先澄清再判断。

自动启用时，用一句话指出命中的具体事实，从澄清需求开始。规格明确并确认后再拆卡；已有规格或任务卡时从当前阶段续做。

## 阶段 1 · 需求澄清、领域对齐与 Spec 固化

1. **先查代码与领域事实**：若仓库存在 `docs/GLOSSARY.md`（或根 `GLOSSARY.md`）与 `docs/adr/`，先读取并沿用既有术语与决策；发现冲突必须显式指出。
2. **结构化追问消歧义**（需求未清时）：逐分支追问业务目标、边界、异常路径与不可逆取舍，能从代码查明的事实自行查明、不问用户；关键术语或架构取舍落定时，按需懒创建/更新 `docs/GLOSSARY.md` 或 `docs/adr/NNNN-<slug>.md`。
3. **验证高不确定性设计**（可选）：状态模型或交互难以纸上拍板时，在 `.workflow/runtime/` 或独立原型分支做最小一次性验证，将验证出的状态机/Schema 决策提炼进 Spec。
4. **生成并锁定 Spec**：
   - 运行 `python3 -B <skill_dir>/scripts/taskctl.py init <slug> --title "<标题>"` 在主仓 `.workflow/tasks/<slug>/` 创建 `spec.md` 与 `tasks/`（不进 Git、跨 worktree 共享；`docs/` 严守三不写，仅存代码与测试无法表达的永久决策与运维事实）。
   - 按 [`references/spec-and-slices.md`](references/spec-and-slices.md) 写清问题、方案、行为决策（不写易过时文件路径和实现片段）、高危不变量（命中高危域衔接 `z-inv`）、最高测试接缝、验收标准（衔接 `docs/agents/verify.md`）与 `Out of Scope`。
   - 运行 `taskctl.py ready-spec <slug>` 机检必填章节与验收项，经用户确认后锁定。

## 阶段 2 · 垂直切片拆分与依赖图固化

按**最小必要原则**拆卡。只有拆分能让结果分别验收、降低复杂度、明确依赖或隔离风险时才拆。紧密耦合、共享大量上下文或必须一起验收的工作放在同一张卡里。禁止为凑任务数量或创造并发机会拆卡。

1. 按 **Tracer Bullet 垂直切片** 拆任务（每卡切穿端到端最小可验证行为；大范围机械重构例外采用 **Expand–Contract** 三阶段）。每张任务卡只写明**交付结果、验收条件和直接前置依赖**（无依赖明确写 `none`），不写死派工、代理或工作区。
2. 先以编号清单向用户展示每张卡的标题、`Blocked by` 与端到端交付行为，确认粒度与依赖边无误后再落盘。
3. 逐卡运行 `taskctl.py add-task <slug> <slice-slug> --title "..." [--blocked-by 01,02] [--slice-type vertical]` 写入 `.workflow/tasks/<slug>/tasks/NN-<slice>.md`，并运行 `taskctl.py validate <slug> --strict` 确认无环依赖、无悬空引用。

## 阶段 3 · 按 Frontier 推进、验收与收口

1. 运行 `python3 -B <skill_dir>/scripts/taskctl.py frontier <slug> --json` 获取当前无阻塞可执行前沿。
2. **按依赖推进（执行方式交由 ADE）**：
   - 前置任务的必要产出可用后，该卡即可开始。串行或并行、派工及分支/worktree 安排由执行环境（ADE）决定。已有多张互不依赖且写入范围不重叠的就绪卡时，顶层主会话可按 `z-roles` 评估并发收益。
   - 执行中通过 `taskctl.py claim <slug> <id>` 认领，完成后核验验收项并 `taskctl.py done <slug> <id>`（进程锁串行读写主仓共享的 `.workflow/tasks/<slug>/`，不进 Git 提交）；各任务卡均已标注测试通过标 `done` 且之后无新代码改动、`sync` 无冲突或交叉变更时，经 `z-git` 合入或提 PR 直接复用已有验收结果、不再重跑（仅对后续改动、交叉变更或未覆盖跨卡联动按 `z-verify` 补跑最小定向检查）。
3. **阶段边界上下文卫生**：保持阶段 1→2 在同一上下文完成；阶段 3 每张切片可直接读 `.workflow/tasks/<slug>/spec.md` + 对应任务卡按需在干净上下文中启动，避免长会话中途过早压缩。
4. 全部任务卡 `done` 且总验收通过后，仅当本次产出了**代码与测试无法表达的不可逆决策（Why）、外部边界或运维变更**时才沉淀进 `docs/`（严禁复述代码实现或把任务规划搬进 `docs/`）；运行 `taskctl.py complete-spec <slug>` 完结 Spec，后续由 `workflow.py finish`/`cleanup` 自动清理（或显式运行 `taskctl.py clean <slug>` 立即清理）。

**完成标准**：临时任务态仅存于 `.workflow/tasks/<slug>/`（未污染 `docs/` 与 Git）、`taskctl.py validate <slug> --strict` 绿灯、所有切片均通过验收并标 `done`、有长期价值的结论已沉淀进 `docs/`、Spec 已完结并可自动清理。
