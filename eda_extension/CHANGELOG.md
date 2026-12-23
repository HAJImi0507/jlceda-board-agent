# Changelog

## 0.2.1 (2026-12-23)
- 补齐嘉立创 EDA 扩展广场规范字段：`license`（MIT）、自定义 1:1 图标 `images/logo.png`、`repository`、`keywords`、`README.md` 与 `CHANGELOG.md`。
- 保持既有扩展 UUID 与 `engines.eda >= 4.1.0` 兼容性不变。

## 0.2.0
- 支持一次配对、一键同步当前工程（全页原理图 + PCB）、发送当前图页及反向高亮定位。
- 接入 ACK 交接与 `batch_done` 原子收尾机制，防止丢页与提前停轮询。
