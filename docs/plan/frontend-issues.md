---
title: 前端历史问题清单与现状（草案）
aliases: [Frontend Issues, 前端问题清单]
status: draft
updated: 2026-12-15
tags: [doc/plan, domain/ui, doc/frontend]
code_anchor: [docs/data-audit-2026-11-23.md, docs/standards, frontend/scripts]
---

# 前端历史问题清单与现状（草案）

> 范围：item 92（用户端数据全面核查）、94（展示与时区修复）、102（前端对接标准）、106（分页/文案/aria-label/时间 lint），以及另一条设计反馈线。
> 方法：以 `docs/data-audit-2026-11-23.md`、`docs/changelog.md`、`docs/standards/*` 与当前代码为准；**读不到别的 chat 的对话**，凡无法核实的都标明。
>
> **2026-11-27 更新**：`docs/plan/frontend-audit-2026-11-26.md` 的 S1–S7 已全部合入 `develop`（`4a09ed2`），S8（门禁补强 + 文档同步）本片在途，S9（375px）未开。下面每个「现状」都按 S8 跑出来的实测数改写，不再引用审计当时的旧数（审计数随 S1–S7 的改动已经过时）。片与条的对应见 §4。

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
| 非默认账户静默空白（404 被 `?? []` 吞） | 同上 S8 | ✅ 已修（S1）：73 个非 ui 文件补了 `isError`/`ErrorState` 分支；`check-page.mjs` 的 `swallowed-array` 规则（`.data?.items/fact/roles ?? []` 且文件里没有错误信号）现在命中 **0 处**。广口径 `?? []` 还剩 203 处，但只剩 2 处在无错误信号的文件里，且都不是查询结果（`agent-connect-dialog.tsx` 的 `memberIds` prop 兜底、`arena/contest-info.tsx` 的路由参数） |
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
| 前端分页 UI 页数算法各写一份 | 同上 | ✅ 已修（S7）：`components/ui/pagination.tsx` 的 `Pagination`（页码，`:92`）与 `CursorPagination`（游标，`:25`）两份实现，`AdminContextTab.tsx:405` 已换上；全仓不再有手写「上一页/下一页」按钮 |
| item 106 遗留：`npm test` 未进 CI | changelog item 106 末段 | ❌ 仍缺：纯函数回归（含分页/格式化）没有 CI 门禁（`npm test` 本地能跑，198+ 用例通过） |

### 1.4 文案

| 问题 | 证据 | 现状 |
|---|---|---|
| 弹窗确认按钮写「新建/添加/新增」 | item 106 | ✅ 已修：「新建」已清零，`DialogFooter` 28 处动作文案收口成 11 种（创建 6 / 保存 8 / 删除 5 / 确认 2 + 具体动词 7），`lint-ui-standards.mjs` 的 `dialog-submit-label` 兜底 |
| 空态写产品说明书、CardDescription 复述标题 | `frontend/CLAUDE.md` §0 禁止清单 | 🟡 规则已上、存量在 baseline：`check-copy.mjs` 现在查 `empty-copy-long`（>16 字）/ `empty-copy-instructional`（禁用词）/ `empty-copy-period`（结尾带句号，22 处）/ `card-description-restates`；存量 27 条在 `baseline-copy.txt`，只拦新增 |
| 用 `window.confirm` 代替统一确认弹窗 | item 106 遗留 | ✅ 已清零（S6 换 Dialog、S7 收尾）：全仓 0 处，`lint-ui-standards.mjs` 的 `no-window-confirm` 兜底 |
| 中文标签 code 泄漏 | item 102 / `labels.md` | ✅ 已有门禁：`backend/tests/test_labels_inventory.py` 11 条 + 前端 `Record<Union,string>` |

### 1.5 组件

