# dev-workflow 开发规范

> 本仓库所有可机检规范（短技能行数上限、薄壳 `AGENTS.md` 及常驻 Rule、脚本纯 Python 标准库零第三方依赖、`sys.dont_write_bytecode` 与零 `__pycache__`、Hook 与模板逐字节一致、无旧路径残留）均由可执行守卫测试 [`tests/test_repo_rules.py`](../../tests/test_repo_rules.py) 自动强制，不在此复述。

## 自动化无法捕捉的设计红线

1. **禁止放宽安全断言**：新增破坏性清理、路径解析或分支删除逻辑前，必须先补充对应反例测试并完成红灯敏感度验证（注入破坏确认立刻变红再撤回）。
2. **不劫持语言全局缓存**：项目初始化与清理只管理 `.workflow/` 与项目目录内产物，不改写或清空用户级包管理器全局缓存（如 `~/.cargo`、`~/go/pkg`、`~/.npm`、`GOCACHE`）。
