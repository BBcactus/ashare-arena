---
title: 选股形态筛选
aliases: [Pattern Screening, 形态筛选, 选股条件, 技术选股]
status: stable
updated: 2026-11-24
tags: [doc/reference, domain/analysis]
code_anchor: [backend/app/analysis/domain/patterns.py, backend/app/analysis/application/pattern_screen.py, backend/app/analysis/infrastructure/pattern_repository.py, backend/app/analysis/api/routes.py]
---

# 选股形态筛选（analysis，只读）

> 把 agent 每天翻日线的常见形态写成**可复用查询**：条件名 → 谓词，REST 一次返回
> 「代码 / 名称 / 所在板块 / 命中原因」。数字归工具，选不选归 agent。
>
> 接口：`GET /api/v1/analysis/patterns`。只读，不写库，不新增迁移，不改采集。

## 1. 为什么是纯函数，不是 SQL

选的是**纯函数谓词 + 一次装窗口**，不是把每个条件翻译成一段 SQL：

1. **条件共享同一份窗口**。全市场 5,500+ 只、最多 60 根日线，一次查询装进内存（约
   3–17 万行），所有条件复用；若按条件拼 SQL，6 个条件就是 6 次全表扫描。
2. **组合不生成 SQL**。`conditions=above_ma5,volume_breakout&match=all|any` 只是在
   Python 里对同一组命中做 AND/OR，不需要动态拼 WHERE，也就没有注入面和「参数组合
   爆炸」。
3. **口径可精确单测**。每个谓词是 `PatternContext -> ConditionResult` 的纯函数，
   正例/反例/边界（新股窗口不足、停牌、等号）不需要真库。
4. **可注册扩展**。加条件只在 `domain/patterns.py` 实现函数并 `_build_registry()`
   注册，路由、分页、排序、命中原因全部自动复用。

代价是内存与 Python 侧遍历；当前全市场一次 0.6–2.6s（见 §7），对按需筛选可接受。
如果将来要扫全历史做回测式批量筛选，应改成 SQL/列存，而不是把本接口的窗口无脑加大。

## 2. 数据口径与「不使用未来数据」

- 数据源：`kline_daily` **不复权**日线（`open/high/low/close/volume/amount/change_pct`）
  + `zt_pool` 涨停事实（`limit_days` = 连板数）+ `securities`（名称/市场/板块）。
- `as_of` = 所筛交易日的 15:30（日线当日定格），口径常量 `KLINE_READY` 在
  `backend/app/shared/kernel/time.py`。
- **窗口只取 `trade_date <= as_of` 的日线**；`bars[0]` 必须是 as_of 当日，否则该票
  当日停牌/无数据，不进入候选。
- 均线按该股**最近 N 根日线**算（停牌日没有 bar，自然跳过，不把停牌日当 0 成交）。
- 放量比较的「N 日均量」**不含当日**（否则当日巨量会把自己的基准抬高）；新高比较的
  「W 日」也**不含当日**，只和之前的收盘比。
- `first_yin` 的涨停事实只看到**前一交易日**；`pullback_to_ma` 的涨停事实截至前一
  交易日（当日涨停不属于「回踩」）。所有查询都带 `trade_date <= as_of` 的边界。
- 不复权价的已知缺陷：除权/除息日前后 `close` 会跳变，均线可能瞬间「站上/跌破」；
  这是沿用现有 K 线读路径的口径（`adj_close` 盘中/当日不可用），见 §8。

### 成交量单位归一（2026-11-20 真实缺陷）

2026-11-20 全市场 `kline_daily.volume` 被按**手**写入（= 股 / 100），其余日期是股。
筛选的放量条件直接读原始值会把当日均量算小 100 倍。读路径统一做归一：

```text
if amount 存在 and volume > 0 and volume * close < amount * 0.02:
    volume *= 100   # 该行按手入库，恢复成股
```

只修「明显是单位错」的行（正常行 `volume*close ≈ amount`，比值约 1）；`amount` 缺失
时不猜。响应里的 `fact.volume_unit_fixed_bars` 给出本次修复的根数（2026-11-24 窗口
含 11-20 时为 5,572 根），不静默改数。上游采集未改，这是读路径的兜底，已在 changelog
登记；根因修复另开切片。

## 3. 条件清单与口径

`conditions` 逗号分隔，可重复传；去重、未知条件 422。默认 `match=all`（AND）。

