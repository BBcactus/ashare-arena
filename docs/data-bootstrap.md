---
title: 历史数据回补
aliases: [Data Bootstrap, 历史数据初始化, 回补]
status: stable
updated: 2026-12-21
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
- 回补是**幂等**的：写入走 `upsert_kline_daily` 默认的 `ON CONFLICT (code, trade_date)
  DO UPDATE SET amount=excluded.amount WHERE kline_daily.amount IS NULL AND
  excluded.amount IS NOT NULL`——只补缺、只回填已有行里为 NULL 的成交额，
  **不覆盖已存在的 OHLC/volume/其他列**，中断、重跑、分批跑都不会写坏已有数据。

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

**`--force` / `--no-force`**：默认 `--force`（旧伤库修复）。force 时**不看库内 `latest`**，
整个 universe 每只都逐只重拉 `[beg, end]`——旧伤库的形状是「每只只有当天一行、`latest == end`」，
按 `latest < end` 过滤会让 force 也补不到任何历史。写入按 `(code, trade_date)` 幂等，重拉不重复；
这是一次性修复，会重拉全市场（约 1–2 小时）。中途 Ctrl-C 或单次预算截断后重跑**从队列头重新开始**
（不记忆进度），已写的行幂等跳过。日常增量/排查用 `--no-force` 保留「只差当天由快照补」的优化。

## 4. 日常增量靠谁

| 触发 | 做什么 |
|---|---|
| 每日 **15:10** `kline-daily` 定时任务（`backend/app/main.py`） | 回补最近 10 天。收盘后当日截面先走东财 `clist` 全市场批量快照（约 60 请求 / 10 余秒；`repair_zero` 只修复库里没有、或 `volume=0 / amount 为 NULL 或 0 / close=0` 的坏占位行），历史缺口再逐只补（0.9s 节流）；停牌/退市记 `stale_kline` gap，不每天重试 |
| `scripts/sync_marketdata.py --what kline` | 手动跑同一套，最近 30 天窗口（逐只路径，快照只对当日生效） |
| 管理后台「数据健康」`kline_daily` 行 | 按缺失交易日区间回补（最多 10 天，更早的提示人工处理） |

15:10 排在 15:05 的废单/涨停池任务之后，避开抢写；盘中（15:00 前）采集会跳过当日那根
半截 K 线、也不启用批量快照，所以盘中重跑只会补到昨天为止。

> **当日快照只补「当天这一根」**（issue #240）：收盘后 `beg < end == today` 时，快照不会再
> 把所有票标成「历史已到 end」。空库/历史不全的票仍会进入逐只回补队列；只有「历史已到
> 上一交易日、只差当天」的票才由快照直接补齐，不重复请求。`--throttle` 也会真的传给
> collector（此前只用于 dry-run 估算）。快照不可用的非快照分支（历史回补 / 盘中 / 快照故障）
> 只排队 `latest < end` 的票——`latest` 已到 `end` 的票**不再逐只重拉**（旧行为每轮把几千只
> 已齐代码再请求一遍、换回 0 行新数据）。`CollectDailyKline` 还有一个程序参数
> `refresh_current=True` 能把已齐票排到队尾，但它**只对非快照路径生效**（历史回补 / 盘中 /
> 快照故障）；收盘后走快照分支时它是静默无效的，所以 `bootstrap_history` 不再暴露
> `--refresh-current` 开关——回补一律用默认的 `--force`（整个 universe 重拉，本身就是全量刷新）。
> 无论哪条路径，写入都是 `upsert_kline_daily` 默认的
> `ON CONFLICT (code, trade_date) DO UPDATE SET amount=excluded.amount WHERE kline_daily.amount IS NULL AND excluded.amount IS NOT NULL`：
> 只补已有行里 NULL 的成交额，**不会覆盖已存在的 OHLC/volume/其他列**（要改已有值请走
> 专门的数据修复）；force 分支整个 universe 按代码排序。

## 5. 启动检测（不自动回补）

`backend/app/main.py` 启动时只查一次 `kline_daily` 是否有行：为空打一条 WARNING
（提示跑 `bootstrap_history`），**不会自动开长任务**——一千多万行的采集会让启动看起来卡死。

## 6. 其它历史表的现状

