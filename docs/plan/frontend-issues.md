---
title: 前端历史问题清单与现状（草案）
aliases: [Frontend Issues, 前端问题清单]
status: draft
updated: 2026-11-25
tags: [doc/plan, domain/ui, doc/frontend]
code_anchor: [docs/data-audit-2026-11-23.md, docs/standards, frontend/scripts]
---

# 前端历史问题清单与现状（草案）

> 范围：item 92（用户端数据全面核查）、94（展示与时区修复）、102（前端对接标准）、106（分页/文案/aria-label/时间 lint），以及另一条设计反馈线。
> 方法：以 `docs/data-audit-2026-11-23.md`、`docs/changelog.md`、`docs/standards/*` 与当前代码为准；**读不到别的 chat 的对话**，凡无法核实的都标明。

## 0. 先说明「查得到 / 查不到」

| 线索 | 能否查到 | 说明 |
|---|---|---|
| item 92 = 用户端数据全面核查 | ✅ | 就是 `docs/data-audit-2026-11-23.md`：23 个页面 / 24 条问题（严重 8 / 中等 9 / 轻微 7） |
| item 94 = 展示与时区修复 | ✅ | `docs/changelog.md`「后端数据口径修复（S2/S3/S4/M1/M4）」段，含修法与测试 |
| item 102 = 前端对接标准 | ✅ | `docs/standards/` 六份 + changelog「前端对接标准文档集」段 |
| item 106 = 分页/文案/aria/时间 lint | ✅ | changelog「前端标准统一（item 106）」段，含实测数与遗留项 |
| item 188 | ✅（但**不是设计反馈**） | changelog 里 item 188 = 「迁移降级冒烟脚本 + CI 门禁」，与前端无关 |
| `## Design Feedback across pages` 那个 chat | ❌ | 仓库里没有原文；只能从 changelog「设计反馈 6 条」（订阅归位 / 连接卡 / 编辑弹窗 / AI 模板 / 角色私有 / 可见性）反推，且该段明确写「浏览器未验」 |

## 1. 按类归纳

### 1.1 数据语义（「数字是错的/会骗人」）

| 问题 | 证据 | 现状 |
|---|---|---|
| 板块资金流缺数填 0，整页 ¥0 像「今天资金全平」 | `docs/data-audit-2026-11-23.md` S2；`infrastructure/db_snapshot.py:get_sector_flow` | ✅ 已修（item 94）：缺行返回 `None` + `flow_missing` + gap，不再填 0 |
| 板块榜混日：11-20 的涨跌幅标成 11-23 | 同上 S3；`sync_repository.py:sector_board_rows` | ✅ 已修：取两张表共同最新交易日，`as_of` 用数据日 15:00 |
| 隔日溢价混单位，历史页显示 `-340.00%` | 同上 M4；`emotion_daily.premium_avg` | ✅ 已修：`normalize_premium_ratio` + 阈值 0.30 + 幂等回填脚本 25 行 |
| 对话行情卡涨跌幅少 100 倍（ratio 当百分数） | 同上 S5 | ✅ 已修：`frontend/src/components/chat/message-blocks.tsx:51` 注释明确 ratio，`:399` 用 `formatRatioPct` |
| 真实 0 被渲染成 `-` | 同上 L6 | ✅ 基本修掉：`lib/format.ts` 用 `toNumber` 判 `null` 而非 falsy，0 走 `toFixed`；散落调用点仍需抽查 |
| 竞价页停在 11-20 | 同上 M3 | ✅ 已修/可辨：`AuctionPage.tsx:102` 显示 `trade_date`，`auction-card.tsx:64` 走 `formatRatioPct` |
| 数据源 code（`eastmoney/db`）直接上屏 | 同上 L2 | ✅ 已修：`stock-detail.tsx:417-418` 走 `DATA_SOURCE_LABEL` 映射，显示「行情源 东方财富」 |
| 非默认账户静默空白（404 被 `?? []` 吞） | 同上 S8 | 🟡 部分修：`AccountDetailPage.tsx:43` 有注释「读不到要如实显示错误」，但全仓 `?? []` 仍大量存在（管理端尤多）；**没有 lint 兜底** |
| 角色/订阅/AI 模板的设计反馈 6 条 | changelog「设计反馈 6 条」段 | 🟡 后端已改、单测 1720 passed，**浏览器未验**（原文如此） |

