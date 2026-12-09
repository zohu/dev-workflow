# dev-workflow

个人自研软件开发工作流技能仓，采用 **短技能（≤ 50 行）+ 项目薄壳（`.agents/` + `docs/`）+ 机械硬护栏（`.githooks/` + 确定性 Python CLI + 可执行规则测试）+ 项目自包含运行态（`.workflow/`）** 的四层架构。

## 技能组成（11 项通用技能与 1 项 T3 专用流程）

### 核心流程技能（5 项）

| 目录 | 技能名 | 触发方式 | 职责 |
| --- | --- | --- | --- |
| `skills/z-git` | `z-git` | 自动触发 | 主干短命分支/项目内 worktree 迭代、`local`/`pr` 双模式合并（含 PR 正文规范）、`mise.toml` 门禁检查与自动清理磁盘 |
| `skills/z-init` | `z-init` | 手动触发（`/z-init`，日常 0 上下文开销） | 新项目一键初始化、已有复杂项目三步走接入与已接入项目升级（含 `mise.toml`/Hook/常驻 Rule） |
| `skills/z-task` | `z-task` | 按条件自动触发，也可手动 `/z-task` | 分阶段交付、跨会话续做或交接，多个交付结果需协调，或关键业务取舍影响多处验收时，先澄清并确认 Spec，再拆任务卡；单会话可直接验收的单目标默认跳过。[启用与跳过标准](skills/z-task/SKILL.md#启用与跳过标准) |
| `skills/z-verify` | `z-verify` | 自动触发 | 单会话半页契约、真实取证与独立验收、生成 `docs/agents/verify.md`、将重复失败固化为门禁 |
| `skills/z-inv` | `z-inv` | 自动触发 | 高危逻辑可执行不变量校验与 `docs/agents/invariants.md` |

### 可选专项工程技能（6 项 · 自动触发）

每项均内置明确的**启用与跳过标准**，仅命中条件时按需加载（≤ 50 行），无外部全局技能依赖：

| 目录 | 技能名 | 启用标准（何时触发） | 跳过标准（何时不触发） |
| --- | --- | --- | --- |
| `skills/z-debug` | `z-debug` | 用户要求诊断/debug，或根因不明的异常、偶现故障、回归 Bug 与性能退化 | 报错行明确、1 分钟可定位的单点小修 |
| `skills/z-review` | `z-review` | 审查分支/PR/某基点以来的变更，或跨 ≥ 2 模块变更合入前双轴（Standards + Spec）复核 | 空 diff 或单行注释/文案微调 |
| `skills/z-design` | `z-design` | 设计/重构跨调用方核心接口、测试被迫 mock 内部实现、改一处牵动多文件或架构深化评估 | 单文件私有实现、一次性脚本或稳定接口下的纯行为微调 |
| `skills/z-research` | `z-research` | 涉及陌生三方库/API/协议规范且仓库代码无法回答，或用户要求一手信源调研落盘 | 仓库内代码/文档可直接查明的事实或基础语法 |
| `skills/z-tdd` | `z-tdd` | 用户要求 TDD/先写测试，或规则与边界密集的核心行为逻辑需接缝优先红绿推进 | 一次性探索原型、纯文档/配置/样式修改或尚无稳定接缝的胶水代码 |
| `skills/z-rust` | `z-rust` | 仓库含 `Cargo.toml` 且改动涉及 `*.rs` 代码编写/重构/审查，或处理 Rust 所有权/借用/生命周期/错误/性能/测试 | 非 Rust 项目，或不涉及 `*.rs` 逻辑的纯文档与配置微调 |

## 固定目录约定

```text
<project>/
├── AGENTS.md                   # 进 git：极薄入口指针 + 两条常驻 Rule（≤ 20 行）
├── mise.toml                   # 进 git：统一工具链版本 + 简短命令入口（每个 task ≤ 2 行，硬门禁机检）
├── scripts/                    # 进 git：项目运维 / 测试 / 自动化脚本（超过 2 行的 mise 任务均放此处；不含工作流脚本）
├── deploy/                     # 进 git：全部部署相关资源（Dockerfile / compose / k8s / Helm / systemd 等）
├── .githooks/                  # 进 git：pre-commit（含 mise.toml 门禁）/ pre-push / post-merge
├── .agents/workflow.json       # 进 git：策略与清理白名单（硬禁止 worktree 逃逸出 .workflow/）
├── docs/                       # 进 git：仅存项目永久文档（设计书、实现说明、运维/验证手册与不可机检红线；不放临时任务文档）
│   ├── README.md               # 文档与项目目录约定总索引
│   ├── rules/                  # 自动化检查无法捕捉的项目规范与红线
│   ├── agents/                 # verify.md / invariants.md
│   ├── research/               # 需长期留存的一手技术/架构调研报告（按需创建；一次性探索放 .workflow/runtime/research/）
│   ├── adr/                    # 架构决策记录（按需懒创建）
│   └── <领域>/<功能>.md         # 按领域按需组织的永久设计/实现/运维文档
└── .workflow/                  # 不进 git（整目录入 .gitignore）：唯一本地易失工作流根
    ├── runtime/                # 临时日志、截图、探索笔记、测试沙盒（每次 finish 必清）
    ├── tasks/<slug>/           # 中大型/跨会话任务过程态（spec.md + tasks/NN-*.md；跨 worktree 共享；完结后自动清理）
    ├── cache/                  # 本地缓存（按 threshold / --clean-cache 清理）
    └── worktrees/              # 隔离 worktree（仅 finish 证明合入后移除）
```

## 项目初始化与接入（区分两类场景）

### 场景 A：新项目 / 空仓库（一键初始化）

方式一（脱离 Agent，终端直接执行）：
```bash
# 不保护 main（个人/高频迭代：本地短命分支或项目内 worktree，线性合入后自动清理）
python3 -B skills/z-init/scripts/bootstrap.py /path/to/repo --main-policy local --init-git

# 保护 main（协作/强审计：本地禁直提与直推，强制走 PR 合入后自动清理）
python3 -B skills/z-init/scripts/bootstrap.py /path/to/repo --main-policy pr --init-git
```

方式二（在 Agent 中显式调用 `z-init` 技能）：除执行上述脚本（自动检查并补齐 `AGENTS.md` 两条常驻 Rule）外，还会衔接 `z-verify` 扫描真实构建入口生成并试跑 `docs/agents/verify.md`。

> **空仓首提交提示**：新初始化仓库尚无 `HEAD` 提交，需先完成首次提交（`git add -A && git commit -m "chore: bootstrap dev-workflow"`）再运行 `workflow.py start`；若为 `main_policy=pr`，还需首次推送默认主干一次（`ALLOW_MAIN_PUSH=1 git push -u origin main`）。

### 场景 B：已有复杂项目（三步走接入）

对已有代码、多份文档或历史 `AGENTS.md`/技能的仓库，显式调用 `z-init` 并按 [`skills/z-init/references/existing-repo-onboarding.md`](skills/z-init/references/existing-repo-onboarding.md) 执行三步走：
1. **净场提交**：先将本地未提交改动整理提交，固定干净基线。
2. **前置审计与盲法消融**：盘点所有面向智能体的非结构化文本，把可机检规则迁入 CI/Linter/类型/测试，经 A/B/C 盲法消融裁撤冗余文档并提交。
3. **接入工作流资产**：执行 `bootstrap.py`（自动补齐 `AGENTS.md` 两条常驻 Rule 与 `.agents/`、`.githooks/`、`.workflow/`、`docs/`）、生成并试跑 `docs/agents/verify.md`、运行 `workflow.py doctor` 确认绿灯。

## 安装与启用

将 [skills](skills) 下需要的技能目录复制或链接到目标 Agent 的技能目录。每个入口为 `<技能名>/SKILL.md`。项目初始化使用 `z-init`，日常开发按各技能的触发条件执行。

### T3 专用团队流程

`z-team` 在通用技能目录之外。把 [hosts/t3/z-team](hosts/t3/z-team) 作为独立目录保留在本机，例如 `~/.local/share/dev-workflow/t3/z-team`。从旧版升级时，先移除各 Agent 通用技能目录中旧的 `z-team` 安装及自动部署项。

在 T3 使用的宿主指令中配置以下入口，将路径替换为实际安装位置：

> 用户点名 `z-team`，或任务涉及 UI/UX 设计或改稿、独立评审、核心改动的协作或独立验收时，只有用户顶层会话同时具有非空 `T3CODE_THREAD_ID` 和可调用的 `t3_thread_read` 才进入团队流程。受委派成员直接完成原任务。用该 ID 读取本线程（limit=1、runLimit=1、maxCharsPerItem=1），将结构化结果送入 `python3 -B ~/.local/share/dev-workflow/t3/z-team/scripts/resolve_team.py coordinator --entrypoint`。仅在退出成功且 `isCoordinator` 为 true 时读取返回的 `entrypoint`；其他情况沿用当前工作流。

## 本地验证

首次 `git clone` 本仓后，先启用本地托管 Hook（Git 克隆不携带 `core.hooksPath`），再运行总门禁：

```bash
git config core.hooksPath .githooks
MISE_TRUSTED_CONFIG_PATHS="$PWD" mise run verify
```
