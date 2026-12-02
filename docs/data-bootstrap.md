---
title: 历史数据回补
aliases: [Data Bootstrap, 历史数据初始化, 回补]
status: stable
updated: 2026-12-02
tags: [doc/spec, domain/marketdata, domain/system]
code_anchor: [backend/scripts/bootstrap_history.py, backend/scripts/sync_marketdata.py, backend/app/marketdata/application/sync_runner.py, backend/app/marketdata/application/collect_daily_kline.py, backend/app/shared/infra/calendar.py, backend/app/main.py]
---

# 历史数据回补（Data Bootstrap）

> 历史行情**不随仓库分发**：初次部署由部署方从公开源自己采一遍。本文说清数据从哪来、
> 要跑什么、跑多久、日常增量靠谁，以及单位约定。

## 1. 为什么不在仓库里带历史数据

- 日线十八个月就有几百万行，三年全市场一千多万行，塞进仓库既拖慢克隆，也让数据口径
  与代码版本脱钩；
- 本项目只依赖公开行情接口（东财 `push2his`，零密钥），任何部署方都能自己回补；
- 回补是**幂等**的：`ON CONFLICT (code, trade_date) DO NOTHING`，只补缺、不覆盖，
  中断、重跑、分批跑都不会写坏已有数据。

## 2. 数据从哪来

| 项 | 值 |
|---|---|
| 端点 | `https://push2his.eastmoney.com/api/qt/stock/kline/get` |
| 参数 | `secid={1 或 0}.{code}`、`klt=101`（日线）、`fqt=0`（**不复权原价**）、`beg/end=YYYYMMDD` |
| 字段 | `fields1=f1..f6`、`fields2=f51..f59`（f51 日期、f52 开、f53 收、f54 高、f55 低、f56 量、f57 额、f58 振幅、**f59 涨跌幅**） |
| 落库 | `kline_daily`，主键 `(code, trade_date)` |

两个容易踩的点：

1. **主列存不复权原价（`fqt=0`）**。`kline_daily` 的 `open/high/low/close` 是真实成交价，
   不随未来分红变化；前复权只作 `adj_*` 派生列。前复权锚定「今天」，除权后同一段历史的值会变，
   分批回补拼起来会前后不一致。
2. **`change_pct` 存比例**：东财 `f59` 给的是百分数（`1.59`），入库前 ÷100 成 `0.0159`。
   全库（后端、MCP、前端）统一用 ratio；存成 `1.59` 会让页面放大 100 倍。
   `f58` 是振幅，别拿错。

## 3. 初次部署：五步，顺序不能换

```bash
cd backend
source .venv/bin/activate          # Windows: .\.venv\Scripts\activate

# 1. 建表
alembic upgrade head
# 2. 交易日历：index_kline 全历史（默认 sh/sz/cyb/kc50/bj50/hs300 六条指数）
python -m scripts.sync_marketdata --what index
# 3. 证券主数据 + 流通股本（写入 securities：上市日 + float_shares）
python -m scripts.sync_marketdata --what float-shares
# 4. 先看要发多少请求、大概多久（不发真实请求）
python -m scripts.bootstrap_history --dry-run
# 5. 真回补：默认 3 年、全市场 active 代码
python -m scripts.bootstrap_history --years 3
```

**为什么第 2、3 步必须排在回补前面**（跳过它们不会报错，只会悄悄采空）：

- `bootstrap_history` 的股票池来自 `securities` 表；表空时 universe 为空，
  `collect_daily_kline` 直接返回 gap、一条都不采
  （`backend/app/marketdata/application/collect_daily_kline.py:141-151`：`securities 里没有 active 代码，先初始化证券主数据`）。
  所以第 4 步 `--dry-run` 要看 `codes_from`：正常是 `"securities"`；显示 `"全市场规模估算"`
  就说明第 3 步没落库（此时 `codes` 是写死的估算值，不是真实股票池），别往下跑。
- 历史交易日来源是 `index_kline` 里出现过的日期（`backend/app/shared/infra/calendar.py:3`）。
  指数日线没采，交易日历就是空表，「昨日」回溯、盘中/盘后判断、采集对齐全部失准。
- 第 3 步的任务名是历史的 `float-shares`，落的是 `securities` 表；`securities` 是同一任务的规范别名
  （`backend/app/marketdata/application/sync_runner.py` 的 `DAILY_TABLE_WHAT`），两个名字只跑一次。

