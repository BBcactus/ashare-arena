---
title: 个股相对强度 RS
aliases: [RS, 相对强度, Relative Strength, 相对强度榜]
status: living
updated: 2026-12-11
tags: [doc/reference, domain/marketdata]
code_anchor: [backend/app/marketdata/domain/relative_strength.py, backend/app/marketdata/application/relative_strength.py, backend/app/marketdata/infrastructure/db_relative_strength.py, backend/app/marketdata/api/routes.py, backend/app/agent/api/mcp_server.py, backend/tests/test_relative_strength.py, backend/tests/test_relative_strength_realtime.py, frontend/src/pages/RelativeStrengthPage.tsx, frontend/src/components/market/relative-strength-card.tsx]
---

# 个股相对强度 RS

> **RS = 个股窗口收益 − 基准窗口收益**（单位是「百分点」，0.05 = 跑赢 5 个百分点）。
> 数字由代码算，agent 只读结论；缺数据给 `null` + `gap`，不填 0。

## 1. 为什么有这个指标

涨幅本身不可比：上证 +2% 的日子里一只票 +3% 是跑赢，创业板 +4% 的日子里 +3% 是跑输。
RS 把「个股涨了多少」换成「相对它所在板块 / 大盘多涨了多少」，才能横向排名。
本域只做**算数与排名**，不做选股判断（判断归 agent）。

## 2. 口径（唯一事实）

| 项 | 定义 | 备注 |
|---|---|---|
| 回看窗口 `window` | **交易日数**，不是自然日；常用 20 / 60 两档，允许 1–250 | 交易日历取 `index_kline` 的 `sh` 序列（见 §6 坑 2） |
| 锚点 `anchor_date` | 从最新交易日 T 往前数第 `window` 个交易日 | T 之后（含）不参与，避免未来函数 |
| 个股收益 | `close_T / close_anchor − 1` | 价格用 `kline_daily.close` 原价，**不复权**（与 `change_pct` 同源；除权会让个别票收益失真，见 §7） |
| 板块基准 | 该板块**成分股收益的算术平均**（等权），剔除窗口内无收益的成员 | 等权 ≠ 流通市值加权：后者会被一只权重大票绑住 |
| 指数基准 | `index_kline` 同窗口收益，指数代码 `hs300`/`sh`/`sz`/`cyb`/`kc50`/`bj50` | 默认 `hs300`（A 股全市场最常用的对照） |
| 超额 `rs` | `stock_return − benchmark_return`，保留 4 位 | 量的含义是**差值**，不是比值；让它可加可比、不会因为基准接近 0 而爆炸 |
| 分位 `rs_percentile` | 同一响应内**有效 RS 样本**的经验 CDF：`count(rs ≤ x) / N` | 5,570 只票里 0.94 表示跑赢 94% 的票 |
| 位次 `rank` | 同一响应内 RS **降序**名次（1 = 最强），同值按 `code` 升序 | 与列表 `direction` 无关；`null` 不占位 |

**个股所属行业怎么定**：一只票在 `sector_member` 里通常同时属于 3 个 `kind=industry`
板块（申万一级/二级/三级）。默认取**成分股最多的那个**（= 一级行业）；并列取 `board_code` 升序。
理由：最细一级可能只有 1–2 只成分，拿它当基准会退化成「自己跟自己比」，RS 恒等于 0。

### 2.1 盘中实时口径（item 490）

盘后/非交易时段**完全沿用上面的日线口径**；只有同时满足下面三条时才切实时截面：

1. 墙钟在**连续竞价**内（09:30–11:30 / 13:00–14:57），且当天是交易日；
2. 个股实时源（东财 `clist/get` 全市场批量，复用 `get_live_screen_quotes`）整批可用：
   `failed_batches == 0`、报价时点落在当天且不超过 3 分钟、当日截面覆盖率 ≥ 80%；
3. `kline_daily` 的最新交易日 ≤ 今天（库里的日线比墙钟还新说明在补数/时钟回拨，不做实时）。

实时截面下：

