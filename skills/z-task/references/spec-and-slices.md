# 任务 Spec 与垂直切片规范（自包含参考手册）

> 本文档为 `z-task` 的按需细则（日常不常驻上下文）。遵循“代码化优先”原则：所有结构校验、DAG 无环检查与状态流转由 [`../scripts/taskctl.py`](../scripts/taskctl.py) 强制执行，本文仅沉淀判断性方法论与文档模板。

## 1. 阶段 1 · 自包含追问与领域对齐

当需求存在歧义、隐含假设或架构分叉时，在写 Spec 前完成结构化澄清：

1. **先自查事实，再问决策**：代码结构、现有接口、依赖版本、表结构由 Agent 直接读代码核实，**不向用户提问**；仅就业务目标、取舍优先级、异常处理、权限/成本边界与不可逆决策提问。
2. **沿决策树逐枝收敛**：每轮聚焦 1–3 个最决定后续走向的分叉点，给出第一性原理推荐选项及理由；某个方向未收口前不提前假设下游细节。
3. **领域词汇与 ADR 懒创建**：
   - 仅当澄清中真正出现易混淆的核心概念（同一业务对象出现多义词或同义词漂移）时，懒创建/补充 `docs/GLOSSARY.md`（若仓库根目录已有 `GLOSSARY.md` 则原地维护）。
   - 仅当锁定一项**难以撤回的架构/数据/协议决策**时，懒创建 `docs/adr/NNNN-<slug>.md`（背景、决策、备选与放弃理由、后果）；绝不为了凑文档数提前建空 ADR。
   - 后续 Spec、任务卡、测试命名与代码符号统一沿用术语表词汇；若新需求推翻既有 ADR，必须显式标注冲突并重新立项 ADR。
4. **高不确定性先原型**：若状态机流转、核心算法边界或 UI 交互无法仅靠文字达成共识，先在 `.workflow/runtime/prototypes/<name>/`（或临时原型分支）做最小可运行原型验证，只将验证出的**关键状态机/Schema/接口形状**提炼进 Spec，原型代码本身不直接混入生产提交。

## 2. Spec 文档规范（`.workflow/tasks/<slug>/spec.md`）

Spec 与任务卡属于**单次交付的临时执行态**，统一存放于主仓 `.workflow/tasks/<slug>/`（不进 Git、不放进 `docs/`）。`taskctl.py` 会通过主工作树自动锚定到同一目录，使跨会话、隔离 worktree 与多 Agent 协作共享同一真理源且不污染 Git 提交历史；任务完结后，仅把有长期价值的设计/实现/运维结论沉淀进 `docs/` 对应永久文档或 `docs/adr/`，过程文件随 `.workflow/tasks/<slug>/` 清理。

### 必填章节与写作要求

```markdown
# Spec: <简洁明确的功能名称>

- **Slug:** <feature-slug>
- **Status:** draft
- **Owner:** <可选>

## Problem Statement

从用户/调用方视角描述当前痛点与要解决的本质问题（不以技术实现替代问题定义）。

## Solution

从外部可观测行为描述目标方案：谁在什么场景下做什么、得到什么结果、失败时如何反馈。

## Implementation Decisions

记录已拍板的技术与架构决定（模块职责边界、对外接口/CLI/API 契约、Schema/状态变更、关键交互规则）。
- **禁止**写易迅速过时的具体文件行号或大段实现代码。
- **例外**：若原型或讨论锁定了比文字更精确的契约（状态机迁移表、核心类型/Schema 形状、协议格式），可内联精简后的关键片段。

## Invariants & Test Seams

- **Invariants:** 列出 3–5 条任意合法输入下必须恒成立的核心约束；若命中状态机、并发锁、幂等重试、资金账务、原子切换、解析器或 unsafe，显式标注需衔接 `z-inv` 维护 `docs/agents/invariants.md`。
- **Test Seams:** 明确测试切入的最高行为接缝（优先复用既有接缝，接缝越少越好，理想为 1 个；只验证外部行为与不变量，不绑定内部私有实现细节）。

## Acceptance Criteria

- [ ] <可直接运行的验证命令（对齐 docs/agents/verify.md / mise.toml）与期望退出码/现象>
- [ ] <关键异常路径与边界反例的可验证结果>

## Out of Scope

- 明确本次不做、不扩、不顺手重构的范围，防止实施期范围蔓延。
```

### Spec 状态机

- `draft` → `ready`（通过 `taskctl.py ready-spec <slug>` 强校验并经用户确认）→ `in-progress`（首张任务卡开工）→ `completed`（通过 `taskctl.py complete-spec <slug>` 校验全部任务卡 `done` 且总验收勾选；后续由 `workflow.py finish`/`cleanup` 自动清理，或运行 `taskctl.py clean <slug>` 立即清理）。

## 3. 阶段 2 · 垂直切片拆分规范（`.workflow/tasks/<slug>/tasks/NN-<slice>.md`）

每张任务卡独立一文件，从 `01` 起按依赖拓扑编号，严禁把多张任务卡混写进单个大清单文件。

### 默认规则：Tracer Bullet 垂直切片（`Slice Type: vertical`）