- **耗时**：全市场约 5900 只、一只一个请求、默认 0.9s 节流，**约 1–2 小时**；
  `--dry-run` 按股票数估一个值（`requests` / `estimated_minutes`），不发真实请求。
- **可中断可重跑**：随时 Ctrl-C，重跑只补没写进去的日期；单只失败只记 gap，不中断整轮。
- **只补缺不覆盖**：已有的历史行是权威，回补不会改写它们。

常用变体：

```bash
# 只补指定代码（调试 / 单票补洞）
python -m scripts.bootstrap_history --years 1 --codes 600000,000001

# 放慢或加快节流（默认 0.9 秒）
python -m scripts.bootstrap_history --years 3 --throttle 1.2
```

## 4. 日常增量靠谁

| 触发 | 做什么 |
|---|---|
| 每日 **15:10** `kline-daily` 定时任务（`backend/app/main.py`） | 回补最近 10 天。收盘后当日截面先走东财 `clist` 全市场批量快照（约 60 请求 / 10 余秒，只补库里没有或 0 值占位的票），历史缺口再逐只补（0.9s 节流）；停牌/退市记 `stale_kline` gap，不每天重试 |
| `scripts/sync_marketdata.py --what kline` | 手动跑同一套，最近 30 天窗口（逐只路径，快照只对当日生效） |
| 管理后台「数据健康」`kline_daily` 行 | 按缺失交易日区间回补（最多 10 天，更早的提示人工处理） |

15:10 排在 15:05 的废单/涨停池任务之后，避开抢写；盘中（15:00 前）采集会跳过当日那根
半截 K 线、也不启用批量快照，所以盘中重跑只会补到昨天为止。

## 5. 启动检测（不自动回补）

`backend/app/main.py` 启动时只查一次 `kline_daily` 是否有行：为空打一条 WARNING
（提示跑 `bootstrap_history`），**不会自动开长任务**——一千多万行的采集会让启动看起来卡死。

## 6. 其它历史表的现状

| 表 | 能否自动回补 |
|---|---|
| `kline_daily` | ✅ 本项目自己采（本文） |
| `zt_pool` / `zb_pool` / `dt_pool` / `lhb_record` / `lhb_seat` / `sector_daily` / `index_kline` … | ✅ `sync_marketdata.py` 对应 `--what` |
| `lhb_seat_alias` / `lhb_alias_seat` / `lhb_alias_profile` | ❌ 人工维护的游资别名/画像，上游不提供、无代码路径重建。随仓库 `backend/app/marketdata/infrastructure/lhb_seed.json` 在启动时幂等灌入（`main.py` → `seed_lhb_reference()`，`ON CONFLICT DO NOTHING`，不覆盖控制台人工改动）；别名有新增后重跑 `python -m scripts.export_lhb_seed` 再提交文件 |
| `lhb_seat_stats` / `lhb_stock_stat` / `lhb_market_stat` / `lhb_org` | ⚠️ 由 `lhb_record` + `lhb_seat` 重算（`backfill_lhb_seat_stats.py`）；新环境另有导出时最新一批 `lhb_seat_stats` 随上面的 seed 一起灌入，供采集/重算跑起来之前先有 `grade` 可读 |
| `auction_daily` / `margin_trade_daily` / `market_intraday` / `news` | ❌ 时点快照，上游不提供历史，缺就写 gap |
| `pool_flow` / `overseas_kline` | ⚠️ 有日更生产者（`pool-flow` / `overseas`，见 `docs/collection-schedule.md`），但**不做历史回补**：`overseas` 每次带近 520 根可自愈近期缺口，`pool-flow` 只能按「已落库的池子×成分×资金流」重算当日 |
| `securities` | ✅ `python -m scripts.sync_marketdata --what float-shares`（同一任务的规范别名）；全市场证券主数据 + 流通股本，新股拿到真实上市日才 INSERT |

## 7. 单位与口径速查

| 列 | 单位 |
|---|---|
| `open/high/low/close` | 元（不复权原价） |
| `volume` | **股**（东财给手，入库 ×100） |
| `amount` | 元（东财原值） |
| `change_pct` | **比例**（`0.0159` = 1.59%） |

验证抽样：

```sql
SELECT trade_date, close, volume, amount, change_pct
FROM kline_daily WHERE code = '600000'
ORDER BY trade_date DESC LIMIT 5;
```