| 条件名 | 命中口径 | 参数（默认） | 窗口不足（新股/停牌） |
|---|---|---|---|
| `above_ma5` | 当日收盘 ≥ 5 日简单均线（含当日），**相等算站上** | — | 不足 5 根 → `insufficient` |
| `above_ma10` | 同上，N=10 | — | 不足 10 根 |
| `above_ma20` | 同上，N=20 | — | 不足 20 根 |
| `volume_breakout` | 当日成交量 ≥ M × 前 N 日均量，**且** 当日收盘 > 前 W 日最高收盘 | `vol_ratio=2.0`、`vol_window=5`、`high_window=20` | 不足 `max(N+1, W+1)` 根；前 N 日均量为 0 → `insufficient` |
| `first_yin` | 前一交易日 `zt_pool.limit_days ≥ min_limit_days`，且当日 **收盘 < 开盘**（阴线） | `min_limit_days=1` | 上一根不是上一交易日（停牌/缺数据）→ `insufficient` |
| `pullback_to_ma` | 最近 N 个交易日内有过涨停（`limit_days ≥ min_limit_days`），当日 **最低 ≤ M 日均线 ≤ 收盘**（回踩不破） | `pullback_days=10`、`pullback_ma=5`、`min_limit_days=1` | 不足 M+1 根日线 → `insufficient` |

口径细节：

- **站上均线**：`close >= mean(close 最近 N 根)`，等号命中。不复权价，见 §2。
- **放量新高**：先判量（`ratio + 1e-9 >= vol_ratio`，等号命中），再判价
  （`close > max(前 W 根 close)`，**相等不算新高**）。命中原因同时给出量比与前高。
- **首阴**：`min_limit_days=1` 遵循 glossary 的「涨停后第一个收阴线的交易日」；
  要严格的「二板及以上之后首阴」传 `min_limit_days=2`（本机 11-24 为 5 只，默认
  口径 67 只）。阴线用 `close < open`，不看涨跌幅。
- **回踩**：`low <= MA <= close` 才算「触及但收盘不破」；收盘跌破均线不算。
  回踩窗口内只要有涨停即可，不要求是最近一次涨停；当日涨停不参与判定。
- 所有条件都不判 ST/退市/流动性；`universe` = 当日有日线且在 `securities` 里
  `status='active'` 的股票。要排除 ST 由调用方按 `name`/`is_st` 自行过滤（后续可加
  `exclude_st` 参数，当前不扩面）。

## 4. 组合、排序、分页

| 参数 | 取值 | 默认 | 说明 |
|---|---|---|---|
| `conditions` | 逗号分隔条件名 | 必填 | 未知/空 → 422 |
| `trade_date` | `YYYY-MM-DD` | 库内最新日线日 | 规范名；`date` 为历史别名，二者同时给且不一致 → 422（`resolve_trade_date`） |
| `match` | `all` / `any` | `all` | `all`=全部命中，`any`=任一命中 |
| `sort` | `change_pct` / `volume_ratio` / `amount` / `close` / `hit_count` / `code` | `change_pct` | 空值恒排最后 |
| `direction` | `asc` / `desc` | `desc` | 同值按代码升序，分页稳定 |
| `page` | ≥1 | 1 | 越界页收敛到最后一页 |
| `page_size` | 1–200 | 50 | 信封带 `truncated` / `page_note` |
| `vol_ratio` | 1–20 | 2.0 | 放量倍数 M |
| `vol_window` | 1–60 | 5 | 均量窗口 N |
| `high_window` | 1–60 | 20 | 新高窗口 W |
| `pullback_days` | 1–60 | 10 | 回踩前的涨停回看窗口 |
| `pullback_ma` | 1–60 | 5 | 回踩均线 M |
| `min_limit_days` | 1–10 | 1 | 首阴/回踩要求的连板数下限 |

响应是统一信封 `{code,message,data}`，`data` 为 `{fact,gap,evidence,as_of}`（同
`/analysis/candidates`）。`fact` 关键字段：

```json
{
  "trade_date": "2026-11-24",
  "conditions": ["above_ma5", "volume_breakout"],
  "match": "all",
  "sort": "change_pct",
  "direction": "desc",
  "options": {"vol_ratio": 2.0, "vol_window": 5, "high_window": 20,
              "pullback_days": 10, "pullback_ma": 5, "min_limit_days": 1},
  "universe_count": 5575,
  "insufficient_history_count": 24,
  "volume_unit_fixed_bars": 5572,
  "items": [{
    "code": "300550", "name": "和仁科技", "market": "创业板", "board": "软件开发",
    "close": 16.8, "change_pct": 0.0998,
    "volume_ratio": 2.86, "amount": 123456789.0, "hit_count": 1,
    "hits": [{"condition": "volume_breakout",
              "reason": "量比 2.86 倍 ≥ 2（前 5 日均量 857 万股），收盘 16.80 创 20 日新高（前高 14.27）"}]
  }],
  "count": 14,
  "pagination": {"page": 1, "page_size": 50, "total": 14, "total_pages": 1},
  "truncated": false,
  "complete": true,
  "page_note": "本页 14 条 / 共 14 条（第 1/1 页）；已返回全部。"
}
```