| 项 | 实时 | 回退 |
|---|---|---|
| `close_T` | 最近一次实时价；`trade_date` = 今天 | 无实时价（停牌/上游未返回）→ 该股用最后一根日线，`stale=true` |
| 锚点 | 交易日历把**今天补进去**再往前数 `window` 个交易日（比日线锚点前移一天，保证窗口仍是 `window` 天） | 锚点日永远是历史日线，不掺实时价 |
| 指数基准 | 六个基准的实时点位（`hs300/sh/sz/cyb/kc50/bj50`，走 `IndexQuoteCache` 10s 缓存，失败时最多用 120s 宽限旧值） | 指数实时点位拿不到 → 该基准回退 `index_kline`（个股分位/位次不受影响，`realtime` 仍按个股截面） |
| 板块基准 | 成分股里**有实时价**的成员等权；`stale` 成员不参与平均（样本不足不摊 0） | — |
| 分位/位次 | 只在**非 stale** 的实时票上算一次截面；stale 票 `rank`/`rs_percentile=null` | 日线截面算法不变 |
| `as_of` | 全市场报价里最晚的 `as_of`（不是 15:00 收盘时刻） | `max(交易日 15:00, 最后入库时刻)`，与原来一致 |
| `fact.realtime` | `true` | `false` |

实现上，`WindowClosesSnapshot.realtime/as_of` 标记截面来源，`WindowCloses.stale` 标记单只票是否
回退了日线。榜单 `fact.items[]` 每项带 `stale`，`valid_count` / `population` **不含** stale 票
（它们进 `missing_count` 并沉底）。

**为什么整批回退而不是逐只混用**：分位与位次是「同一个截面」的相对量。页级失败或上游只回
一小撮时，缺的票会被误判成停牌，分位分母就错了——所以宁可整批用上一交易日日线，也不拼一个
残缺的实时截面。停牌股（上游明确无价）是另一回事：它们留在截面里标 `stale`，但不进分位。

**已知边界**：实时截面的 universe 仍是「上一交易日有日线」的票；今天复牌、但 T-1 没有日线的
股票，要等明天日线落库后才进榜单（单票查询会回退它自己的最后一根日线并标 `stale`）。
实时价是**不复权**的现价，与日线口径一致；除权日盘中 RS 会短暂失真，收盘后日线口径自愈。

## 3. 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/market/relative-strength/{code}?window=&benchmark=&sector=` | 单只个股：收益 + 基准 + RS + 分位 + 位次 |
| GET | `/market/relative-strength-ranking?window=&benchmark=&sector=&direction=&page=&page_size=` | 榜单：全市场或指定板块，服务端分页 |

参数：

- `window`：1–250，默认 20（越界 422）。
- `benchmark`：`hs300`（默认）/`sh`/`sz`/`cyb`/`kc50`/`bj50`/`sector`；非法值 422。
- `sector`：板块代码（`BK0475` 这类，industry 或 concept 都收）。给了 `sector` 时**基准就是该板块等权**，`benchmark` 只剩标签意义；单票接口还要求该股属于这个板块，否则 422。
- `direction`：`desc`（默认）/`asc`，只影响列表顺序，不影响 `rank`。
- `page`/`page_size`：标准分页信封，`page_size` 默认 50、上限 200。

返回（单票 `fact`，榜单 `fact.items[]` 同结构）：

```json
{
  "code": "600519", "name": "贵州茅台", "window": 20,
  "trade_date": "2026-11-24", "anchor_date": "2026-10-27",
  "close": "1460.000", "anchor_close": "1355.900", "stock_return": "0.0768",
  "benchmark": "hs300", "benchmark_label": "沪深300",
  "benchmark_return": "-0.0212", "benchmark_sample": null, "benchmark_missing": null,
  "sector_code": null, "sector_name": null,
  "rs": "0.0980", "rs_percentile": "0.9377", "rank": 348, "population": 5570,
  "stale": false, "realtime": false,
  "benchmark_trade_date": "2026-11-24", "benchmark_anchor_date": "2026-10-27"
}
```

盘中实时请求里 `realtime=true`、`trade_date` 是当天、`as_of` 是报价时点；无实时价的停牌股
`stale=true` 且 `rank`/`rs_percentile=null`（见 §2.1）。

`benchmark=sector` 时 `sector_code`/`sector_name` 有值，且 `benchmark_sample`（参与平均的成分数）
与 `benchmark_missing`（成员里窗口内没有收益的只数）说明基准的样本底盘——样本很小（<5）时
RS 的参考价值要打折，agent 自己判断。

