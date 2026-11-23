---
title: 前端对接标准（索引）
aliases: [Standards, 前端标准, 对接标准]
status: stable
updated: 2026-11-23
tags: [doc/reference, domain/frontend, doc/standards]
code_anchor: [docs/standards, frontend/src/lib, backend/app/shared/kernel]
---

# 前端对接标准

> **动前端之前先读这里，动接口之前也先读这里。**
> 这里的每一条都不是风格偏好——违反它的代码**能编译、能跑、能过 review，然后在生产上给出错的数据**。

## 为什么需要这一套

`docs/glossary.md` 管的是「术语别自造同义词」，`frontend/CLAUDE.md` 管的是「别裸写样式」。这两份都是**散文**，模型写代码时不会去查，查了也没法判定违反了没有。

真正把项目咬出血的是另一类问题：**接口两侧对同一个东西叫不同的名字**。这类问题有三个特性，让它特别难被抓到：

1. **FastAPI 静默忽略不认识的查询参数**。`GET /api/v1/market/limit-up-pool?trade_date=2026-11-20` 返回 **HTTP 200**，`code: 0`，数据完整——只是它是**今天**的数据。
2. **类型系统看不见它**。前端 `apiGet("/market/limit-up-pool", { trade_date })` 里 `trade_date` 只是个 `Record<string, unknown>` 的 key，TypeScript 不会报错。
3. **症状与原因隔得远**。用户看到的是「切换日期没反应」，开发者去翻数据源、翻缓存、翻时区——没人会想到是参数名。

这不是假设。`bac7e03` 修的就是这个：涨停天梯 / 涨跌停详情的日期切换失效，根因是前端传 `trade_date`、后端 `backend/app/marketdata/api/routes.py` 只认 `date`。**注意修法**——当时是把前端改成 `date` 临时止血，但**规范名最终定的是 `trade_date`**（见 [api-contract](api-contract.md) §2.1），所以那批调用点还要再改回去。

同样性质的事故还有 `e282b2e`：候选池白屏，根因是后端 `Decimal` 经 `backend/app/shared/kernel/result.py:17` 序列化成**字符串**，前端 `types.ts` 声明成 `number` 并直接调 `.toFixed()`。

所以这批文档的目标只有一个：**把「名字对不对」「类型对不对」从「靠自觉」变成「查表 + 可断言」。**

## 与 `docs/consistency-audit-2026-11-23.md` 的关系

那篇是**台账**（9 类 59 条，逐条 `文件:行` + breaking 标记 + 修没修），这篇是**规范**（该怎么做、怎么判定）。

| 想知道 | 去哪 |
|---|---|
| 现在到底有几处不一致、修了哪些 | `docs/consistency-audit-2026-11-23.md` |
| 我这次改动该遵守什么、怎么算违反 | 本目录五份 |
| 某个具体字段叫什么、什么单位 | [api-contract](api-contract.md) §3 §5 |

**本批文档不重复台账的逐条清单**——只引用编号（`A1`、`B3`、`C5`…）。台账更新了不必改这里；但**规范变了必须回来改**。

## 五份规范 + 本页

| # | 文档 | 一句话 | 什么时候必须读 |
|---|---|---|---|
| 1 | [api-contract](api-contract.md) | 前后端语义对照：查询参数命名、字段改名、序列化类型、单位、金额、日期、错误、空值 | **调任何接口之前**。加接口、改参数、解析响应都读这份 |
| 2 | [time](time.md) | 时间与时区：库内 UTC、出口 `+08:00`、前端只走 `time.ts` | 页面上要显示任何时间、日期、时间段 |
| 3 | [ui-components](ui-components.md) | 组件与交互：按钮文案与形态、图标按钮、三件套（空/加载/错误）、确认弹窗、表单 | 写任何 `pages/**` 或 `components/**` 的 JSX |
| 4 | [labels](labels.md) | 中文标签：枚举必须有 label 映射、`Record<Union,string>`、未知值兜底 | 要把一个后端 code 显示给人看 |
| 5 | [frontend-integration-checklist](frontend-integration-checklist.md) | 一页纸逐条打勾 | 每个页面/接口对接完成、提 PR 之前 |

## 改动类型 → 必读哪几份

