# 派工协议

## 选角色与模型

设计用 `ui_designer`。方案评审用 `plan_reviewer`，优先不同家族；候选验收用 `reviewer`。按每项工作选择够用的最低开发档：沿既有范例局部修改用 `dev_l1`，已定接口的跨组件联调用 `dev_l2`，并发、一致性或复杂根因定位用 `dev_l3`。

本线程首次派工读取宿主的 `orchestrator_capabilities`，将结构化 JSON 传入下面命令的标准输入。角色的默认与备选目标由[模型清单](../config/models.json)维护。

```sh
python3 -B "$skill_dir/scripts/resolve_team.py" models --roles "$role"
```

用户限定目标时，从首次解析起用 `--approved-target ROLE PROVIDER_ID MODEL_ID [OPTIONS_JSON]` 限制选择。重派时用同格式的 `--failed-target` 标记本任务失败的目标，并明确给出获准备选。仅某档失败时传完整选项；整个模型不可用时才省略选项。难度变化时重新定级，同角色升档用 `--escalate-role`。目录不完整时按返回的 `requiredSearches` 和宿主能力补查，用 `--extra-capabilities` 追加结果。只采用退出码 0、`ok: true` 的目标；无可用授权目标时报告阻塞。

## 发出任务与交接

- 在每份简报中写入 `[z-team:member role=<角色>]` 和“独立执行，禁止再次派工，需要协作时回报顶层”。给出目标、验收方法、输入 SHA、归属文件及可用资源。只评审时指定只读范围。
- 按宿主规则使用原生子代理或 `delegate_task`。跨 provider、指定不同设置或需独立 checkout 时用后者并传解析出的 target；独立写入使用宿主提供的 worktree。结果按宿主回执的 `next` 收取。
- 同一 checkout 同时仅一名写者。确认上游提交可见，分开生成文件、端口及设备。换人时先确认旧写者已停止，再核对提交、暂存和未提交内容。T3 管理成员 checkout；成员交回提交，由顶层纳入对应的项目受管分支。
- 优先在线程交回结果。项目临时产物写入已核实位于项目根内的 `.workflow/runtime/z-team/<thread>/<task>/`。简报给出该任务独享的绝对目录，按需将临时文件、缓存、日志和截图定向到此。无所属项目时可用系统临时目录。
- 每轮评审使用新的只读上下文。方案评审接收业务目标、草案及验收条件；代码评审接收基线、候选及适用门禁，分别回报已验项、可复现缺陷、未验证项。反馈或资源不足时保留原结论，按 `z-verify` 的两轮上限收敛。
