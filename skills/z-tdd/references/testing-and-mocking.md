# 好测试、反模式与 Mock 边界参考（`z-tdd`）

## 1. 好测试 vs 坏测试

### 好测试：通过公共接口验证外部可观测行为
- 描述 **WHAT**（调用方关心的能力），而非 **HOW**（内部步骤）。
- 内部彻底重写只要外部契约不变，测试仍保持绿灯。
- 每个测试聚焦一个清晰的行为断言，期望值来自独立字面量或规格。

```text
GOOD: createUser({ name: "Alice" }) -> getUser(user.id).name === "Alice"   # 经公共接口验证
BAD:  createUser({ name: "Alice" }) -> db.query("SELECT * FROM users ...") # 绕过接口直查底层表
```

### 坏测试三大红旗
1. **实现耦合**：mock 自家内部模块/类、测试私有方法、断言 `toHaveBeenCalledWith` 调用次数/顺序，导致无行为变化的重构触发大面积测试红灯。
2. **同义反复（Tautological）**：在测试里用与生产代码相同的 `reduce`/公式算出 `expected` 再比对自身，永远不可能发现算法逻辑错误；应改为独立已知字面量（如输入 `[10, 5]` 断言等于 `15`）。
3. **水平批量切片**：先写满整套测试文件再写实现，强绑定假想结构；应始终改为单行为垂直切片（1 测试 → 1 最小实现）。

## 2. Mock 边界原则

**仅在系统边界做 Mock / 替身**：
- **可 Mock / 注入替身**：外部三方 HTTP/SaaS API（支付、邮件等）、时钟与随机源、必要时的外部文件系统/数据库（数据库优先本地测试库而非手写 mock）。
- **禁止 Mock**：自家业务模块、内部协作者或任何完全由你控制的进程内代码。

## 3. 让边界接口天然易测的两条设计手法

1. **依赖注入外部客户端**：通过参数/构造函数传入外部客户端（如 `processPayment(order, paymentClient)`），而非在函数内直接 `new ExternalClient(env)`。
2. **SDK 语义化方法优于通用 fetcher**：
   - 推荐：`api.getUser(id)`、`api.createOrder(payload)`（每个方法返回单一明确形状，测试替身零条件分支）。
   - 避免：单一 `api.fetch(url, opts)`（测试 mock 不得不写大量 `if (url.includes(...))` 脆弱分支）。