### 1.2 时区

| 问题 | 证据 | 现状 |
|---|---|---|
| 封板时间按 UTC 切片，01:25 而非 09:25 | 审计 S4 | ✅ 已修：出口统一 `to_beijing_iso`（`backend/app/shared/kernel/time.py`），14 类 payload 用例断言 `+08:00` |
| agent 最近在线早 8 小时 | 审计 S6 | ✅ 已修：`identity/application/presence.py` 改北京时 |
| 通知时间可能差 8 小时 | 审计 L7 | ✅ 已修：`backend/app/notification/domain/models.py:115-116` 用 `to_beijing_iso` |
| `formatTime/formatDate` 与时间规范冲突 | 审计 L5 | ✅ 已修：`frontend/src/lib/format.ts:94-101` 委托 `formatBeijingTime/Date` |
| 时间字符串在组件里被切片 | item 102 时 std 登记 225 处 `.isoformat` | ✅ 已有门禁：`frontend/scripts/lint-time-usage.mjs`（任何违规 exit 1），仅豁免 `src/lib/time.ts` |
| 指数盘后仍显示旧日期且不写日期 | 审计 S1 | ✅ 已修：后端 `GetIndexSnapshot` 补 `stale`，前端 `index-bar.tsx:11-19` 显示「截至 MM-DD」 |

### 1.3 分页

| 问题 | 证据 | 现状 |
|---|---|---|
| 60 个端点 4 套分页参数（page / limit+offset / 只 limit / 游标） | changelog item 106 | ✅ 已收敛：`shared/kernel/pagination.py` 的 `resolve_page_window`，混传 422 |
| 截断无提示，agent 把 50 条当全部 | changelog item 106/142 | ✅ 已修：`page_fact` 统一 `truncated` + `page_note`；三池默认 200 |
| 前端分页 UI 页数算法各写一份 | 同上 | 🟡 部分：后端统一，前端仍各页自己算；**缺 `lib/pagination.ts` 单一实现** |
| item 106 遗留：`npm test` 未进 CI | changelog item 106 末段 | ❌ 仍缺：纯函数回归（含分页/格式化）没有 CI 门禁 |

### 1.4 文案

| 问题 | 证据 | 现状 |
|---|---|---|
| 弹窗确认按钮写「新建/添加/新增」 | item 106 | ✅ 已修：四种收口（新建→创建 / 编辑→保存 / 确认类→确认），`lint-ui-standards.mjs` 规则 2 兜底 |
| 空态写产品说明书、CardDescription 复述标题 | `frontend/CLAUDE.md` §0 禁止清单 | 🟡 靠 standards 守住：`ui-components.md` §4 + 设计原则，但**没有自动检查**（item 106 明确「没做空态句号扫描」） |
| 用 `window.confirm` 代替统一确认弹窗 | item 106 遗留 | ❌ 仍存在 1 处：`frontend/src/pages/admin/AdminAccountsPage.tsx:304` |
| 中文标签 code 泄漏 | item 102 / `labels.md` | ✅ 已有门禁：`backend/tests/test_labels_inventory.py` 11 条 + 前端 `Record<Union,string>` |

### 1.5 组件

