# dev-workflow 验证手册

## 1. 按影响范围验证

按 `z-verify` 核对下表适用的定向命令，直接复用前序验收或任务卡已标注通过的结果（之后无新改动且 `sync` 无冲突/交叉变更时不重跑）。纯文案、注释或非逻辑文档改动只静态核对 diff，跳过代码测试。

- 定向筛选命令模板：`python3 -B -m unittest discover -s tests -p "test_<suite>.py" -k "<关键词>" -v`

| 改动范围 | 定向命令 | 说明 |
| --- | --- | --- |
| `skills/z-git/scripts/workflow.py` | `python3 -B -m unittest discover -s tests -p "test_workflow.py" -v` | 分支、工作树、合入与清理 |
| 候选校验、子模块、同步后证据有效性 | `python3 -B -m unittest discover -s tests -p "test_candidate.py" -v` | 固定基线与候选提交 |
| `skills/z-init/scripts/bootstrap.py`、初始化模板、受管 Hooks | `python3 -B -m unittest discover -s tests -p "test_bootstrap.py" -v` | 新项目、既有项目升级与 Hook 行为 |
| `skills/z-task/scripts/taskctl.py` | `python3 -B -m unittest discover -s tests -p "test_taskctl.py" -v` | 任务依赖与状态流转 |
| 技能文档、仓库文档、模板、Hooks、`mise.toml`、TOML 解析、CLI 依赖与字节码设置 | `python3 -B -m unittest discover -s tests -p "test_repo_rules.py" -v` | 文档与仓库规则。只改技能说明时跑这一组 |
| 合并、删分支、清理或路径隔离逻辑 | `python3 -B -m unittest discover -s tests -p "test_invariants.py" -v` | 包含 post-merge 清理、跨工作树共享任务与 finish 的联动 |

- 改测试跑对应套件。增删或重命名套件时同步上表并跑 `test_repo_rules.py` 核对映射。
- 共享代码（含 `tests/helpers.py`）按调用方扩展。高危改动同时核对[不变量清单](invariants.md)。
- 改动 pre-commit 的 TOML 校验时加跑 `test_workflow.py` 中的 `-k toml` 用例。改动仓库规则测试、`mise.toml` 或 TOML 解析时，若 `/usr/bin/python3` 为 3.9 或 3.10，用它复跑 `test_repo_rules.py`。
- 改动工作流配置、Hook 或 CLI 运行环境时加做下节健康检查。

**全量回归**仅在用户明确要求时本地执行（日常开发、合并与提 PR 不默认跑）。入口为 `sh scripts/verify-all.sh` 或 `MISE_TRUSTED_CONFIG_PATHS="$PWD" mise run verify`。

## 2. 启动与健康检查（Launch & Doctor）

- 本仓库为纯技能 + Python 标准库 CLI 仓库，无常驻服务；受管 `mise.toml` 遵循标准 **TOML 1.0**（与 Python `tomllib` 对齐）。
- 首次克隆本仓后需先启用一次受管 Hook：`git config core.hooksPath .githooks`。
- 最小健康检查：
  ```bash
  python3 -B skills/z-git/scripts/workflow.py doctor --strict --repo . --json
  find skills -name "__pycache__" -o -name "*.pyc"
  ```
- 就绪信号：`doctor --strict` 退出码 `0` 且 `"ok": true`，且 `skills/` 下无任何 `__pycache__` 或 `.pyc` 残留。

## 3. 驱动与取证（Drive & Evidence）

- 所有测试夹具在 `<repo>/.workflow/runtime/tests-tmp/` 下创建隔离临时 Git 仓库（其隔离 worktree 位于各临时仓库自身的 `.workflow/worktrees/` 内），绝不触碰仓库外目录或 `~/`。
- 记录选取范围、命令、退出码与用例数。执行健康检查时附上 `doctor` 摘要和字节码检查结果。

## 4. 清理边界（Cleanup）

- 测试结束后自动清理由本次用例创建的 `.workflow/runtime/tests-tmp/*` 目录；需要手动清理时执行：
  ```bash
  python3 -B skills/z-git/scripts/workflow.py cleanup --repo .
  ```
- 严禁触碰仓库外目录、已跟踪文件、`.git/`、`.agents/`、`.githooks/`、`.workflow/worktrees/` 与 `.env*`。

## 5. 已知未覆盖边界

- 真实 GitHub 远端 PR 创建与远端分支保护 API 依赖本机 `gh` 登录态与外部仓库，单测通过本地 bare remote 与 mock 环境覆盖协议行为，真实远端 PR 流程需在目标仓库实测。
