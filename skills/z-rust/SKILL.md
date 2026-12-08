---
name: z-rust
description: Rust 工程最佳实践与所有权、错误处理、性能及测试规范（自动触发可选技能）。当仓库包含 Cargo.toml 或任务涉及编写、重构、审查 *.rs 代码，处理所有权/借用/生命周期/跨线程异步、Result 错误处理、性能优化或 Rust 测试文档时自动启用；非 Rust 项目或纯文档/配置微调直接跳过。
license: MIT
---

适用于 Rust 项目（Rust 1.70+）的代码编写、重构与审查。改编自 Apollo GraphQL Rust Best Practices Handbook（MIT），审查或深入某主题时并行按需读取对应章节，不整套常驻上下文。

## 启用与跳过标准

- **启用**：满足任一——① 仓库存在 `Cargo.toml` 且本次改动涉及 `*.rs` 代码的编写、重构、审查或排障；② 处理 Rust 所有权、借用、生命周期、跨线程/异步、`Result` 错误处理、性能优化或 Rust 测试与文档。
- **跳过**：非 Rust 项目，或 Rust 仓库中不涉及 `*.rs` 逻辑的纯文档、CI 与配置文案微调。

## 核心纪律（改动前与审查必查）

1. **所有权与借用先核调用点**：改动前沿调用点核清数据归属、访问方式、生命周期与跨线程/异步需求，再决定借用（`&T`/`&str`/`&[T]`）、转移、小值按值传递（`Copy` ≤ 24B）或共享（`Cow`/`Arc`），拒绝盲目 `.clone()`。
2. **错误处理**：可失败操作统一返回 `Result<T, E>`，生产代码禁用 `unwrap()`/`expect()`/`panic!`；库 crate 用 `thiserror`，仅二进制入口用 `anyhow`；用 `?` 传播并测试错误路径。
3. **Lint 与性能**：按项目既有构建/CI 入口运行严格 Clippy 检查（如 `--all-targets --all-features --locked -- -D warnings`）；压测必须使用 `--release`；优先迭代器与静态分发，避免循环内克隆和多余 `.collect()`；确需抑制 lint 时用 `#[expect(clippy::...)]` 并说明理由。
4. **类型安全与高危衔接**：用 Type State 在编译期拦截非法状态转换；涉及 `unsafe`、并发锁、协议解析或关键算术边界时衔接 `z-inv`（`proptest`/Kani）与 `z-verify`。
5. **测试与文档**：测试按行为命名、公开 API 用 `///` 写契约与 doctest、`//` 只解释 *why*，禁止无追踪号的孤立 `TODO`。

## 按需参考章节（命中主题时并行读取）

- **编码、Lint 与性能**：[`chapter_01.md`](references/chapter_01.md)（借用/Copy/迭代器/抽函数边界）· [`chapter_02.md`](references/chapter_02.md)（Clippy 与 workspace lint）· [`chapter_03.md`](references/chapter_03.md)（性能心智与剖析）
- **错误、测试与分发**：[`chapter_04.md`](references/chapter_04.md)（`Result`/`thiserror`/`anyhow`）· [`chapter_05.md`](references/chapter_05.md)（单测/集成/doctest/快照）· [`chapter_06.md`](references/chapter_06.md)（泛型静态 vs `dyn` 动态分发）
- **类型、文档与指针**：[`chapter_07.md`](references/chapter_07.md)（Type State 模式）· [`chapter_08.md`](references/chapter_08.md)（注释 vs rustdoc）· [`chapter_09.md`](references/chapter_09.md)（智能指针与 `Send`/`Sync` 线程安全）

**完成标准**：按项目既有入口通过构建、测试与 Clippy 检查，所有权与借用决策已沿调用点核实、无生产 `unwrap()`/`expect()` 与不必要 `.clone()`（高危域同步完成 `z-inv`）。