| 问题 | 证据 | 现状 |
|---|---|---|
| 图标按钮缺 `aria-label`（42 个中 9 个） | item 102 | ✅ 已修：item 106 实测 46 个 0 缺失，`lint-ui-standards.mjs` 规则 1 兜底 |
| 裸写 `<button>/<input>/<table>` | `frontend/CLAUDE.md` §1 | 🟡 靠人：**没有 lint**；`lint-ui-standards.mjs` 只查 aria-label 与弹窗文案 |
| `components/ui` 数量口径不一（24 vs 25） | `docs/standards/ui-components.md` vs `ls frontend/src/components/ui` | 🟡 文档漂移：实际 25 个文件（含自建 `switch.tsx`、`error-boundary.tsx`），standards 写 24 个 shadcn |
| `<Plus />` 上多余 className | item 106 遗留 | ❌ 5 处未清 |
| 对话消息块 / markdown 渲染统一 | `frontend/CLAUDE.md` §2 | ✅ 统一走 `message-blocks.tsx` + `components/ui/markdown.tsx` |

### 1.6 布局

| 问题 | 证据 | 现状 |
|---|---|---|
| 说明文字过多、层级靠小字解释 | `frontend/CLAUDE.md` §0 | 🟡 靠 standards 守住（设计原则 + §0.3 自检），**无自动检查** |
| 5 栏信息架构与移动端底部 tab | `docs/frontend-pages.md`、`frontend/CLAUDE.md` §5 | ✅ 已有规范；**无自动检查**，靠 375px 手工截图 |
| 页面白屏 / 数据缺失整页空 | 审计 S8、changelog「候选池页白屏（Decimal 字符串被当 number）」 | ✅ 单点已修；🟡 缺「错误态必须可见」的统一模式 |
| 全局选中 agent 的隐式兜底导致页面串数据 | changelog item 157 / item 78 | ✅ 已修（拆掉全局兜底、页面改用户视角）；仍有 `/portfolio/*` 等历史路径依赖 `X-Arena-Agent`，已按新口径传 `account_id` |

## 2. 三类汇总

### ✅ 已修（有代码 + 测试/门禁）

S1–S7、M1、M3、M4、L1–L7 的绝大部分；item 106 的分页参数、截断提示、弹窗文案、aria-label、时间 lint；item 102 的六份标准与标签门禁。

### 🛡️ 靠 standards / 检查守住

- 参数名与 wire 名：`api-contract.md` + `test_query_param_contract.py`（仅 4 条静态扫描）。
- 序列化类型：`test_serialization_contract.py` 6 条。
- 单位范围：`test_ratio_fields_stay_within_unit_range`。
- 枚举标签：`test_labels_inventory.py` 11 条 + `labels.ts`。
- 时间出口：`lint-time-usage.mjs`。
- 图标按钮与弹窗文案：`lint-ui-standards.mjs`。

### ❌ 仍缺标准（下一轮该补）

1. **错误态**：`?? []` / `?? "-"` 吞错没有规则，也没有 lint；`frontend-integration-checklist.md` 有「状态」一节但全靠人。
2. **裸 HTML / 裸样式**：只有 CLAUDE.md 一句话，无 lint。
3. **空态与说明文案**：无自动扫描（item 106 明确未做）。
4. **响应式**：无 375px 自动检查（可用 Playwright/Orca browser 截图对比）。
5. **前端纯函数测试进 CI**：`npm test` 未进 CI（Node 20 不支持类型剥离；要么升 CI Node，要么改用编译后测试）。
6. **分页 UI 单一实现**：后端已统一，前端仍各页自己算页数。
7. **文档漂移**：`ui-components.md` 的 24 个组件与实际 25 个文件不一致；`docs/roadmap.md` 里工具数/事件数仍是旧口径（item 194 只对齐了 README）。
8. **可访问性只到 aria-label**：键盘焦点、`role`、颜色对比没有标准。

## 3. 建议（给下一轮派工）

- 把 §2 的 1/2/3 做成 `frontend/scripts/lint-ui-standards.mjs` 的新规则（已有零依赖解析器，扩展成本低）。
- 把 §2 的 5 单独一片：CI Node 升到 22 或把 `npm test` 改成 `tsc` 后跑。
- 把 §2 的 7 并进 `check_docs.py` 或一次性 docs 校对片（`ui-components` 组件数、roadmap 计数）。
- §2 的 8 先写进 `ui-components.md`，不要先上 lint（规则不稳会大量误报）。
