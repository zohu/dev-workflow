---
name: z-rust
description: 编写、重构、审查或排查 Rust 逻辑时启用，涵盖所有权、借用、生命周期、跨线程与异步、错误处理、性能和测试。纯文案或排版微调跳过。
license: MIT
---

适用于 Rust 项目（Rust 1.70+）的代码编写、重构与审查。改编自 Apollo GraphQL Rust Best Practices Handbook（MIT），审查或深入某主题时并行按需读取对应章节，不整套常驻上下文。

## 启用与跳过标准

- **启用**：编写、重构、审查或排查 Rust 逻辑，处理 Rust 所有权、借用、生命周期、跨线程/异步、`Result` 错误处理、性能优化或 Rust 测试与文档。
- **跳过**：非 Rust 项目，或不涉及 Rust 逻辑的文案、排版、文档、CI 与配置微调。

## 核心纪律（改动前与审查必查）

1. **所有权与借用先核调用点**：改动前沿调用点核清数据归属、访问方式、生命周期与跨线程/异步需求，再决定借用（`&T`/`&str`/`&[T]`）、转移、小值按值传递（`Copy` ≤ 24B）或共享（`Cow`/`Arc`），拒绝盲目 `.clone()`。
2. **错误处理**：可失败操作统一返回 `Result<T, E>`，生产代码禁用 `unwrap()`/`expect()`/`panic!`；库 crate 用 `thiserror`，仅二进制入口用 `anyhow`；用 `?` 传播并测试错误路径。
3. **Lint 与性能**：压测使用 `--release`。优先迭代器与静态分发，避免循环内克隆和多余 `.collect()`。确需抑制 lint 时用 `#[expect(clippy::...)]` 并说明理由。
4. **类型安全与高危衔接**：用 Type State 在编译期拦截非法状态转换；涉及 `unsafe`、并发锁、协议解析或关键算术边界时衔接 `z-inv`（`proptest`/Kani）与 `z-verify`。
5. **测试与文档**：测试按行为命名、公开 API 用 `///` 写契约与 doctest、`//` 只解释 *why*，禁止无追踪号的孤立 `TODO`。

## 按需参考章节（命中主题时并行读取）

- **编码、Lint 与性能**：[`chapter_01.md`](references/chapter_01.md)（借用/Copy/迭代器/抽函数边界）· [`chapter_02.md`](references/chapter_02.md)（Clippy 与 workspace lint）· [`chapter_03.md`](references/chapter_03.md)（性能心智与剖析）
- **错误、测试与分发**：[`chapter_04.md`](references/chapter_04.md)（`Result`/`thiserror`/`anyhow`）· [`chapter_05.md`](references/chapter_05.md)（单测/集成/doctest/快照）· [`chapter_06.md`](references/chapter_06.md)（泛型静态 vs `dyn` 动态分发）
- **类型、文档与指针**：[`chapter_07.md`](references/chapter_07.md)（Type State 模式）· [`chapter_08.md`](references/chapter_08.md)（注释 vs rustdoc）· [`chapter_09.md`](references/chapter_09.md)（智能指针与 `Send`/`Sync` 线程安全）

**完成标准**：所有权与借用决策已沿调用点核实，无生产 `unwrap()`/`expect()` 与不必要 `.clone()`，验收按 `z-verify` 执行。