| 表 | 能否自动回补 |
|---|---|
| `kline_daily` | ✅ 本项目自己采（本文） |
| `zt_pool` / `zb_pool` | ⚠️ 近期由 `sync_marketdata.py --what pools` 采（东财三池只能回溯约 15 个交易日）；更早空档用 `python -m scripts.backfill_pools`（默认 dry-run；来源 `ths` 非原生东财，只补 (trade_date, kind) 库内 0 行空档、不覆盖已有行、不写 `task_run`；`--apply` 需 owner 单独批准 + 逐字 `--confirm`） |
| `dt_pool` / `lhb_record` / `lhb_seat` / `sector_daily` / `index_kline` … | ✅ `sync_marketdata.py` 对应 `--what` |
| `lhb_seat_alias` / `lhb_alias_seat` / `lhb_alias_profile` | ❌ 人工维护的游资别名/画像，上游不提供、无代码路径重建。随仓库 `backend/app/marketdata/infrastructure/lhb_seed.json` 在启动时幂等灌入（`main.py` → `seed_lhb_reference()`，`ON CONFLICT DO NOTHING`，不覆盖控制台人工改动）；别名有新增后重跑 `python -m scripts.export_lhb_seed` 再提交文件 |
| `lhb_stock_stat` / `lhb_market_stat` / `lhb_org` | ⚠️ 由 `lhb_record` + `lhb_seat` 重算（`backfill_lhb_derived.py`，P11；默认 dry-run、`--apply` 写库，只动派生表；重算与采集**数值等价**——jsonb 金额字面量按 `numeric(18,2)` 归一标度，如 `x.0`→`x.00`；`--apply` 刷新该日派生行 `ingested_at`；record 有行而席位缺失的日期跳过并 warning，候选日全跳过或**任一日失败**时退出码非 0）|
| `lhb_seat_stats` | ⚠️ 由 `lhb_record` + `lhb_seat` 重算（`backfill_lhb_seat_stats.py`）；新环境另有导出时最新一批 `lhb_seat_stats` 随上面的 seed 一起灌入，供采集/重算跑起来之前先有 `grade` 可读 |
| `auction_daily` / `market_intraday` / `news` | ❌ 时点快照，上游不提供历史，缺就写 gap |
| `margin_trade_daily` | ⚠️ `margin` 任务每轮写**默认最近 5 个交易日**的行（窗口内漏采下一轮自愈）；5 是本项目的默认选择而非上游上限——上游按 `pageSize` 分页（上限 30）。窗口外历史回补用 CLI：`python -m scripts.sync_marketdata --what margin --margin-days 30`（`--margin-days` 取值 1–30，越界在起容器前拒绝；一次补不回更早的历史需多次/翻页，当前 CLI 只暴露 `pageSize`） |
| `pool_flow` / `overseas_kline` | ⚠️ 有日更生产者（`pool-flow` / `overseas`，见 `docs/collection-schedule.md`），但**不做历史回补**：`overseas` 每次带近 520 根可自愈近期缺口，`pool-flow` 只能按「已落库的池子×成分×资金流」重算当日 |
| `securities` | ✅ `python -m scripts.sync_marketdata --what float-shares`（同一任务的规范别名）；全市场证券主数据 + 流通股本，新股拿到真实上市日才 INSERT |

### 6.1 历史涨停 / 炸板池补数（`scripts.backfill_pools`）

东财 `push2ex` 三池只能回溯约 15 个交易日（2026-12-21 实测 09-17..10-15 全部 `tc=0`），
本地 `data/raw` 归档也只从 11-19 起。2026-09-17..10-15 共 15 个交易日完全无 `zt_pool/zb_pool`，
10-16..11-20 有行但 0 条 `pools` 的 `task_run` 证据（评估器 `_pool_coverage` 仍判 unknown，共 41 天）。
同花顺历史三池接口能取回这些更早日期，但属于**部分等价的非原生来源**，补数工具如下：

```bash
cd backend
# 默认 dry-run：只读库盘点 + 抓取校验，不调用 upsert_pools/commit，不写库
python -m scripts.backfill_pools --from 2026-09-17 --to 2026-10-15 --kinds zt,zb --source ths [--json]
# 写真实库（需 owner 单独批准；要求 source provenance 开启，确认串逐字匹配）
python -m scripts.backfill_pools --from 2026-09-17 --to 2026-10-15 --apply --confirm ths:zt,zb:2026-09-17..2026-10-15
```