| 问题 | 证据 | 现状 |
|---|---|---|
| 图标按钮缺 `aria-label` | item 102 | ✅ 已修：现有 52 个 `<Button size="icon">`（29 个业务文件 + `ui/search-input.tsx` 内部 1 个）全部有 `aria-label`，`lint-ui-standards.mjs` 的 `icon-button-aria-label` 兜底；`Tooltip` 覆盖 19/52（37%），仍低于标准的「必须有」 |
| 裸写 `<button>/<input>/<table>` | `frontend/CLAUDE.md` §1 | 🟡 规则已上、存量 27 处：`check-page.mjs` 的 `raw-html` 从 `pages` 扩到 `pages + components`（跳过 `components/ui/`），存量 24 处（18 个业务组件文件）+ 3 处（ArenaPage / DragonTigerPage / admin/AdminContestsPage）写进 `baseline-page.txt`，只拦新增 |
| `components/ui` 数量口径不一（24 vs 25） | `docs/standards/ui-components.md` vs `ls frontend/src/components/ui` | ✅ 已对齐：实际 **27 个**文件（原 24 单缺 3 个是漏记，S6 又新增 `search-input.tsx`、`segmented-control.tsx`），standards 已改成 27 并补全名单 |
| `<Plus />` 上多余 className | item 106 遗留 | ✅ 已清零（S6）：19 处 `<Plus />` 全部不写 `className`，`lint-ui-standards.mjs` 的 `plus-icon-classname` 兜底 |
| 对话消息块 / markdown 渲染统一 | `frontend/CLAUDE.md` §2 | ✅ 统一走 `message-blocks.tsx` + `components/ui/markdown.tsx` |
| 手写空态（`isEmpty ? <p className="…text-muted-foreground">…</p> : …`） | 审计 §1.1（39 处） | 🟡 规则已上、存量 15 处：S1 换掉大部分，剩下的 15 处写进 `frontend/scripts/baseline-ui-standards.txt`（`inline-empty-state`），只拦新增。另有 2 个本地 `EmptyCard`（`AdminContextSessionPage.tsx:108`、`AdminContextTab.tsx:94`）不在 `data-state.tsx` 三件套里 |

### 1.6 布局

| 问题 | 证据 | 现状 |
|---|---|---|
| 说明文字过多、层级靠小字解释 | `frontend/CLAUDE.md` §0 | 🟡 靠 standards 守住（设计原则 + §0.3 自检），**无自动检查**（能查的只有空态文案长度/句号，已上；「这段字该不该有」只能评审） |
| 5 栏信息架构与移动端底部 tab | `docs/frontend-pages.md`、`frontend/CLAUDE.md` §5 | 🟡 规范有，**无自动检查**；375px 实机过一遍是 S9 的活 |
| 页面白屏 / 数据缺失整页空 | 审计 S8、changelog「候选池页白屏（Decimal 字符串被当 number）」 | ✅ 单点已修 + 模式已统一：S1 给 73 个文件补了 `ErrorState` 分支，`swallowed-array` 规则守新增 |
| 全局选中 agent 的隐式兜底导致页面串数据 | changelog item 157 / item 78 | ✅ 已修（拆掉全局兜底、页面改用户视角）；仍有 `/portfolio/*` 等历史路径依赖 `X-Arena-Agent`，已按新口径传 `account_id` |

## 2. 三类汇总

### ✅ 已修（有代码 + 测试/门禁）

S1–S7、M1、M3、M4、L1–L7 的绝大部分；item 106 的分页参数、截断提示、弹窗文案、aria-label、时间 lint；item 102 的六份标准与标签门禁。
S1–S7 收掉的具体条：错误态兜底（40 处 `?? []` → 0 违规）、手写空态（39 → 15）、`components/ui` 口径（24 → 27）、`<Plus />` 冗余 className（5 → 0）、`window.confirm`（1 → 0）、分页 UI 双实现（→ `Pagination` / `CursorPagination`）、toast 口径（4 处用途已写进 `ui-components.md` §1）。

### 🛡️ 靠 standards / 检查守住

- 参数名与 wire 名：`api-contract.md` + `test_query_param_contract.py`（仅 4 条静态扫描）。
- 序列化类型：`test_serialization_contract.py` 6 条。
- 单位范围：`test_ratio_fields_stay_within_unit_range`。
- 枚举标签：`test_labels_inventory.py` 11 条 + `labels.ts`。
- 时间出口：`lint-time-usage.mjs`。
- 组件与文案：`lint-ui-standards.mjs` 6 条（aria-label / `<Plus className` / 弹窗提交文案 / `window.confirm` / hex 涨跌色 / 手写空态）+ `check-copy.mjs` 5 条（空态长文案 / 说明式文案 / 空态句号 / CardDescription 复述 / `window.confirm`）+ `check-page.mjs` 2 条（裸 HTML / `?? []` 吞错）。
- 三个 baseline（`baseline-ui-standards.txt` 15 条、`baseline-copy.txt` 27 条、`baseline-page.txt` 18 个 key / 27 处）只装存量，不装新增。