榜单 `fact` 另有：`universe_count`（参与排名的票数）/`valid_count`（有 RS 的票数）/
`missing_count`（无 RS 或实时截面里 stale 的票数）/`direction`/`realtime`/`count`/`pagination`/
`truncated`/`page_note`。`count == pagination.total == universe_count`。

## 3.1 谁在用：前端两面 + agent 工具

| 面 | 入口 | 行为 |
|---|---|---|
| 用户端榜单 | `/market/relative-strength`（行情页导航「相对强度」） | 窗口 20/60、基准 7 档、方向强→弱/弱→强、服务端分页；行点击进个股详情。列不做本地排序——排序方向走 `direction`，分位/位次始终相对全市场，不把一页 50 只当全市场。 |
| 用户端个股 | 个股详情「相对强度」卡 | 窗口/基准可切；显示 RS、位次、分位、个股/基准收益与所属行业。停牌显示「停牌」且位次写「不参与」，不补 0。 |
| agent | MCP `relative_strength_get`（`docs/mcp-tools.md` §三之四） | **一工具两粒度**：给 `code` 看单票，省略 `code` 看榜单；参数与 REST 一一对应。 |

前端的 RS 一律显示成 `+9.80pp`（百分点），不写成 `%`——后端口径是百分点差，写成百分比会被读成涨幅。

## 4. 边界（都返回 `null` + `gap`，不填 0）

| 情况 | 表现 | gap 前缀 |
|---|---|---|
| 停牌 / 当日没成交 | 日线截面：不在当日截面 → 用**它自己最后一根日线**当 T 反推窗口；实时截面：留在截面里但 `stale=true`、按最后一根日线算收益；两种都 `rank`/`rs_percentile=null` | `relative_strength.stale` |
| 新股 / 上市不足窗口 | `rs=null`，`anchor_close=null` | `relative_strength.insufficient_history` |
| 无行业归属（非 A 股、退市、`sector_member` 未覆盖） | `benchmark=sector` 时 `benchmark_return=null`、`rs=null`；换指数基准仍可用 | `relative_strength.no_benchmark` |
| 本地没有该票日线 | `fact=null` | `relative_strength.no_data` |
| 交易日历不足 `window` 天 | `fact=null`（榜单同理） | `relative_strength.insufficient_history` |
| 榜单筛完没有一只可比 | `fact=null` | `relative_strength.empty` |

停牌票的 `stock_return` **照算**（用最后成交价对锚点），不当作 0%——那样会让停牌票跑到榜尾
并污染分位；`stale=true` 是给调用方的止损线。

## 5. 数据来源与依赖

- `kline_daily`（全市场日线，原价）：当日截面 + 锚点收盘；
- `index_kline`（6 个指数日线）：指数基准，同时是**交易日历**来源；
- `sector_member` + `sector_meta`：行业归属（`kind='industry'`）与板块成分；
- `securities`：名称、板块属性；
- 盘中实时（可选）：东财 `clist/get` 全市场批量报价（`get_live_screen_quotes`，进程内 10s
  缓存 + single-flight）+ 六个指数的实时点位（`IndexQuoteCache`）。两者都不可用时整条链路
  原样走上面的日线读法，不写库。

只读，不采数据、不写库，不需要迁移；实时源也只是**读**上游，不落 `kline_daily`/`index_kline`。

## 6. 性能（2026-11-24 实测，5576 只票 / 两档窗口）

单次榜单请求的固定开销（无 N+1，一次取全截面后在内存里算；以下均为 2026-11-24 本机真库实测，
含 HTTP 的端到端值来自 ASGI 测试客户端，不含网络）：

| 步骤 | 耗时 |
|---|---|
| `market_window_closes`（一次 SQL 取 T 截面 + 各窗口锚点收盘，5,575 行） | 66–71ms |
| `industry_memberships`（16,986 行板块→成分） | 44ms（连接池并发抢连接时 210ms） |
| `index_window_closes`（指数区间收益） | 2–4ms |
| 收益 / 等权 / 超额 / 分位 / 位次（Python，5,575 只） | 5–45ms |
| **端到端：榜单 20 日 / hs300** | **121ms** |
| **端到端：榜单 60 日 / hs300** | **682ms**（首次触达 60 日锚点的冷页缓存） |
| **端到端：单票 20 日（指数 / 板块基准）** | 258ms / 330ms（进程内首跑，冷连接） |

