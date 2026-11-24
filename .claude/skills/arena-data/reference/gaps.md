# gap 语义：拿不到 ≠ 0

> 唯一事实源：`docs/data-bootstrap.md` §5、`docs/data-source-adapter.md`、
> `docs/event-catalog.md`。这里给判断树与仓库锚点。

## 1. 判断树

```
上游/DB 拿不到这个值
├─ 整个数据源不可用（超时、HTTP 错误、解析失败）
│   → 适配器抛 DataUnavailable → 上层返回 gap（带错误类型）
│   → 不返回 [] 冒充「今天没有」
├─ 单个字段缺失（龙虎榜席位、板块净流入）
│   → 字段 None + 在 level/evidence 里写 gap 名
│   → 不写 0；若产品确实要 0，必须**同时**写 gap，下游先读 gap
├─ 合法空集（非交易日、当日无涨停、板块无成分）
│   → fact=[]，gap 说明原因、as_of 是数据时点
└─ 上游明确给了 0（成交量为 0 的停牌）
    → 存 0；这是观测值，不是缺失
```

判断顺序：**先看返回体里有没有 `gap`**，再决定这个 0/空能不能用。同级 0 与 gap 同时存在时，gap 赢。

## 2. gap 的形态

- 工具返回统一 `{fact, gap, evidence, as_of}`（`docs/mcp-tools.md`）；
- `gap` 可以是 `None`、字符串、或列表；一条 gap 应能回答「哪一步、为什么、下次怎么办」；
- `evidence` 放原始键/字段名/上游代码，不放整段响应；
- 所有落库数据带 `as_of` + `ingested_at`（`docs/time-semantics.md`）。

## 3. 仓库锚点

| 位置 | 行为 |
|---|---|
| `backend/app/marketdata/application/collect_daily_kline.py:9-19` | 头部写清：只补缺、停牌记 `stale_kline`、量级异常记 `volume_unit_suspect`、未收盘不写当日 bar |
| 同文件 `:150` | `securities` 无 active 代码：返回一条 gap「先初始化证券主数据」，**一只都不采** |
| 同文件 `:193` | 单位守卫：量级不对的 bar 不写，报 `volume_unit_suspect`（不猜、不自动 ×100） |
| 同文件 `:224` | 长期无数据的代码按 `stale_kline` 上报，每天不再重试 |
| `backend/app/marketdata/infrastructure/eastmoney.py:168-173` | `_ratio()` 缺值→`Decimal(0)`：**反面教材**，缺字段被写成 0 |
| `backend/app/marketdata/infrastructure/sina.py:112` | 新浪不提供主力净流入：写 `Decimal(0)` + `level.gap="net_inflow_missing"`；下游先读 gap |

## 4. 为什么不能「原样重试」

- 停牌/退市：重试只会每天白烧 `0.9s × N`（`collect_daily_kline.py:224` 的注释）；
- 非交易日：再跑也采不到，浪费上游配额；
- 上游字段缺失：重试不会让字段出现，应改口径或换源（`docs/data-source-port.md` 的降级链）；
- 写坏的 0：重试只会把 0 再写一遍，必须走「识别 gap → 定向补缺」。

## 5. `check-gap.py` 抓什么、漏什么

抓：
- `_dec/_num/_int/_float/_ratio/_to_decimal(...) or 0`；
- 上游 `.get("price|amount|close|net|pct|count|…") or 0`。

漏（改动时自己盯）：
- `try/except` 里默认 `value = 0`；
- SQL `COALESCE(x, 0)`、`SUM(...)` 对空集返回 0；
- `dict.get(k, 0)`、`Counter` 计数器、`sum(初始值)`（不是观测值）；
- 排序键 `key=lambda r: r.x or 0`（不写结果）；
- `analysis` / `trading` / `agent` 等其它域。

白名单：`scripts/baseline-gap.txt`。存量不是「正确」，只是「本片不动」；
清一条要在 PR 里说明，别静默删。

## 6. 排查动作清单

1. 读返回体的 `gap` / `evidence` / `as_of`，先确认是「没采到」还是「真 0」；
2. 查 `RAW_STORE_DIR`（默认 `backend/data/raw`）里当天原始响应，确认上游到底返没返；
3. 查采集日志与调度结果（`docs/collection-schedule.md`），确认任务跑没跑、锁有没有卡；
4. 只有确认是历史缺口，才用 `bootstrap_history --codes ...` 定向补；当日缺口等下一个窗口；
5. 补完用 `SELECT count(*), max(trade_date)` 验证，并确认 `as_of` 是数据时点而非采集时点。