| 我要做的事 | 必读 |
|---|---|
| 加一个列表页（表格 + 分页 + 空态） | [api-contract](api-contract.md) §2 §3 §6 → [ui-components](ui-components.md) §4 §6 → [frontend-integration-checklist](frontend-integration-checklist.md) |
| 加一个按日期查询的页面 | [api-contract](api-contract.md) §2.1 → [time](time.md) §2 §4 |
| 加一个后端枚举并显示成中文 | [labels](labels.md) §2 §3 §5 |
| 改一个已有接口的参数名 | [api-contract](api-contract.md) §2 §8（先看是否 breaking） |
| 显示金额 / 数量 / 比例 | [api-contract](api-contract.md) §4 §5 → [time](time.md) 无关，看 `frontend/src/lib/format.ts` |
| 显示任何时间戳 | [time](time.md) §3 §4 |
| 加删除 / 危险操作 | [ui-components](ui-components.md) §5 |
| 加一个「新建 X」按钮 | [ui-components](ui-components.md) §3 |
| 处理「没数据」「加载中」「出错了」 | [ui-components](ui-components.md) §4 |
| 接 MCP 工具（不是 REST） | 不是这批文档的范围 → `docs/mcp-tools.md` + `docs/tool-descriptions.md` |

## 违反的后果（不是风格问题）

| 违反 | 表面现象 | 实际后果 |
|---|---|---|
| 查询参数名与后端 `Query(alias=)` 不一致 | HTTP 200，无报错 | 参数被丢弃，永远返回默认（今天/第 1 页），**且没人会发现** |
| 把 `Decimal` 字段当 `number` | 开发环境正常 | 生产上 `.toFixed()` 抛 `TypeError: ... is not a function`，整页白屏 |
| 比例字段混用 ratio / 百分数 | 显示 `0.0512%` 或 `512%` | 用户按错误数量级做决策 |
| 时间不走 `time.ts` | 显示 `01:25` 而不是 `09:25` | 用户以为数据延迟 8 小时 |
| 枚举裸 code 直出 | 页面显示 `limit_up` | 不可读，且中文标签改不了 |
| 错误吞成 `?? []` | 页面显示「暂无数据」 | 真实故障被当成空数据，故障不可见 |
| 三件套缺失 | 转圈到超时 | 用户分不清「在加载」和「挂了」 |

## 可强制化现状

本片**只写文档**，断言由后续切片实现。每份文档里都有一节「本规范由什么保证」，标明当前是：

- **✅ 已有门闸**（已经在 CI 里跑）：
  - `backend/tests/test_query_param_contract.py` —— 16 个日期端点双名都收 + 冲突 422 + **前端写的查询键必须被后端声明**（这条直接终结 §「为什么需要这一套」第 1 条）
  - `backend/tests/test_labels_inventory.py` —— 11 个测试，事件目录 / 审计动作 / 权限 / 通知类型 / 前端 `labels.ts` 逐条对拍
  - `scripts/check_docs.py` —— 文档 frontmatter 与代码锚点
- **⬜ 待实现**：本片点名了「应该写成哪条测试」，但测试还没写

不允许出现「靠自觉」这种保证方式。看到 ⬜ 就是一条待办。

**最该先补的三条**（后续切片的入口）：

1. **类型对拍**：`Mapped[...]` 是 `Numeric` 的列，`frontend/src/lib/types.ts` 必须声明 `string`。能直接挡住 `e282b2e` 那一类。
2. **`Record<string, string>` 判负**：`frontend/src/{pages,components}/**` 里出现以 `_LABEL` 结尾的 `Record<string, string>` 就红。现有的 11 层门闸只比「有没有漏」，比不了「有没有重复」。
3. **422 也套 envelope**：`RequestValidationError` 现在返回 FastAPI 默认 `{detail: [...]}`，前端 `readEnvelope` 拿不到 `code`（审计 `F1`/`F5`）。

> ⚠️ **`scripts/check_docs.py` 不扫子目录**：`scripts/check_docs.py:83,105` 用的是 `DOCS.glob("*.md")`，不是 `rglob`。所以 `docs/standards/` 下的文档**不进 frontmatter / 死链校验**。本目录目前靠人工维护 frontmatter；**后续切片应把这两处改成 `rglob`**，否则这批文档会先漂移再被删。改之前，改这些文档时请自己跑一遍 `grep -o 'docs/[a-z0-9/-]*\.md'` 确认引用的文件都存在。

## 维护规则

1. **改代码动了契约 → 同一次提交里改这批文档**。不做「下次补」。
2. **新增一个不一致 → 先记进 `docs/consistency-audit-2026-11-23.md` 的台账**（带 `文件:行` + breaking），再在 [api-contract](api-contract.md) §10 决定「现在能不能绕」。
3. **不要在这里重复 `docs/data-model.md` 的全量字段**。这批文档只记**差异**（DB 名 ≠ API 名 ≠ TS 名）与**规范**，全量字段以 `data-model.md` 为准。
4. 术语以 `docs/glossary.md` 为准，本批文档不自造同义概念。