SQL 形状（关键）：

```sql
with a0 as (select code, close from kline_daily where trade_date = :a0),
     a1 as (select code, close from kline_daily where trade_date = :a1)
select n.code, n.close, n.ingested_at,
       coalesce(a0.close, (select b.close from kline_daily b
                            where b.code = n.code and b.trade_date < :a0
                            order by b.trade_date desc limit 1)) as close_0,
       coalesce(a1.close, (select b.close from kline_daily b
                            where b.code = n.code and b.trade_date < :a1
                            order by b.trade_date desc limit 1)) as close_1
from (select code, close, ingested_at from kline_daily where trade_date = :t) n
left join a0 using (code) left join a1 using (code) join securities s on s.code = n.code
```

- 锚点日有成交的票走 index-only 的 `a0`/`a1`；只有停牌票才执行 `coalesce` 里的回退子查询，
  所以 5,576 行里真正扫历史的是个位数。
- **不要**用 `distinct on (code) ... order by code, trade_date desc` 取全市场锚点：实测
  120s 不返回（全表扫描）。
- **不要**用 `where trade_date >= 锚点 group by code + array_agg`：34 万行聚合 ≈ 400ms，比上面慢 3–10 倍。

盘中实时路径额外多一次上游全市场批量报价（clist 分页，约 1–3s，视网络），进程内 10s TTL
缓存让同一时间窗内的单票 + 榜单共享一份；命中缓存时只多一次锚点前移的 SQL，热库仍在百毫秒级。
锚点前移不增加查询复杂度（只是 `:a0…` 的日期各早一天）。

## 7. 已知局限（不改就是不改）

- **不复权**：窗口内除权的票（送转、分红）收益会被低估或高估。`kline_daily` 有 `adj_*`/`hfq_*`
  派生列，但混用会让 RS 与 `change_pct`/排行口径不一致；要改就整体换口径，别只改一处。
- **等权板块基准**：大市值板块的基准容易被小票带偏；流通市值加权是备选口径，未实现。
- **极端值照实输出**：模拟盘种子数据里出现过 `rs=3.40`（8.21 → 35.05）。RS 不做缩尾，
  榜单用它排序会出这种情况——是不是脏数据由调用方按 `close`/`anchor_close` 自行判断。
- **概念板块不作默认基准**：概念可重叠、题材轮动快，只支持显式 `sector=` 指定。
- **未做行业中性化**：RS 已经是「对行业超额」，再中性化会变成「对行业超额的行业均值超额」，
  与常见用法不符，暂不提供。

## 8. 落地与测试

- 前端：`frontend/src/pages/RelativeStrengthPage.tsx`（榜单）+ `frontend/src/components/market/relative-strength-card.tsx`（个股卡，含 `formatRelativeStrength` 的 `pp` 口径）。
- MCP：`backend/app/agent/api/mcp_server.py` 的 `relative_strength_get`，分支测试在 `backend/tests/test_mcp_tools_inventory.py::test_relative_strength_get_branches`。
- 纯函数：`backend/app/marketdata/domain/relative_strength.py`（收益/等权/超额/分位/位次/一级行业判定）
- 用例：`backend/app/marketdata/application/relative_strength.py`（`GetRelativeStrength` / `GetRelativeStrengthRanking`）
- 仓储：`backend/app/marketdata/infrastructure/db_relative_strength.py`（实现 `RelativeStrengthPort`）
- 路由：`backend/app/marketdata/api/routes.py`（`/relative-strength-ranking` 必须定义在 `/relative-strength/{code}` 之前）
- 测试：`backend/tests/test_relative_strength.py`（口径单测 + 假 port 边界 + 真库接口契约）、
  `backend/tests/test_relative_strength_realtime.py`（盘中实时：clock 判定 / 报价陈旧与跨日拒绝 /
  stale 覆盖 / 锚点前移 / 盘后回退日线）

相关：[glossary](glossary.md) · [api-reference](api-reference.md) · [data-model](data-model.md) ·
[time-semantics](time-semantics.md)（交易日历） · [tool-descriptions](tool-descriptions.md)（若将来做成 MCP 工具，描述按七段模板写）
