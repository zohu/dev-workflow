# dev-workflow 验证手册

## 1. 改动路径 -> 必跑门禁

| 改动范围 | 必跑命令 | 说明 |
| --- | --- | --- |
| `skills/z-git/**` | `python3 -B -m unittest discover -s tests -p "test_workflow.py" -v` | 分支/项目内 worktree、local/pr 模式、`mise.toml` 规则与清理全链路 |
| `z-git verify-candidate` | `python3 -B -m unittest discover -s tests -p "test_candidate.py" -v` | 固定候选、切片串行合入与实际子模块 checkout 核验 |
| `hosts/t3/z-team/**` | `python3 -B -m unittest discover -s tests -p "test_team*.py" -v` | T3 顶层身份、成员隔离、角色选模、授权及失败重试；总门禁同时使用可用的系统 Python 3.9/3.10 |
| `skills/z-init/**` | `python3 -B -m unittest discover -s tests -p "test_bootstrap.py" -v` | 幂等初始化、`mise.toml`/`.workflow/`/`docs/` 骨架、常驻 Rule 补齐、逃逸拒绝与 Git Hook 拦截 |
| `skills/z-task/**` | `python3 -B -m unittest discover -s tests -p "test_taskctl.py" -v` | Spec 与垂直切片任务图（DAG）校验、环检测、Frontier 计算与状态机流转 |
| 技能文档 / 模板 / Hooks / `mise.toml` / 依赖边界 | `python3 -B -m unittest discover -s tests -p "test_repo_rules.py" -v` | 可执行仓库规范守卫（短技能行数、薄壳 `AGENTS.md`、`mise.toml ≤ 2 行`、纯标准库、Hook 一致性） |
| 合并/删分支/清理/路径隔离核心逻辑 | `python3 -B -m unittest discover -s tests -p "test_invariants.py" -v` | 状态机、零逃逸与安全清理不变量测试 |
| 任意改动（合并前总门禁） | `sh scripts/verify-all.sh`（或 `MISE_TRUSTED_CONFIG_PATHS="$PWD" mise run verify`） | 全量测试 + Python 3.9/3.10 回退规则（若存在）+ 严格模式健康核验 + 零字节码检查 |

## 2. 启动与健康检查（Launch & Doctor）

- 本仓库为纯技能 + Python 标准库 CLI 仓库，无常驻服务；受管 `mise.toml` 遵循标准 **TOML 1.0**（与 Python `tomllib` 对齐）。
- 首次克隆本仓后需先启用一次受管 Hook：`git config core.hooksPath .githooks`。
- 最小健康检查：
  ```bash
  python3 -B skills/z-git/scripts/workflow.py doctor --strict --repo . --json
  find skills hosts/t3 -name "__pycache__" -o -name "*.pyc"
  ```
- 就绪信号：`doctor --strict` 退出码 `0` 且 `"ok": true`，且 `skills/` 与 `hosts/t3/` 下无任何 `__pycache__` 或 `.pyc` 残留。

## 3. 驱动与取证（Drive & Evidence）

- 所有测试夹具在 `<repo>/.workflow/runtime/tests-tmp/` 下创建隔离临时 Git 仓库（其隔离 worktree 位于各临时仓库自身的 `.workflow/worktrees/` 内），绝不触碰仓库外目录或 `~/`。
- 取证记录：保留测试命令、退出码、通过用例数、`workflow.py doctor` 输出摘要与 `find skills hosts/t3 -name "__pycache__"` 结果。

## 4. 清理边界（Cleanup）

- 测试结束后自动清理由本次用例创建的 `.workflow/runtime/tests-tmp/*` 目录；需要手动清理时执行：
  ```bash
  python3 -B skills/z-git/scripts/workflow.py cleanup --repo .
  ```
- 严禁触碰仓库外目录、已跟踪文件、`.git/`、`.agents/`、`.githooks/`、`.workflow/worktrees/` 与 `.env*`。

## 5. 已知未覆盖边界

- 真实 GitHub 远端 PR 创建与远端分支保护 API 依赖本机 `gh` 登录态与外部仓库，单测通过本地 bare remote 与 mock 环境覆盖协议行为，真实远端 PR 流程需在目标仓库实测。
