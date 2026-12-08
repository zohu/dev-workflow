# dev-workflow 文档索引

> 全部设计文档、开发规范、任务规格与 Agent 工程清单统一存放在 `docs/`（跟随 Git）；易失运行态、缓存与隔离 worktree 统一收口到 `.workflow/`（不跟随 Git）。

## 项目目录约定

- `mise.toml`：统一工具链版本与简短任务入口（单任务严禁超过 2 行，由 `pre-commit` 与 `workflow.py check/doctor` 自动拦截）
- `scripts/`：除工作流技能脚本外的项目运维、测试与自动化脚本（超 2 行的 `mise` 任务均放此处）
- `deploy/`：全部部署相关资源（按需创建，不放散落根目录部署文件）

## `docs/` 目录结构

- [`rules/`](rules/README.md)：本仓库自动化检查无法捕捉的设计红线
- `agents/`：
  - [冷启动验证手册](agents/verify.md)
  - [高危域不变量清单](agents/invariants.md)
- `specs/`：中大型/跨会话任务 Spec 与垂直切片任务卡（`docs/specs/<slug>/spec.md` 与 `tasks/`）
- `research/`：需随 Git 长期留存的一手技术/架构调研报告（按需创建；一次性探索放 `.workflow/runtime/research/`）
- `adr/`：架构决策记录（按需创建）
- `<领域>/<功能>.md`：按领域划分的设计说明（按需创建）

## 技能总览与替换安装

- 通用技能、T3 专用流程的目录与启用方式见[安装与启用](../README.md#安装与启用)。
