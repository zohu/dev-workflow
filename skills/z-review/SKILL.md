---
name: z-review
description: 按 Standards（仓库规范与异味基线）与 Spec（需求规格一致）双轴分离审查自某基点以来的代码变更（自动触发可选技能）。当用户要求审查分支、PR、未提交改动或跨 ≥ 2 模块变更准备合入时自动启用；空 diff 或单行注释/文案微调直接跳过。
---

针对指定基点以来的代码变更执行**双轴分离审查**（Standards 轴与 Spec 轴各自独立核对、互不污染、绝不合并重排，防止一轴通过掩盖另一轴失败）。异味基线与双轴核对模板见 [`references/smell-baseline.md`](references/smell-baseline.md)。

## 启用与跳过标准

- **启用**：满足任一——① 用户要求审查某分支、PR、未提交改动或“review since `<ref>`”；② 改动跨越 ≥ 2 个模块或涉及高风险逻辑，准备合入前做独立复核。
- **跳过**：未产生任何代码 diff，或仅单行文案、注释、排版微调。

## 审查步骤

1. **锁定审查范围（区分已提交与未提交）**：
   - **分支 / PR / 提交审查（默认）**：同时固定基线 `<base>`（默认主干 `main`）与候选 `<head>`（默认当前分支 `HEAD` 或指定提交），核实 `git rev-parse --verify <base>`、`git rev-parse --verify <head>` 均可解析，使用 `git diff <base>...<head>`（对称三点 diff，读取 `<base>` 与 `<head>` 的 merge-base 到 `<head>` 提交快照，不受工作区影响）与 `git log <base>..<head> --oneline`。
   - **未提交改动审查（仅当用户明确要求审 WIP/工作区）**：分别检查三层——`git diff --cached`（暂存区，防止 `MM` 暂存与工作区抵消漏审）、`git diff`（未暂存工作区）与 `git ls-files --others --exclude-standard`（未跟踪文件），并在报告中保留所属层；如同时含相对 `<base>` 的已提交改动，额外附 `git diff <base>...HEAD`。
   - 基点无效或目标范围内全部层的 diff 与新增文件均为空时，立即报错停止，不空转审查。
2. **定位双轴信源**：
   - **Spec 轴**：按序查找——① 用户显式传入的规格/契约路径；② 对应 `.workflow/tasks/<slug>/spec.md` 与相关 `tasks/NN-*.md`；③ 本次任务的半页契约或提交说明。若确无规格来源，明确记录“无可用 Spec”并跳过 Spec 轴。
   - **Standards 轴**：扫描仓库规范文件（`AGENTS.md`、`docs/rules/`、`docs/agents/invariants.md`、`CONTRIBUTING.md`、`CODING_STANDARDS.md` 等），叠加 [`references/smell-baseline.md`](references/smell-baseline.md) 中的 Fowler 12 项异味基线。
     - **仓库规范优先**：文档化仓库标准覆盖默认异味基线；**跳过 Linter / 类型检查 / Hook / CI 已机检项**。
     - **区分硬违规与启发判断**：违反仓库规范可判硬问题；基线异味始终标注为启发式判断建议。
     - **永久文档三不写核查**：若 diff 新增或修改了 `docs/`、`AGENTS.md`、`CLAUDE.md` 等永久文档，凡属①复述代码已有事实、②可用类型/Linter/测试表达的约束、③任务规划或临时调研等时效性内容，一律判违规并要求删改、代码化或移入 `.workflow/`。
3. **按双轴分离执行审查**：
   - 按 [`references/smell-baseline.md`](references/smell-baseline.md) 分别基于完整 diff 命令、提交列表及各自对应信源独立完成 Standards 轴与 Spec 轴核对（不混传开发过程讨论，不交叉污染）。具体采用独立上下文、多审查者并行还是顺序分步执行，由当前执行环境（ADE）决定（顶层主会话可结合 `z-roles` 中的 `reviewer` 偏好引导独立分派）。
4. **双轴分列报告**：
   - 按 `## Standards` 与 `## Spec` 独立输出两份结果，保留逐文件/逐条规格引用，**不做跨轴合并或跨轴重排**。
   - 结尾用一行总结每轴发现总数及各轴最严重项（若有）。
5. **收敛与固化纪律**：
   - 审查与返修最多 **2 轮**；2 轮后仅阻止“无法运行完成”或“会破坏数据”的问题。
   - 反复出现的审查问题优先固化为回归测试、代码检查或 Hook 拦截，不靠追加文字禁令打补丁（衔接 `z-verify`）。

**完成标准**：已核验基点与非空 diff、完成 Standards 与 Spec 双轴独立审查（缺失 Spec 时显式说明）、分列呈现且未跨轴混排、给出每轴计数与最重项。