### ❌ 仍缺标准（下一轮该补）

1. ~~**前端纯函数测试进 CI**~~：已解决（PR #355）——CI 用 Node 22 跑 `npm test`，`engines.node >=22.18.0` 统一构建与测试口径。
2. **响应式**：无 375px 自动检查（可用 Playwright/Orca browser 截图对比）——S9 的验收方式还没定。
3. **可访问性只到 aria-label**：`Tooltip` 覆盖 37%、键盘焦点、`role`、颜色对比没有标准。
4. **存量清账**：手写空态 15 处、空态句号 22 处、空态长/说明式文案 5 处、裸 HTML 27 处——门禁已经拦住新增，但存量还在 baseline 里，不修就一直躺着。
5. **文档计数漂移的老毛病**：这次 `ui-components.md` 的行号/数字全部重算过，但 `docs/roadmap.md` 里工具数/事件数仍是旧口径（item 194 只对齐了 README）；`check_docs.py` 管不到「数字对不对」，只能管锚点与术语。

## 3. 建议（给下一轮派工）

- 存量清账按「便宜的先做」：空态句号（22 处，纯文本删除）→ 空态长文案/说明式（5 处）→ 手写空态（15 处，要换成 `EmptyState` 并处理 `action`）→ 裸 HTML（27 处，要逐个找 ui 组件替身）。每清一片跑 `--write-baseline` 收敛基线，PR 里能看到数字往下走。
- §2 的 1 单独一片：CI Node 升到 22 或把 `npm test` 改成 `tsc` 后跑。
- §2 的 2 就是 S9：先定移动端导航口径（底部 tab bar 实现 or 改 `docs/frontend-pages.md` §二），再改四处表格卡片流。
- §2 的 3 先写进 `ui-components.md`（`Tooltip` 覆盖率、焦点顺序），不要先上 lint（规则不稳会大量误报）。
- §2 的 5 并进 `check_docs.py` 或一次性 docs 校对片（roadmap 计数）。**注意别再把数字写死在正文里**——能写「现存量」的地方标注复核日期，或者干脆只写规则不写数。

## 4. 片与条对照（S1–S9）

| 片 | 状态 | 修掉了本文的哪些条 |
|---|---|---|
| S1 三态与错误兜底 | ✅ 合入 `develop` | §1.1 的 404 被 `?? []` 吞；§1.5 手写空态（39 → 15）；§1.6 页面白屏 |
| S2 占位符与数字格式 | ✅ 合入 | §1.1 真实 0 被渲染成 `-`（`format.ts` 6 个函数） |
| S3 卡片与间距体系 | ✅ 合入 | §1.6 层级靠小字（部分，卡片内边距收敛） |
| S4 页面骨架与标题 | ✅ 合入 | §1.6 5 栏与标题层级（`PageHeader` 全页套用） |
| S5 颜色 token | ✅ 合入 | hex 涨跌色清零，`hex-color-token` 规则兜底 |
| S6 控件统一 | ✅ 合入 | §1.5 `<Plus />` 冗余 className（5 → 0）；§1.4 `window.confirm`（换 Dialog）；`segmented-control.tsx` / `search-input.tsx` 新增 |
| S7 分页与反馈口径 | ✅ 合入 | §1.3 前端分页 UI 双实现；§1.4 `window.confirm` 清零；toast 用途写进 standards |
| S8 门禁补强 + 文档同步 | 🚧 本片在途 | §1.5 裸 HTML（规则 + baseline）、§1.4 空态文案（规则 + baseline）、本文与 `ui-components.md` 的口径 |
| S9 375px | ⬜ 未开 | §1.6 移动端破版、§2 的响应式 |
