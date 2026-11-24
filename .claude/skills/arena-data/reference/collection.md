# 采集链、初始化顺序、新增数据源落点

> 唯一事实源：`docs/data-bootstrap.md`（初始化）、`docs/collection-schedule.md`（调度）、
> `docs/data-source-port.md` / `docs/data-source-adapter.md`（新增数据源）。

## 1. 初始化五步（顺序不能换）

```bash
cd backend
python -m alembic upgrade head
python -m scripts.sync_marketdata --what index          # ① 交易日历（index_kline）
python -m scripts.sync_marketdata --what float-shares   # ② securities + 流通股本
python -m scripts.bootstrap_history --dry-run           # ③ 看 codes_from
python -m scripts.bootstrap_history --years 3           # ④ 回补日线（约 1–2 小时）
```

为什么换序会安静失败：

- ② 之前 `securities` 是空表。`collect_daily_kline` 的股票池为空时**不报错**，
  只返回一条 gap（`backend/app/marketdata/application/collect_daily_kline.py:150`），
  于是回补「成功」但一行没写；
- ① 之前 `index_kline` 空，`TradingCalendar` 会抛 `NoTradingDayError: 交易日历为空`；
- ③ 的 `--dry-run` 在 `securities` 空时打印的是**全市场估算值**（约 5900 只），
  看起来「有代码」，实际没落库。判断依据是 `codes_from`：
  - `"securities"` = 主数据已落库；
  - `"全市场规模估算"` = 读库失败/空表，先回 ②（`backend/scripts/bootstrap_history.py:73,89`）。

验证：

```bash
cd backend
python -m alembic -c alembic.ini current
# psql -h 127.0.0.1 -U ashare_arena_app -d ashare_arena
SELECT count(*) FROM index_kline;      -- > 0
SELECT count(*) FROM securities;       -- ≈ 5900
SELECT count(*) FROM kline_daily;      -- 千万级
SELECT max(trade_date) FROM kline_daily;
```

## 2. 日常增量与回补

| 场景 | 命令 | 说明 |
|---|---|---|
| 补指定代码 | `python -m scripts.bootstrap_history --codes 600000,000001` | 只补缺口，`ON CONFLICT DO NOTHING` |
| 限速 | 追加 `--throttle 1.2` | 单只约 0.9s，5900 只很慢 |
| 漏了几天 | `python -m scripts.bootstrap_history --years 1` | 只补缺失，不重写已有 |
| 当日日线 | 等 15:10 `kline-daily` 任务 | 当日截面走批量 `clist`，不要手写 bar |
| 外盘/两融 | `--what overseas` / `--what margin` | 只取上游最新，不历史回补 |

**不可回补**（缺就 gap，不要硬造）：`auction_daily`、`margin_trade_daily`、
`market_intraday`、`news`、`pool_flow` / `overseas_kline` 的历史段。

## 3. 采集链代码

| 层 | 位置 | 职责 |
|---|---|---|
| 脚本入口 | `backend/scripts/sync_marketdata.py`、`bootstrap_history.py` | 手动/CI 触发 |
| 编排 | `backend/app/marketdata/application/sync_runner.py` | `ALL_WHAT` / `EXTRA_WHAT` / `DAILY_TABLE_WHAT` / `KLINE_WHAT`，任务去重与结果 |
| 日线 | `backend/app/marketdata/application/collect_daily_kline.py` | 当日批量快照 + 历史逐只补缺 + 单位守卫 |
| 采集 | `backend/app/marketdata/application/sync.py`、`sync_extras.py`、`sync_securities.py`、`trading_dates.py` | 分表采集 |
| 适配器 | `backend/app/marketdata/infrastructure/{eastmoney,tencent,sina,ths}.py` | 端点、字段映射、降级 |
| 组合根 | `backend/app/marketdata/infrastructure/container.py`、`registry.py` | 装配与源选择 |

调度时间（详见 `docs/collection-schedule.md`）：15:05 三池 → 15:06 强势股/涨停原因 →
15:07 情绪 → 15:10 日线 → 15:15 主数据/股本 → 15:20 个股资金流 → 15:40 板块资金流 →
16:00 板块成分 → 16:10 龙虎榜；竞价任务 09:25:05 在 5 分钟窗口内跑一次。

## 4. 新增数据源的落点

1. **domain**：在 `backend/app/marketdata/domain/ports.py` 定义/复用 Protocol；
   返回领域模型（带 `as_of` + `ingested_at`），失败不在这里兜底；
2. **infrastructure**：复制 `template.py` 写 Adapter，失败抛 `DataUnavailable`；
   在 `registry.py` 注册，源名进 `settings`（`MARKETDATA_SOURCE` / `MARKETDATA_FALLBACK_SOURCES`）；
3. **application**：在 `sync_runner` 或对应 `sync_*.py` 里编排，写库前做单位/时点校验；
   新表要进调度（`docs/collection-schedule.md`）与数据健康看板；
4. **api**：需要暴露给前端/MCP 时，走 `marketdata/api/`，返回 `{fact, gap, evidence, as_of}`；
5. **测试**：`tests/test_adapter_conformance.py` 钉 Port 签名；解析器补字段级单测（含缺字段→gap）；
6. **文档**：`docs/data-source-inventory.md`（端点/坑）、`docs/data-model.md`（新表）、
   `docs/changelog.md`（落地记录）。

依赖方向：`api → application → domain ← infrastructure`；domain 不 import 框架/适配器。
