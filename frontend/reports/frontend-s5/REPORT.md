# 前端 S5：涨跌色 token 统一（P1-1）

> 审计来源：`docs/plan/frontend-audit-2026-11-26.md` §3 P1-1。判据二值：有没有散落 hex / 有没有绕过
> `changeClass()` 的手写三元。本次只动 `frontend/`，无业务逻辑变更。
>
> 分支基于 `origin/develop` @ `7fdc08e`（"refactor(frontend): unify card headers and spacing (#79)"）。
> rebase 时上游把 `num` 工具类改成 `tabular-nums`、并把 `DragonTigerPage` 的 `SignedAmount` 重写成
> `toNumber` + `formatSignedAmount`（0 显示 `0.00`，缺失显示 `—`）：冲突处一律**保留上游结构，只换配色类**。

## 1. hex → token 逐处清单

| 文件 | 改前 | 改后 |
|---|---|---|
| `src/components/market/emotion-summary.tsx` | `bg-[#e64545] text-white` | `bg-up text-white` |
| 同上 | `bg-[#e64545]/15 text-[#e64545]` | `bg-up/15 text-up` |
| 同上 | `bg-[#0aa869]/15 text-[#0aa869]` | `bg-down/15 text-down` |
| 同上 | `bg-[#0aa869] text-white` | `bg-down text-white` |
| `src/components/market/weather-grid.tsx` | `border-l-[#e64545] text-up` | `border-l-up text-up` |
| 同上 | `border-l-[#0aa869] text-down` | `border-l-down text-down` |
| `src/pages/AccountDetailPage.tsx` | `(total_pnl ?? 0) > 0 && "text-[#e64545]"`、`< 0 && "text-[#0aa869]"` | `changeClass(account.total_pnl)` |
| `src/pages/MePage.tsx` | `tone === "up" && "text-[#e64545]"`、`tone === "down" && "text-[#0aa869]"` | `toneClass(tone)` |
| `src/pages/AgentsPage.tsx` | `agent.online ? "bg-[#0aa869]" : …` | `agent.online ? "bg-down" : …` |
| `src/components/market/emotion-trend.tsx` | SVG 内联 `#e64545` / `#0aa869` / `#ff9f0a` | 从 `components/charts/chart-theme.ts` import `UP_COLOR` / `DOWN_COLOR` / `ZB_COLOR` |

图表口径：`src/components/charts/chart-theme.ts` 是**全仓唯一允许出现涨跌 hex 的出处**，已在文件头注释写明；
`emotion-trend.tsx` 原来内联的 hex 改为从这里 import，不再有第二处出处。

## 2. 手写三元 → `changeClass()` / 统一 helper 逐处清单

数值涨跌（全部改走 `changeClass()`）：

| 文件 | 改前 | 改后 |
|---|---|---|
| `src/components/agents/agent-overview.tsx` | 4 行嵌套三元（`!Number.isFinite || ===0 ? muted : >0 ? up : down`） | `changeClass(pnl?.amount_net)` |
| `src/components/calendar/calendar-day-panel.tsx` | 同上 4 行三元 | `changeClass(amount)` |
| `src/components/arena/leaderboard-table.tsx` | `(toNumber(prize) ?? 0) > 0 ? "text-up" : "text-muted-foreground"` | `changeClass(row.prize)`（并移除不再使用的 `toNumber` import） |
| `src/components/market/capital-lhb-card.tsx` | `num(net_buy) >= 0 ? "text-up" : "text-down"` | `changeClass(row.net_buy)` |
| `src/pages/DragonTigerPage.tsx` | `amount > 0 ? up : amount < 0 ? down : muted` | `changeClass(amount)` |
| 同上 | `num(net_amt) >= 0 ? "text-up" : "text-down"` | `changeClass(row.net_amt)` |

非数值语义（不能套 `changeClass`，抽成统一 helper，消灭手写三元）：

| 文件 | 语义 | 统一入口 |
|---|---|---|
| `src/components/portfolio/orders-table.tsx` | 买入/卖出方向 | `sideClass(order.side)` |
| `src/components/portfolio/trades-table.tsx` | 买入/卖出方向 | `sideClass(trade.side)` |
| `src/components/chat/message-blocks.tsx` | 买入/卖出/其他 | `sideClass(side)`（局部变量改名 `sideTone`） |
| `src/pages/AuctionPage.tsx` | 竞价分桶 `"up"`/`"down"`/`"flat"` | `toneClass(bucket.tone) \|\| "text-foreground"` |

新增两个 helper 都在 `src/lib/format.ts`：

```ts
export function sideClass(side: string | null | undefined): string
export function toneClass(tone: string | null | undefined): string
```

