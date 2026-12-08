# dev-workflow 高危域不变量清单

## 改动路径 -> 必跑校验

| 路径 | 风险类型 | 核心不变量 | 校验命令 |
| --- | --- | --- | --- |
| `skills/z-git/scripts/workflow.py`（合并与删分支） | 分支/worktree 状态机 | 1. 未合入分支绝不被删除（`squash` 必须树 diff 为空、`rebase-ff` 必须为祖先且不含 merge commit、`pr` 必须远端祖先/树匹配或 `gh` 精确匹配当前 `headRefOid` 且 `mergeCommit` 已落入 `remote/default_branch`；`pr` 模式 `--dry-run` 零引用改动且不采信已知过期缓存）<br>2. `finish` 与 `cleanup` 从默认分支受信任配置（原地特性分支时按固定提交 OID）读取策略与清理命令；合入前预检 worktree 锁状态、已初始化或非空子模块目录、非白名单 gitignored 文件（支持目录型模式与 Node 工作树 `node_modules/` 回收）与主工作树当前分支，并存 worktree 时将共享 `.workflow/runtime/` 纳入整棵保护子树<br>3. `local` 模式删远端分支前核验远端 tip 属于已合入提交祖先并用 `--force-with-lease` 原子删除；`pr` 仅复用同仓 `OPEN` 同 base/head PR（排除 fork）并应用 `--title`/`--body` | `python3 -B -m unittest discover -s tests -p "test_invariants.py" -v` |
| `workflow.py verify-candidate` | 候选版本核验 | 验收前后签出同一完整 SHA，基线是其祖先，工作区及变更或显式需要的子模块签出正确且干净。核验只读，版本变化后重新取证。 | `python3 -B -m unittest discover -s tests -p "test_candidate.py" -v` |
| `skills/z-git/scripts/workflow.py`（工作树与路径隔离） | 路径逃逸与越界写入 | 1. `worktree_root` 必须为 `.workflow/` 内相对路径（排除 `runtime`/`cache`，大小写不敏感硬拒 `~/`、绝对路径、`..`、符号链接及 `.workflow/` 外任意路径）<br>2. `finish` 在合并与清理前先核验待回收工作树位于项目内受管 `worktree_root`，绝不删除遗留外部工作树<br>3. `check` 使用 `-z` NUL 分隔阻断 `.workflow/` 与候选树中现存 `.env*`（允许纯删除历史误提交），以字节模式并固定 diff 前缀扫描冲突标记兼容非 UTF-8 与 `diff.noprefix=true`；`doctor` 按当前 worktree 校验 Hook、`default_branch` 与 `mise.toml`<br>4. 运行脚本与单测后 `skills/` 下零 `__pycache__` / `.pyc` 残留 | `python3 -B -m unittest discover -s tests -p "test_invariants.py" -v` |
| `skills/z-git/scripts/workflow.py`（清理引擎） | 递归文件删除与路径解析 | 1. 两个 CLI 与 Hook 共用一致的配置 Schema（拒绝 `null`/非有限数/非法 Git 分支名/类型错误）；跨目标按字面目录项去重（不混淆符号链接与目标）<br>2. 绝不删除 `.git`/`.agents`/`.githooks`/`.env*`、bare `.workflow`、`.workflow/worktrees`、任意活动工作树、Git submodule（`160000` gitlink）/嵌套 Git 仓库与 `cleanup.protected`（字面与规范路径双核验、大小写不敏感）<br>3. `git ls-files` 失败即停删（fail-closed），绝不删除任何已跟踪文件；`--dry-run` 零文件改动且统计准确 | `python3 -B -m unittest discover -s tests -p "test_invariants.py" -v` |
| `skills/z-init/templates/hooks/*` | Git 提交/推送防线 | 1. `pre-commit` 拦截非普通文件（symlink / `160000` gitlink）、非法 TOML 1.0（含非 ASCII 空白）或超 2 行任务的暂存 `mise.toml`<br>2. `.agents/workflow.json` 存在但解析、字段类型或 `default_branch` 引用语法非法时 `pre-commit`/`pre-push` 均在首提交与分支例外前 fail-closed 中止，绝不静默降级放行受保护主干<br>3. `post-merge` 永不阻断合并，存在其他活跃 worktree 时不整清共享 `.workflow/runtime/`，枚举已合入分支使用完整 `%(refname)` 与 `refs/heads/<default_branch>` | `python3 -B -m unittest discover -s tests -p "test_bootstrap.py" -v` |
| `skills/z-init/scripts/bootstrap.py` | 幂等落盘与配置升级 | 1. 全量预校验（配置类型 Schema、symlink 边界、非 `.githooks` 的 `core.hooksPath`、活跃 `.git/hooks/*` 与模板钩子、基于官方发布 SHA-256 清单核验未改受管 Hook 可升级且本地改过的受管 Hook 被阻断、`.git/config.lock` 与写入权限）通过后才落盘；新目录在同级短暂存目录原子初始化并恢复 umask 权限后移入，任何失败回滚暂存与新建父目录<br>2. 重复执行严格幂等，老项目已有 `.agents/verify.md`（同步体现于 `next_steps`）或非空 `docs/rules/` 时不生成死指针/死链，多栈 `mise.toml` 的 `check` 串联真实测试任务而非假绿占位 | `python3 -B -m unittest discover -s tests -p "test_bootstrap.py" -v` |
| `skills/z-task/scripts/taskctl.py` | 任务 DAG 与状态机 | 1. 所有路径严格限制在 `<repo>/docs/specs/<slug>/`，拒绝非法 slug、`..` 与 symlink 逃逸；变更操作按 Spec 加进程排他锁串行执行，取锁失败 fail-closed 中止写入<br>2. 严格拒绝重复 ID、自环、DAG 环依赖与悬空 `Blocked by` 引用；`draft` Spec 下 `frontier` 不暴露可执行卡片；非空围栏与缩进代码块计入章节实质内容<br>3. 前置依赖未全部 `done` 时禁止 `claim`/`done`；下游已激活时禁止 `reopen`/`block`；同时识别无序与有序验收复选框，存在未勾选验收项时禁止 `done`/`complete-spec` | `python3 -B -m unittest discover -s tests -p "test_taskctl.py" -v` |

## 反例处理约定

1. 从失败种子或最小操作序列定位破坏哪条不变量，先修根因再固化为显式回归测试。
2. 禁止放宽安全断言（例如放宽受保护路径、跳过已跟踪校验、放行仓库外 `worktree_root` 或直接改用 `git clean -fdx` / 盲目 `branch -D`）。
3. 新增任何破坏性清理、路径解析或分支删除路径前，必须先补充对应的反例拦截测试并做红灯敏感度验证。
