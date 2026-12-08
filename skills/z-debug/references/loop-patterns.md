# 诊断闭环构造参考（`z-debug`）

> 按需加载，所有临时复现脚本、抓取数据与压测日志统一存放于 `<repo>/.workflow/runtime/diag/`（不进 Git，收尾清理）。

## 1. 构造红灯闭环的 10 种手段（按成本与信号强度排序）

1. **失败自动化测试**：在能触达真实故障路径的接缝（单元 / 集成 / E2E）写最小失败用例。
2. **HTTP / curl 脚本**：针对运行中的本地开发服务构造精确请求并断言状态码或响应体字段。
3. **CLI 夹具比对**：向命令行工具喂入固定夹具，与已知正确输出做 diff。
4. **无头浏览器脚本**：驱动 UI 交互并断言 DOM、控制台错误或网络请求失败。
5. **真实轨迹回放**：将脱敏后的真实请求、消息体或事件日志落盘到 `.workflow/runtime/diag/`，独立回放触发路径。
6. **一次性最小测试桩（Harness）**：仅拉起故障相关子系统与受控替身，用单次函数调用直击路径。
7. **属性 / 模糊循环**：针对“偶发算错/输出异常”，用固定种子跑 1000 组随机输入捕获首个反例并缩例。
8. **自动化二分（`git bisect run`）**：当故障出现在两个已知提交/版本之间，封装“构建 + 断言”脚本交由 `git bisect run` 自动定位首个引入提交。
9. **差分对照循环**：将同一输入同时送入旧版本/新版本（或两套配置），对比输出差异。
10. **人工协同循环（最后兜底）**：仅当必须由人点击原生 GUI 或外部控制台时，使用下方模板驱动人工操作并把结果回传给 Agent。

## 2. 闭环打磨清单

拿到初步复现后，将其当产品打磨：
- **提速**：跳过无关初始化、复用构建缓存、缩小测试过滤范围，压到数秒内。
- **锐化信号**：精确断言用户的目标症状，拒绝仅断言“未崩溃”。
- **消除抖动**：固定时钟、随机种子、临时目录与外部网络依赖。
- **非确定性故障放大量级**：不要满足于 1% 偶现；通过循环 100×、并发竞争、加压或收窄时序窗口将复现率抬升到 ≥ 50% 再进入假设验证。

## 3. 人工协同循环最小模板（仅无法自动化 GUI/外部控制台时的兜底例外）

将脚本放入 `.workflow/runtime/diag/hitl-loop.sh`（严禁写到仓库根目录或系统临时目录）。退出码严格区分三态：`0`=已恢复（green）、`1`=已复现且有非空脱敏记录（red）、`2`=未取得有效观测（无输入/EOF/无效 verdict/缺少观测记录，绝不与 `red` 混淆）：

```sh
#!/bin/sh
set -u
OUT_DIR=".workflow/runtime/diag"
CAPTURE="$OUT_DIR/capture.txt"
VERDICT_FILE="$OUT_DIR/verdict.txt"
write_verdict() {
  if ! (printf 'verdict=%s\n' "$1" > "$VERDICT_FILE") 2>/dev/null; then
    printf '无法写入观测状态文件 %s。\n' "$VERDICT_FILE" >&2
    exit 2
  fi
}
if ! mkdir -p "$OUT_DIR" 2>/dev/null || ! rm -f "$CAPTURE" 2>/dev/null; then
  printf '无法准备观测目录 %s。\n' "$OUT_DIR" >&2
  exit 2
fi
printf '1) 请在目标环境执行复现步骤，将脱敏输出或日志写入 %s\n' "$CAPTURE"
printf '2) 完成后输入 red(已复现) / green(已恢复) 并回车: '
if ! IFS= read -r verdict; then
  write_verdict unobserved
  printf '未读取到人工输入（EOF），无有效观测。\n' >&2
  exit 2
fi
case "$verdict" in
  green)
    write_verdict green
    exit 0
    ;;
  red)
    if [ ! -s "$CAPTURE" ]; then
      write_verdict unobserved
      printf '缺少非空观测记录 %s，不能判定为已复现。\n' "$CAPTURE" >&2
      exit 2
    fi
    write_verdict red
    exit 1
    ;;
  *)
    write_verdict unobserved
    printf '无效结论 %s（仅接受 red 或 green）。\n' "$verdict" >&2
    exit 2
    ;;
esac
```