- **竖切不横切**：每张卡切穿所有必要层（Schema/模型 → 核心逻辑 → 入口/CLI/UI → 自动化测试），交付一条窄但完整的端到端可运行路径，而非“卡片 1 建全部表、卡片 2 写全部 Service、卡片 3 写全部测试”。
- **独立可验证**：单张卡完成后即可独立跑通测试或演示，不依赖后续卡片才能编译通过。
- **单会话适配**：粒度控制在单次干净上下文窗口内能完成开发、自测与独立验收。
- **前置简化先行**：若需小幅重构为后续切片铺路，拆为独立前置卡（`Slice Type: prefactor`）放在依赖图最前端。

### 例外规则：大范围机械重构用 Expand–Contract

当某项机械改造（重命名核心字段、切换全局接口类型）波及面极广、无法单切片绿灯落地时，不硬套垂直切片，改拆三阶段依赖边：
1. `Slice Type: expand`：新增新形态并与旧形态共存，CI 全绿。
2. `Slice Type: migrate`（可按模块/目录拆多张可并行卡，`Blocked by` 指向 `expand`）：分批迁移调用方，每批保持全绿。
3. `Slice Type: contract`（`Blocked by` 指向全部 `migrate` 卡）：确认无旧调用残留后删除旧形态。

### 任务卡标准格式

```markdown
# 01: <简短动词+结果标题>

- **ID:** 01
- **Status:** ready
- **Slice Type:** vertical
- **Blocked by:** none

## What to Build

从外部可观测行为描述本切片交付的能力与边界（避免易过时的内部行号清单）。

## Acceptance Criteria

- [ ] <本切片独立可执行的测试/门禁命令与预期结果>
- [ ] <边界或失败路径验收项>
```

## 4. 阶段 3 · Frontier 执行、并行协作与上下文卫生

1. **先算 Frontier 再开工**：始终以 `taskctl.py frontier <slug> --json` 的结果为准，禁止人工肉眼扫目录估算依赖，禁止在 Spec 仍为 `draft` 或前置任务未 `done` 时强行开工。
2. **稀疏上下文指针**：派发执行者或切新会话实施某张切片时，**只传递路径指针**（`.workflow/tasks/<slug>/spec.md`、`.workflow/tasks/<slug>/tasks/NN-<slice>.md`、`docs/agents/verify.md`、前置提交 SHA），不把整份 Spec 复制粘贴进提示词。
3. **自包含多切片并行协议（不依赖外部技能）**：
   - **准入条件**：同一 Frontier 上存在 ≥ 2 张无依赖关系的 `ready` 卡片，且每张卡片的**预期写入文件范围互斥**（包含生成文件与测试夹具）；开始前确保主工作区干净并停留在默认主干（`main`）。
   - **隔离工作区与派工**：从同一干净主干 SHA 为每张并行切片执行 `workflow.py start <type>/<slice> --mode worktree`，在项目内 `.workflow/worktrees/<slice>` 建立独立 worktree（由 `z-git` 管理，绝不逃逸出 `.workflow/`）；各切片执行者在各自 worktree 中运行 `taskctl.py claim <slug> <id>`（自动加锁读写主仓共享的 `.workflow/tasks/<slug>/`，不进 Git 提交、不产生合并冲突），在全新干净上下文中独立开发、运行受影响门禁并提交代码到对应特性分支；临时日志或探索笔记统一放各自 worktree 内或 `.workflow/runtime/<slice>/`。
   - **顺序验收与合入**：按顺序对每片执行 `workflow.py sync → check`，在同步后的完整 SHA 运行门禁并按 `z-verify` 独立验收（有缺陷时在该分支修复并复验），验证通过后勾选验收项并运行 `taskctl.py done <slug> <id>`。由 `z-git` 按 `main_policy` 执行本地合入或 PR 交付与清理（未完结的任务目录受清理保护，不会被中途误删）。只有该片进入主干后，下游才从主干领取它解锁的卡片。
   - **可选宿主派工**：宿主支持派工时，可将开发或独立验收分给不同执行者。宿主隔离 checkout 中产生的提交先纳入上述受管分支，再锁定实际验收 SHA。
4. **阶段边界换窗决策**：
   - 阶段 1（澄清 + Spec）→ 阶段 2（拆切片）：保留同一连续会话（需要原始讨论作为一手信源）。
   - 阶段 2 落盘后 → 阶段 3（逐卡实施）：每张任务卡天然自包含，优先开干净会话或隔离 worktree 执行，避免在单卡实施中途压缩上下文导致决策失真。
   - 若执行中发现临时探索笔记、压测日志或原型产物，统一写入 `.workflow/runtime/`，严禁逃逸出仓库或污染 Git。
5. **跨会话 Handoff 最小模板（换窗或长会话变噪时使用）**：
   - **当前目标**：一句话写清当前 Spec/切片目标与完成判定。
   - **已验证决策**：列出已拍板且不可回退的约束、边界与放弃的备选。
   - **关键指针**：`.workflow/tasks/<slug>/spec.md`、当前任务卡路径、当前分支/worktree 与最新 commit SHA。
   - **已运行证据与未验证项**：最近一次门禁命令/结果及尚未跑的检查。
   - **下一可执行动作**：新会话接手后立刻执行的第一条命令或任务。
6. **流程内可选专项技能衔接（按各自启用/跳过标准自动触发）**：
   - 阶段 1 遇陌生外部库/API/规范 → `z-research`；涉及跨调用方核心接口或重构深化 → `z-design`。
   - 阶段 3 规则/边界密集切片 → `z-tdd`；Rust 项目（`Cargo.toml` / `*.rs`）→ `z-rust`；遇疑难故障或性能退化 → `z-debug`；合入前双轴独立审查 → `z-review`。