- `gap` 非空时不返回 `items`：库内完全无日线 → 提示先回补；指定日无日线 → 提示可能
  非交易日/当日未采集，并在文字里给库内最新交易日（不拿别的日期冒充）。
- `insufficient_history_count` 是**有条件的窗口不足**股票数（不是全市场新股数）：
  这些票不参与该条件的命中判定，避免把「数据不够」当成「不满足」。
- `board` 来自 `securities.board`（细分板块，如「软件开发」）；空则 `null`，不编造。

## 5. 如何新增一个条件

1. 在 `backend/app/analysis/domain/patterns.py` 写 `_evaluate_xxx(ctx, opts)`：
   窗口不足返回 `INSUFFICIENT`，未命中返回 `MISS`，命中返回 `_hit("可读原因")`。
2. 在 `_build_registry()` 注册 `ConditionSpec(name, title, definition, required_bars, evaluate)`；
   `required_bars` 告诉用例该装多少根。
3. 若需要新参数，在 `PatternOptions` 加默认值 + 在 `validate_options` 加范围；路由加
   Query 别名（全部带上下限），并同步本文件 §3/§4。
4. 补正例/反例/边界测试（`backend/tests/test_pattern_screening.py`），并跑门禁。

不要在路由或仓储里写条件分支；条件是领域知识，仓储只管装数据。

## 6. 测试与门禁

- `backend/tests/test_pattern_screening.py`：
  - 6 个条件各正例/反例；等号边界（收盘=均线、量比=阈值）、新高「相等不算」；
  - 新股窗口不足、停牌导致上一根不是上一交易日；
  - 组合 `all`/`any`、排序空值最后、分页信封、未知条件/参数 422、gap 分支；
  - 真库不变量：归一后每根有成交额的日线满足 `0.5 ≤ volume/(amount/close) ≤ 2.0`，
    且 2026-11-20 窗口的 `volume_unit_fixed_bars > 0`。
- 门禁：`pytest -q`、`ruff check app tests`、仓库根 `python scripts/check_docs.py`。

## 7. 真库实测（2026-11-24，全市场）

`universe=5,575` 只（当日有日线且在 `securities` active；`kline_daily` 当日 5,576 行，
1 只无 active 证券记录）。各条件单独跑（含装窗口 + 计算，未含 JSON 序列化）：

| 条件 | 命中 | 窗口不足 | 用例耗时 |
|---|---:|---:|---:|
| `above_ma5` | 1,416 | 3 | 0.70s |
| `above_ma10` | 531 | 11 | 1.02s |
| `above_ma20` | 540 | 23 | 2.14s |
| `volume_breakout` | 14 | 24 | 2.08s |
| `first_yin` | 67 | 6 | 0.64s |
| `pullback_to_ma`（10 日 / MA5） | 66 | 2 | 1.05s |

参数敏感：`first_yin` 的 `min_limit_days=2` → 5 只、`=3` → 2 只；
`pullback_to_ma` 的 MA10 → 45 只、MA20 → 28 只。

组合：`above_ma20,volume_breakout`（`all`）14 只，`any` 544 只。

ASGI 端到端（含 FastAPI 校验、分页与 JSON 序列化）0.80–2.62s；首轮冷查询装 30 根
窗口（约 16.7 万行）2.84s，`volume_unit_fixed_bars=5,572`。耗时随窗口根数近似线性，
`above_ma5`/`first_yin` 只装 6 根，明显更快。

## 8. 已知限制与后续

- **不复权除权跳变**：均线在除权日附近可能失真；等 `adj_close` 当日可用后，可改成
  「复权价算形态、原价算涨跌停」的双口径（需要先修派生列采集）。
- **成交量单位**：2026-11-20 按手入库已读路径归一，但根因在上游采集，需另开切片修
  采集并回补；本接口的 `volume_unit_fixed_bars` 是临时可观测信号。
- **ST/退市/流动性**：当前不默认过滤；如需「排除 ST」应加显式参数，不在谓词里偷偷改
  universe。
- **首阴的「连板」口径**：默认 1 板（glossary 的「涨停后」），严格连板用
  `min_limit_days=2`；不要新增同义条件名。
- **性能**：全市场窗口装内存适合按需筛选；批量历史扫描应下沉 SQL/列存，不能靠调大
  `page_size` 或窗口硬扛。