口径、误差与前置条件：
- **交易日历以库内 `kline_daily` 实际日线日期为准**：离线 `backend/app/marketdata/infrastructure/holidays.json`
  2026 年表缺 09-25（中秋休市）/ 多标 10-08（实际交易），`2026-09-17..10-15` 实际 15 个交易日
  （09-17,18,21,22,23,24,28,29,30,10-08,09,12,13,14,15）。预估休市年份（2027+）拒绝。
- **只补空档、全有或全无、幂等**：按 `(trade_date, kind)` 库内已有行（count>0）跳过不覆盖；任一来源抓取或
  自证校验失败则不写任何行；apply 在同一 session 内串行 upsert 后单次 commit，异常回滚；重复运行目标为空、不写库。
  单次最多 250 个交易日，`--to` 必须早于今天。写库只落 `source='ths'`，**不写 `task_run`**，不伪装原生采集证据。
- **同花顺口径限制**：`filter=HS,GEM2STAR` 覆盖沪深主板/创业/科创，**不含北交所 `920xxx`**（加 BJ 返回
  `status_code=-1`），偶发漏个别沪深票；无 `amount`/`sector`，补数行留 NULL（不用今日实时行情/当前行业回填历史）；
  `break_count`（`open_num`）与个别交易日 `seal_amount` 与东财口径有差；`high_days_value >> 16` 是「N 日 M 板」的
  区间内板数 M 而非连续连板数，zt 的 `limit_days` 必须用 `board_count.count_consecutive_limit_up` + `kline_daily`
  自证重算（`--apply` 写纠偏后的值并保留原始 `zt_stat`；2026-09-17..10-15 实测 826 行中 76 行 raw boards 与 derived 不同）。
- **评估器证据门不绕过**：`limit_up_seal_60d` 的 `limit_up_history_repository._pool_coverage` 仍只认成功 `pools`
  task_run（≥15:05、`written.zt>0`、无 zt gap）；`source='ths'` 派生行不会让历史日期变成 `hit`/`complete_no_hit`。
  若评估器要消费重建数据，须 owner 单独批准 provenance/置信度白名单（当前未实现）。
- **同花顺历史实测（2026-12-21）**：`09-17..10-15` 15 天 zt 826 行 / zb 275 行，均非空；`10-16..11-20` 库内已有
  zt 1453 / zb 715 行（本工具只盘点跳过，不重抓覆盖）。dry-run 命令输出 `mode=dry_run, applied=False, targets=30,
  would_write=1101, written=[], limit_check={compared:826, mismatched:76}`。

两融的缺口口径：单位守卫拒掉的行会计入 fact 的 `rejected_dates`。**结构化 detail 的
前提是任务返回了 fact**：`sync_runner._record_gaps` 只从 `result.fact` 读
`rejected_dates`，因此

- 有有效行落库、另有日期被拒（混合场景）：对**每个被拒日期**各记一条缺口，detail 带
  `rejected_dates`；显式 `--date` 的目标日被拒、其它（窗口内）日期有效时同理；
  **例外（2026-12-04 起）**：被拒日期若库内本来就有有效行（`margin_trade_daily` 当天
  至少一列非 NULL，且所有非 NULL 金额都不低于元口径下限 `MARGIN_YUAN_FLOOR`＝10 亿，
  与写入口同用 `margin_amounts_look_yuan`；全 NULL 占位、0、亿元量级脏行都不算），
  这条缺口永远不会被下一次成功 resolve（守卫拒的是上游脏行），
  只保留 fact / `task_run.result` 里的结构化 `rejected_dates`，不再新记未解决缺口；
  若该日期此前已有一条未解决缺口，本轮会顺手把它 resolve（数据既然已在库内），
  避免每天重复的 warn 噪音。目标日被拒仍按上面的语义记缺口；
- 整轮零写入且 fact 带 `rejected_dates` 时：给**目标日**记一条，detail 带
  `rejected_dates`。注意当前 `SyncMarginTrade` 在 latest 行就被单位守卫拒掉时直接返回
  `missing()`（`fact=None`），走的是「零写入」分支但 detail **只有文本 gap**；
  「detail 带 rejected_dates」只在调用方提供了 fact 的场景可达。

目标日本身没被拒则不会凭空记——T+1 场景下「今天还没发布」不是缺口。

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