## 3. 0 涨跌语义口径

- `changeClass()` 原本就是 **`0 → text-muted-foreground`（中性灰）**，本次未改实现，只补了注释把口径钉死：
  `> 0 红 / < 0 绿 / 0 与缺失值都是中性灰`，并明确「全仓涨跌数字唯一入口，不要在组件里手写三元」。
- 顺带修掉两处与口径不一致的写法：`capital-lhb-card.tsx`、`DragonTigerPage.tsx` 原来用 `>= 0`（0 显示红），
  改为 `changeClass()` 后 0 显示灰，与全仓一致。

## 4. token 是否补了新变量

- **没有新增 CSS 变量**。`tailwind.config.js` 已把 `up: "#e64545"` / `down: "#0aa869"` 注册进 `theme.colors`，
  Tailwind 会自动生成 `bg-up`、`bg-up/15`、`border-l-up`、`border-l-down` 等带方向/透明度修饰的类，
  无需在 `index.css` 重复定义。已在 `index.css` 的 `@layer utilities` 补注释说明这一关系。
- 唯一新增常量是 `chart-theme.ts` 的 `ZB_COLOR = "#ff9f0a"`（炸板色，非涨跌语义，图表专用），
  让图表 hex 也收敛到单一出处。
- 构建产物验证：`dist/assets/index-*.css` 中存在 `.border-l-up` / `.border-l-down`（见 §5 build 后 grep）。

## 5. 门禁原始输出

```
$ npm run typecheck
> tsc -b
EXIT=0
```

```
$ npm run lint
> node scripts/lint-time-usage.mjs && node scripts/lint-ui-standards.mjs

时间出口 lint：0 处违规 （口径 docs/standards/time.md §4.2；时间出口是 src/lib/time.ts，别处不许另算时区）

UI 标准 lint：55 个图标按钮 / 0 处违规 （口径 docs/standards/ui-components.md §6.3 §7）
EXIT=0
```

```
$ npm test          # 用例都在 src/**/*.test.ts
ℹ tests 205
ℹ suites 0
ℹ pass 205
ℹ fail 0
ℹ cancelled 0
ℹ skipped 0
ℹ todo 0
EXIT=0
```

```
$ npm run build
> tsc -b && vite build
✓ 2787 modules transformed.
dist/index.html                   0.41 kB
dist/assets/index-Bq7KSMXH.css   59.01 kB │ gzip:  11.49 kB
dist/assets/index-D0S7xrQ3.js  2,462.32 kB │ gzip: 759.18 kB
✓ built in 8.44s
EXIT=0   （只有既有的 chunk > 500 kB 警告）
```

### grep 门禁（自证，在 rebase 后的树上重跑）

```
$ grep -rnE "text-\[#e64545\]|text-\[#0aa869\]|bg-\[#e64545\]|bg-\[#0aa869\]|border-l-\[#e64545\]|border-l-\[#0aa869\]" src
(0 hits)

$ grep -rnE "> *0 *\? *\"text-up\"" src
(0 hits)

$ grep -rnE '\? *"text-(up|down)"' src
src/lib/format.ts:104: * `value > 0 ? "text-up" : "text-down"`，否则 0 会一会儿灰一会儿绿。   ← 注释
src/lib/format.ts:111:  return num > 0 ? "text-up" : "text-down";                        ← changeClass 本体
src/pages/admin/AdminDataHealthPage.tsx:181: outcome.ok ? "text-down" : "text-amber-600"  ← 状态成功/告警，非涨跌

$ grep -oE "\.border-l-up|\.border-l-down" dist/assets/*.css | sort -u
.border-l-down
.border-l-up
```

## 6. 剩余风险 / 未纳入本次

- `AdminDataHealthPage.tsx:181` 的 `outcome.ok ? "text-down" : "text-amber-600"`、`AdminAgentsPage.tsx` /
  `AdminRiskPage.tsx` 的 `ok: "text-down"` 是**状态成功色**在复用跌绿 token，不是涨跌语义。本次未改
  （不在 hex/数值三元判据内），后续若要区分「状态绿」与「跌绿」，建议在 tailwind 里补独立状态色。
- `CandidatesPage.tsx:152` 的评分用 `text-up`（红）作强调色、`activity-panel.tsx:57` 的「笔记」图标用
  `text-up`，属于把涨跌红当装饰色用；非本切片判据，未改。
- `AdminStrategyPage.tsx:243` 的 `source === "agent" ? "font-medium text-up" : …` 是来源徽标，非数值涨跌，
  保留现状（已是 token，无 hex）。
- `seal-trend-card.tsx:34` 仍有 `bg-[#ff9f0a]`（炸板橙），不属于涨跌红绿，未纳入。
