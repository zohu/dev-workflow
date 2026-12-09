# dev-workflow

> 仅记录自动化检查无法捕捉的仓库事实与指针；通用开发规范由全局技能提供，不在此重复。

## 项目入口

- 工作流配置（`main_policy` / 清理白名单）：`.agents/workflow.json`
- 工具链与项目脚本：`mise.toml`（单任务 ≤ 2 行，长脚本放 `scripts/`；部署资源放 `deploy/`）
- 永久文档索引（设计/实现/运维）：`docs/README.md`、`docs/rules/`
- 冷启动验证手册：`docs/agents/verify.md` · 高危域不变量：`docs/agents/invariants.md`
- 本地易失工作流目录（临时产物/任务过程态/缓存/隔离 worktree）：`.workflow/`（不进 Git，禁止逃逸到技能目录或用户根目录）

## 仓库约定

- 迭代开工与收口按 `z-git` 执行；改动前后按 `z-verify` 锁契约并执行 `docs/agents/verify.md`。
- 代码化优先：可机检的规范、架构边界与约束优先落入类型、Schema、Linter、测试或 CI；`AGENTS.md` 与 `docs/rules/` 仅保留自动化检查无法捕捉的决策依据、业务意图与极薄入口指针。
- 失败固化为门禁：反复出现的失败模式或评审问题，转化为回归测试、代码检查或 Hook 拦截，不以追加文档禁令打补丁。
