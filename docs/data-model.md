---
title: 数据字典
aliases: [Data Model, 数据字典]
status: stable
updated: 2026-12-29
tags: [doc/spec, domain/shared, domain/database]
code_anchor: [backend/app, backend/alembic/versions]
---

# 数据模型（Data Model）

> 全项目统一的数据字典。所有领域的表结构、字段、约束在此定义，开发以此为准，**不各自发明字段**。字段命名沿用已梳理文档（identity.py / sched.py / collector.py / trading-engine / account-ledger 等）的口径。

## 约定

- 主键默认 `id bigint`（自增）；业务幂等键用 `UNIQUE`。
  **例外**：时序大表（`kline_daily` / `index_kline` / `quote_tick` / `quote_book` / `zt_pool` / `zb_pool` / `dt_pool` / `sprint_pool` / `auction_daily` / `sector_daily`）直接用业务唯一键做**复合主键**，不加 `id`——
  `kline_daily` 单表 1800 万行级；`quote_tick` 按配置上限约 9.6 万行/天（`SNAPSHOT_MAX_SYMBOLS=200` × 30s × 4h；此为 30s 快照 collector-only 口径，不含可选 3s quote_stream——开启（默认关、≤50 只、硬顶 100）时最多另计约 48 万行/天，补单#5；全市场理论值约 240 万行/天，口径与算法唯一定义在 `collection-schedule.md`「盘中行情快照采集」，本文与 `domain/snapshot.py` 只引用不另立数字——C 路线评审 F8）。多一个 `id` 代理主键就多养一棵同量级索引 + 每行 8 字节，纯浪费。事件流类（`event` / `audit_log` / `wake_queue` / `run_record`）保留 `id`，因为消费方按自增序做游标翻页。
- 时间戳 `timestamptz`；「事实时点」用 `as_of`、「入库时点」用 `ingested_at`（见 `time-semantics.md`）。
- 金额 `Decimal(18,2)`（按分 ROUND_HALF_UP）；价格 `Decimal(10,3)`；数量 `int`（股）；比例 `Decimal(5,4)`（20% = 0.2000）。
  **涨跌幅 `change_pct` 一律存小数**（+9.99% → `0.0999`），不存百分数；数据源给的是百分数时先 ÷100。
  列宽取 `Decimal(7,4)` 而非 `(5,4)`：新股首日有 +1800%（`18.0000`）这种真值，`(5,4)` 会溢出。
- 扩展内容一律 `jsonb`，不放独立列。
- 写操作表带 `trace_id`（可观测性），audit_log 记录所有写。
- **并发写锁序（身份域）**：涉及 `agent` / `apikey` / `pairing_code` 的事务统一按
  **agent 行 → apikey 行 → pairing_code 行** 加锁（`DELETE` / `UPDATE` 锁到的行同样计入）；
  需要锁多条 agent 时按 `id` 升序（`SELECT ... FOR UPDATE ... ORDER BY id`）。
  `DeleteAgent` / `UnbindEngine` / `ExchangePairingCode` / `IssueApiKey` / `IssuePairingCode`
  与 `SqlUserPurge.purge` 都遵守。反序（先吊销/删 apikey、后锁 agent）会与删除形成
  ABBA 死锁：PostgreSQL 报 `deadlock detected` 并中止其中一笔（历史上被中止的是
  `DeleteAgent` 的 `UPDATE apikey SET status='revoked'`）。新增会同时碰这几张表的写路径时，
  先按这个顺序取锁，别按业务顺手的顺序来。
- **删除锁的持有上界**：`DeleteAgent` 持 agent 行锁期间会按 `agent_id` 盘点/清理
  `oms_order` 与 `risk_breaker`；两列已有 `ix_oms_order_agent_id` /
  `ix_risk_breaker_agent_id`（迁移 `20261293_identity_purge_indexes`），锁持有时间
  与**该 agent 自己的行数**相关、与全表行数脱钩（补索引前 1M 行级表单次扫描 ~582ms，
  随历史线性增长）。以后新增「锁内按 agent 清理」的表，先补同类索引再进删除事务。

## 1. 证券与行情（marketdata）

### securities（证券主数据）
```
code            text PK    -- 6位代码
name            text
market          text        -- 主板/创业板/科创板/北交所
board           text        -- 细分板块
is_st           bool
listed_date     date
status          text        -- active 在市 / delisted 已退市
float_shares        bigint NULL  -- 流通股本（股）；停牌/无价时 NULL，不填 0
float_shares_as_of  date   NULL  -- 该股本值的快照日（= 采集时的最新交易日，不是除权日）
```

> **上市日写入（2026-11-24，item 193）**：`listed_date` 由 15:06 的 `float-shares` **日更**任务（CLI 别名 `securities`；
> S1 起从周更改成日更，见 `docs/collection-schedule.md`）
> 从东财 `clist/get` 的 `f26`（YYYYMMDD）写入：新代码**拿到真实上市日才 INSERT**；已有行只在 `listed_date IS NULL`
> 时补，已有非空值一律不覆盖（与上游不一致只 warning，不改库）。**上市日由主数据同步写入，兜底顺序不变**：
> `securities.listed_date` → `kline_daily` 最早日 → 东财 F10 `LISTING_DATE`（`infrastructure/listing.py`）。
> 上游没给（待上市/申购中，`f26` 为 `-`）就留 NULL，绝不用 kline 首日或「今天」顶替。
>
> **维度刷新（选股 S1）**：15:06 的全量任务还会刷新已有行的 `name / name_pinyin / name_initials /
> market / board / is_st`——只对真正变化的行发 UPDATE，重跑同一份上游数据是干净的 0 行；
> **不碰 `status`、不覆盖已有非空 `listed_date`、上游 `board` 为 NULL 时保留旧值**。改名会重算拼音，
> 否则搜索索引会失真。08:30 另有 `security-status` 只取东财风险警示板（`fs=m:0+f:4,m:1+f:4`，约 1–2 页）
> 把新戴帽的票 `is_st` 翻正；**列表被截断/上游失败时只置 true、不清 false**，只有完整列表才把
> 「库里是 ST、本次没出现」的票清回非 ST（否则一次抖动会把全市场 ST 洗成非 ST）。
>
> **流通股本与换手率（2026-11-24，item 172）**：`float_shares` 由 15:06 的 `float-shares` **日更**任务刷新，
> 来源是东财 `clist/get` 的 `f21`（流通市值）÷ `f2`（最新价），逐只与 `stock/get` 的 `f85` 核对一致（平安银行 19,405,684,991）。
> **换手率不在库里存列，读出时算**：`turnover_rate = 当日 volume(股) / float_shares(股)`，
> 返回 RATIO（0.0150 = 1.50%），量化到小数点后 4 位；任一侧缺失或 ≤0 → **NULL**（不是 0）。
> 纯函数在 `backend/app/marketdata/domain/turnover.py`，`kline_daily` 截面 join `securities` 出数。
>
> **为什么不算「均量」也不用百分数**：换手率的行业口径就是「当日成交量 / 流通股本」；
> 存成百分数会和 `candidates.turnover`（ratio）重演 B3 那类同名不同单位事故（见 `docs/standards/api-contract.md` §5.1.1）。
> **已知偏差**：`float_shares_as_of` 早于日线日时（股本变动但任务没跑），换手率会成倍偏大——读侧只保证「快照日是哪天」，不做单位换算。
> 覆盖率实测（2026-11-24）：全市场 `clist` 返回 5578 只有值，与库内 `securities` 交集 5577 只；
> 当日 `kline_daily` 截面 5575 只**全部**有流通股本 → 当日可交易股票的换手率 100% 可算。
> 库里 5927 只中约 350 只（多为长期停牌/退市整理）没有值，它们的日线通常也没有，排行里不出现。

### dim_stock_status_history（历史 ST 状态区间）
```
code          text        -- 6 位代码
start_date    date        -- 区间首日（含）
end_date      date NULL   -- 最后生效日（含）；NULL = 仍在生效
is_st         bool
name          text        -- 该区间内的证券名称（PIT 名称过滤用）
source        text        -- observed / bootstrap / manual
observed_at   timestamptz -- 本次观测时点
ingested_at   timestamptz
PK(code, start_date)
CHECK (end_date IS NULL OR end_date >= start_date)
UNIQUE INDEX ux_status_history_open (code) WHERE end_date IS NULL
INDEX ix_status_history_code_range (code, start_date, end_date)
```

> **为什么按区间存、不按日存（选股 S1）**：ST 变化是稀疏事件（一年几百次），按日存会变成第二张
> `securities × 交易日` 的大表；区间表只记变更点。点查用设计 §4.3 的
> `:trade_date BETWEEN start_date AND COALESCE(end_date, '9999-12-31')`，**两端都含**——
> 所以变更日旧区间 `end_date = 上一交易日`、新区间 `start_date = 变更日`，首尾相接，不会在变更日命中两行。
>
> **写入规则**：每次 08:30 `security-status` / 15:06 `security-master` 拿到 `(name, is_st)` 后与当前开放区间比较；
> 名称或 ST 任一变化就「先关旧（end=上一交易日，按交易日历回溯）再开新（start=变更日）」。
> 同一观测日重复观测（08:30 先记、15:06 纠正脱帽票名称）原地更新，不新增行；状态与名称都没变只刷新
> `observed_at/ingested_at`（健康检查据此判任务是否停了），不新增行。首次观测从部署日起插
> `source='bootstrap'`，**不把当前状态回溯到上市日**。
>
> **无区间怎么办**：查询回落 `securities.is_st` 并标 `st.history_unknown` gap——历史 ST 没有完整回溯源，
> 只能从上线日观测 + 人工补录；补录入口 `backend/scripts/backfill_st_history.py --file <csv>`（默认 dry-run，
> 写 `source='manual'`），与已有区间重叠的行会被跳过。**脱帽写新区间，不改旧区间**。

### kline_daily（个股日线，原价 + 前复权派生）
```
code            text
trade_date      date
open/high/low/close  Decimal(10,3)   -- 不复权原价：真实成交价，唯一事实，可审计可重放
adj_open/adj_high/adj_low/adj_close  Decimal(10,3) NULL  -- 前复权派生，源侧算成 0/负数时 NULL
volume          bigint      -- 股（数据源多给「手」，入库前 ×100）
amount          Decimal(18,2) NULL   -- NULL = 源侧没有（腾讯日线恒 NULL / 早期行缺失），不填 0；见下方升级策略
change_pct      Decimal(7,4) NULL    -- 小数口径，0.0999 = +9.99%；源侧缺值且疑似除权跳空时 NULL
PK(code, trade_date)                 -- 时序大表用自然复合主键，见 §约定
```

> **写入策略（P5.4，混源后）**：默认 `ON CONFLICT (code, trade_date) DO UPDATE
> SET amount = excluded.amount WHERE kline_daily.amount IS NULL AND excluded.amount
> IS NOT NULL`。腾讯备源不返回成交额，回补时 `amount` 落 NULL；东财恢复后再回补
> 同一段日期时，只把 NULL 补成东财的官方值，**不覆盖 OHLC / volume / change_pct /
> source**（混源 OHLC 口径一致，差异只在 amount；补 NULL 不是派生，符合 D5）。
> 已有 `amount` 的行不会被重写，重复回补幂等。`repair_zero=True` 仍只用于当日
> 快照修复 0 值占位行，是另一条独立路径。设计依据见
> `docs/design/marketdata-batch-path-reconcile.md` §7 风险 2、§8 D5。
>
> **存量 amount 空洞的补空路径**（2026-12-02 扩范围）。上面那条 DO UPDATE 只在
> 「同一行被重新回补」时触发，历史存量（尤其 11-30 / 12-01 混源先写进来的腾讯行）
> 不会被自动碰到。现在有两条显式路径，判据都是 **`amount IS NULL AND volume > 0
> AND close > 0`**（OHLC 正常、只是源侧没给成交额；0 值坏占位不在此列，走
> `repair_zero` 整行修复）：
>
> 1. **当日快照**（`CollectDailyKline` 的 `_amount_gap` 批次）：快照里同一票有非空
>    `amount` 时，当天那条 amount-NULL 的存量行按默认 upsert 只补 amount；
> 2. **历史存量**（`backend/scripts/backfill_kline_amount.py`）：按代码取
>    `[min, max]` 缺口区间，只把命中空洞的 bar 交给默认 upsert；`--dry-run` 只统计。
>
> 两条路径都**幂等**：补过的行 `amount` 非空，`WHERE amount IS NULL` 不再命中；
> `source` 保持不变——补 amount 是跨源混合，但 `source` 记的是整行主列的真实来源，
> 不用 `mixed-backfill` 之类的兜底值冒充。`mixed-backfill` 只作为「历史坏行兜底
> 标记」存在（历史上手工导入、无法归因的行），新数据仍由各 `upsert_*` 写真实源
> （eastmoney / tencent / sina）。

> **为什么主存原价**：前复权价每次分红送转都会整体重算，历史数据会「变」，不可审计不可重放；
> 而且累计分红多的老票前复权会被算成 0 或负数（600000 2000-01-04：原价 25.57 → 前复权 -2.08）。
> 所以主列存不复权原价，前复权只作为派生列给回测/长周期指标用；退化行 `adj_*` 落 NULL。
> 回测取价规则（目标口径，当前回测基线尚未接入、仍用不复权原价，见 [backtest-baseline](backtest-baseline.md) §五）：有 `adj_close` 用 `adj_close`，为 NULL 时该段必须显式降级（写 gap），不许静默拼接。

> **成交量单位契约（item 181，2026-11-20 事故）**
> `volume` 全库统一**存「股」**：东财 `f5` 给的是「手」（1 手 = 100 股），所有适配器入库前
> `×100`（`daily_snapshot_source.py`、`eastmoney.parse_daily_bar`、`auction_source.py` 均如此）。
> 判「单位对不对」的口径：A 股 `amount = Σ(价 × 量)`，所以 `volume ≈ amount / close`
> （差额来自当日均价 vs 收盘价）。真库按年核对（18.37 百万行）：**1996 年后合法行落在 0.89 ~ 2.85**，
> 股转系统两票（`810011`/`810014`，价恒 100）恒 10.0，手/股混用则是 0.01。
>
> *事故*：`2026-11-20` 全市场 **5572 行**的 `volume` 按「手」入库（ratio 全 0.010），
> `ingested_at` 同一刻 `2026-11-22 17:33:50Z`（周一凌晨手工批量写）。根因是外部数据导入脚本
> `scripts/import_from_longtou.py`（随 `867037a`「与外部研究项目切割」删除）——它自述
> 「唯一的换算是百分数 ÷100」，`volume` 原样搬运；同一提交链 `5026e69` 补了
> `index/kline/auction` 三表的 `change_pct ÷100`，**漏了 volume**。同脚本还把
> `2026-11-20` 与 `2026-11-24` 的 `auction_daily.auction_volume` 按手写入。
>
> *现状*（2026-11-24 已回补）：
> - **历史行已改正**：`backend/scripts/fix_volume_unit.py --what all --apply` 于 2026-11-24 执行，
>   把 `kline_daily` 8 个交易日的 5701 行、`auction_daily` 两天的 11083 行 `×100` 归一成股；
>   写前备份 `backend/backups/kline_volume_unit_20261124T184549.json`（5701 行）、
>   `backend/backups/auction_volume_unit_20261124T184606.json`（11083 行）——这两份是全量候选；
>   因下界绑定精度 bug 首轮只改了一部分，修正后复跑 `--apply` 再补 4938 + 886 行
>   （备份 `..._20261124T185707.json` / `..._20261124T185741.json` 为补改部分）。最终复跑 dry-run
>   输出 `nothing to fix`（幂等）。2026-11-20 那 5572 行 kline 与 11-20/11-24 两天 auction 全部覆盖。
> - 读侧兜底已删除（item 181 收尾）：`analysis/domain/patterns.py:normalize_volume` 与响应字段
>   `volume_unit_fixed_bars` 一并移除——数据既然改正，兜底会把正常行再改一次。
> - 写侧守卫（item 181）：`domain/volume_unit.py` 判据 `[0.02, 20]`（差 20 倍以上才怀疑单位，
>   留足北交所/股转系统的噪音余量），`upsert_kline_daily` 丢弃可疑行并 warning，
>   `CollectDailyKline` / `CollectAuction` 把丢掉的根数写进 `gap`（`volume_unit_suspect:…`）。
>   **不自动 ×100**：单位错了不是缺一点点，猜着改等于把错误洗成事实。
> - 修复脚本：`backend/scripts/fix_volume_unit.py --what kline|auction|all`（默认 `all`），
>   默认 dry-run，`--apply` 才写，写前导备份。判据仍是整百倍（`0.005 ≤ ratio < 0.02`）；
>   1994 年 3 行（ratio 0.001，不是漏乘 100）**不自动改**，打出来交人工，至今保留。

### index_kline（指数日线，与个股分表，000001 撞号）
```
code            text        -- 指数代码
trade_date      date
open/high/low/close  Decimal(10,3)
volume/amount
UNIQUE(code, trade_date)
```

### quote_tick（行情快照，collector 落）
```
code            text
ts              timestamptz  -- as_of（行情事实时点，非采集时刻）
price           Decimal(10,3)
change_pct      Decimal(7,4)
volume/amount
etl_error       text NULL    -- 采集异常标记（缺数据不当0）
UNIQUE(code, ts)
```
写入方：`app/marketdata/application/collect_snapshot.py` 的 `quote-snapshot` 周期任务（30s），以及可选的 `app/marketdata/application/collect_quote_stream.py` 的 `quote-stream`（3s，`QUOTE_STREAM_ENABLED` 默认关；复用本表，不新增列/表，与 30s 快照共用写前 `ensure_quote_partitions` 分区确保，见下）；只插不改
（`ON CONFLICT DO NOTHING`）。`ingested_at` 由数据库 `now()` 列默认值写，采集侧不显式赋值。
`SqlQuoteSnapshotRepository.save_ticks/save_books` 每次写入包在 SAVEPOINT（`session.begin_nested()`）内：
单表失败只回滚该 savepoint，不污染共享 session 事务，已成功写入的另一表仍随外层事务提交；3s 流在
`QUOTE_STREAM_DB_TIMEOUT_SECONDS`（默认 0.5s）预算内写单批，超时记 `db_write_failed` 不虚报行数。

**分区（M1a，2026-12-24）**：`quote_tick` 与 `quote_book` 都是 PostgreSQL 声明式 RANGE 分区表，
分区键为 `ts`，按**上海自然日**切分（`[当日 00:00+08, 次日 00:00+08)`），子分区名
`quote_tick_YYYYMMDD` / `quote_book_YYYYMMDD`，无 DEFAULT 分区（未建分区的日期写入直接报
`no partition of relation`，不会静默落错表）。**没有新增 `trade_date` 列**：现有主键 `(code, ts)`
已包含分区键，`ON CONFLICT (code, ts) DO NOTHING` 与既有 `ts` 范围查询（如撮合/回测里的
`ts >= day_start`）零改动且仍可裁剪到单日分区；若新增 `trade_date` 必须回填全表并把它加进
主键/唯一约束，反而改变主键语义与写入语句。写入前 `SqlQuoteSnapshotRepository` 按本批 `ts`
的上海日期调用 `ensure_quote_partitions`（`pg_advisory_xact_lock` 串行化 + 复检，幂等、并发安全）
建缺失分区；子分区自动继承父表主键 `pk_quote_*` 与时间索引 `ix_quote_*_ts`，因此不再有全局
`id` 序列，行唯一性仍只靠 `(code, ts)`（无外键引用这两张表）。迁移 `20261310_quote_partitions`
把旧普通表在单事务内改名 → 建分区父表 → 按旧行上海日期建子分区 → 拷贝 → 重建 PK/索引；
`downgrade` 反向合并回普通表，旧行不丢（迁移本身的锁/磁盘风险与部署前检查见
`docs/deployment.md` §6，迁移头注释有同一份）。

### quote_book（五档盘口）
```
code            text
ts              timestamptz  -- 盘口快照时点（depth.ts）
ask1..ask5_price  Decimal(10,3)
ask1..ask5_vol    int        -- 股
bid1..bid5_price  Decimal(10,3)
bid1..bid5_vol    int
UNIQUE(code, ts)
```
写入方：同 `quote_tick` 的 `quote-snapshot` 任务（仅排序后的前 `SNAPSHOT_BOOK_MAX_SYMBOLS` 只，默认 50）与默认关闭的 `quote-stream`（3s，≤50 默认/100 硬顶；复用本表不加列）。
缺档写 **NULL**（腾讯用 0.00/0 占位，采集时截断），不写 0 冒充「该档价格为零」。五档量统一按股计（腾讯原始量 `×100`，含 68 开头代码，见 `docs/data-source-inventory.md` #14 与 `docs/collection-schedule.md` 688 对拍）。

**分区与保留期**：分区规则、建区幂等与迁移同 `quote_tick`（子分区 `quote_book_YYYYMMDD`）。
每日 04:18 的 `quote-detail-retention` 清理两张表的过期日分区：按上海交易日历保留最近
`QUOTE_DETAIL_RETENTION_DAYS`（默认 **5**，`ge=1`）个交易日的分区（cutoff 当天及之后保留），
更早的**交易日**分区执行 `DROP TABLE <分区>`（不跑大 `DELETE`）；早于 cutoff 的非交易日分区
跳过不删，当前分区与未到期分区永不删。`QUOTE_DETAIL_RETENTION_ENABLED` 默认 **`false`**、
`QUOTE_DETAIL_RETENTION_DRY_RUN` 默认 **`true`**：未显式开启不删任何数据，开启后默认也只列
候选；每次结果 `fact.action` 为 `disabled` / `dry_run` / `skipped_non_trading_day` / `dropped`
之一，并带 `cutoff`、`candidates`、`dropped`、`kept`、`skipped_non_trading`、`skipped_unrecognized`
便于观察与手工演练。迁移本身不删任何旧数据。

### zt_pool / zb_pool / dt_pool（涨停/炸板/跌停池，东财约 15 日回溯；历史补数 source=ths）
```
code            text
trade_date      date
first_limit_time timestamptz NULL  -- 首封时间
limit_days      int         -- 连板数
seal_amount     Decimal(18,2) -- 封单金额
open_times      int         -- 炸板次数（zb_pool）
status          text        -- 最终封住/炸板
```

#### 连板数口径（`limit_days` / 对外 `board_count`）

原生东财采集的 `limit_days` 直接取上游 `lbc`，**仍是原生事实来源**；`kline_daily` 对原生行只用于自证对拍
（item 175，不参与写入）。历史空档补数（`scripts.backfill_pools`，`source='ths'`，仅 zt/zb）因同花顺
`high_days_value >> 16` 是区间内板数而非连续连板数，写入前用同一自证函数按 `kline_daily` 重算 `limit_days`/`board_count`
并保留原始 `zt_stat`；补数行不写 `task_run`，不满足评估器 `_pool_coverage` 证据门（详见 `docs/data-bootstrap.md` §6.1）。
自证实现：`backend/app/marketdata/domain/board_count.py` 纯函数 +
`python -m scripts.board_count_audit` 只读对拍脚本。口径五条，都是 2026-11-24 全量对拍时从真库反推出来的：

1. **涨停判定**：`close == 涨停价`，涨停价 = `昨收 × (1 + 板块涨跌幅)` 取整到分。
   板块幅度复用 `shared.kernel.trading_rules.limit_pct`：主板 10%（含 ST） /
   创业板·科创板 20% / 北交所 30%。
2. **取整分板块**：沪深创科**四舍五入到分**（`ROUND_HALF_UP`）；北交所**涨停向下、跌停向上**取整到分
   （`ROUND_DOWN` / `ROUND_UP`）。证据（2026-09..11 全市场日线）：北交所 12 个「收在涨停价」的交易日
   全部等于向下取整值、0 个等于四舍五入值（920489 9.65×1.3=12.545→12.54）；沪深创科 836 个四舍五入值
   vs 0 个向下取整值。2026-11-24 又用交易所行情字段（腾讯 f47/f48）复核 60 只北交所：涨停分叉 29 只
   全为 floor、跌停分叉 22 只全为 ceil，零反例。该口径已下沉到 `trading_rules.limit_prices`，
   下单风控与连板自证共用（item 179）。
3. **除权除息日**：交易所按「除权参考价」算涨跌幅，用原始昨收算的涨停价必然对不上。
   当日线自带 `change_pct`、且「原始涨幅」与 `change_pct` 相差 > 0.05pp（说明有分红送转）、
   `change_pct` 又已在涨跌幅限制 ±0.6pp 内时，判为涨停（`matched_by="change_pct"`）。
   实例：603040 `XD新坐标` 2026-11-23（30.17→33.08 原始 9.645%，`change_pct=10.01%`）、
   002827 2026-11-24（44.85→49.06 原始 9.387%，`change_pct=10.00%`）。
4. **上市初期无涨跌幅不算涨停**（item 190）：北交所上市首日、创业科创与主板注册制
   （2023-02-17 起）新股前 5 个交易日没有涨停价，`limit_price` 为 `None`，既不计涨停
   也不算断板依据；判定用 `trading_rules.no_limit_sessions` + 交易日历的上市序号。
5. **停牌不打断连板**：按**该股自己的相邻日线**回溯，不要求市场日历相邻。002122 2026-11-20、
   002872 2026-11-23 都停牌缺 bar，上游仍按 2 板 / 1 板计。跳过的市场交易日数在结果里单列
   `skipped_sessions`，只做说明、不参与判定。

对拍结论（2026-11-24，库内 `zt_pool` 全量 28 个交易日 / 1654 行，`limit_days` 无 NULL、最大 11）：
**一致 1654 / 不一致 0（100%）**；其中 3 天靠 `change_pct` 兜底（2 只）、17 处连板段跨停牌日（8 只）。
结论：自算值可作为独立校验与回补手段；**替代上游前需补齐两点**——历史 ST 名称变更不可回溯
（只拿得到目标日名称）、除权日依赖上游 `change_pct`（不是纯本地推导）。因此读路径与写入继续保持上游口径不变。

### sprint_pool（强势股池，当日定格）
```
code            text         -- 6 位代码
trade_date      date         -- 定格交易日
name            text
price           Decimal(10,3)
change_pct      Decimal(7,4) -- 小数，不是百分数
turnover_pct    Decimal(7,4) -- 小数
sector          text NULL    -- 东财给的所属板块
source          text         -- eastmoney
as_of           timestamptz  -- 行情时点（15:05 定格）
ingested_at     timestamptz
PRIMARY KEY (code, trade_date)
```
写入方：`sprint-pool` 任务，每交易日 **15:06** 落当日定格行（源：东财 `push2ex.eastmoney.com/getTopicQSPool`）。
上游只回当日那一份、不可回查历史，所以**必须落库**——`/market/sprint-pool` 的 `is_final` 就是「库里有没有 15:05 之后的当日定格行」（`shared.kernel.time.is_locked`），不落库的话 16:39 也只能标「盘中快照」。
读侧：`GetSprintPool` 走 `LockedFirstSnapshot`（盘后读库优先，库无则回退源站）。

### zt_reason（涨停原因，同花顺涨停揭秘）
```
trade_date      date
code            text
name            text
reason          text        -- 原样整串：「厨房小家电+机器人投资+"羊"字辈」
tags            jsonb       -- 按 + 拆分后的标签数组
limit_up_type   text        -- 换手板/一字板/…
high_days       text        -- 几天几板（同花顺口径，可能与 zt_pool 差一天，不覆盖 zt_pool）
first_seal      text        -- HH:MM:SS
source          text        -- 10jqka
ingested_at     timestamptz
updated_at      timestamptz
PRIMARY KEY (trade_date, code)
```

### sector_daily（板块水位，行业/概念/申万四口径）
```
board_code      text
board_name      text
kind            text        -- industry/concept/sw
trade_date      date
amount          Decimal(18,2) -- 板块成交额（item 139 起采集写入）
share           Decimal(7,4)  -- 板块成交额占同 kind 比
rank_pct        Decimal(7,4)  -- 当日 share 的同 kind 横截面名次归一化（1=最高；不是自身 60 日分位）
crowd           Decimal(7,4)  -- share / 前 5 个已收盘交易日 share 均值（不含当天；不足 5 日为空）
share_delta     Decimal(7,4)  -- 当日 share − 上一已收盘交易日 share（环比；上一交易日缺行或 share 为空时为空）
up_count        int         -- 上涨家数（东财 f104；item 139 起写入，历史 NULL=未采集）
down_count      int         -- 下跌家数（东财 f105；同上）
main_net        Decimal(18,2) -- 同日 sector_flow_daily 主力净额（f62；本片起落库）
zt_count        int         -- 板块涨停家数；当日 zt_pool 有数据时按「当前成分 ∩ 涨停池」写入，无涨停池数据为空（不为 0）
UNIQUE(board_code, kind, trade_date)
```
> 2026-11-24（item 139）前 `upsert_sector_daily` 只写名称/占比/`ingested_at`，`amount` 与
> `up_count`/`down_count` 全历史 NULL，板块榜只能显示「—」。上游 clist 只有涨/跌/平家数，
> **没有板块涨停家数**，`zt_count` 不要用 `up_count` 冒充。
>
> 2026-12-10（本片）起，`rank_pct/crowd/share_delta/main_net/zt_count` 改由
> `SqlSyncRepository.refresh_sector_daily_metrics` 在写路径落库（sector 任务 15:25 先算
> rank/crowd/share_delta，sector-flow 任务 15:40 再补 main_net），历史行由
> `scripts/backfill_sector_daily_metrics` 回填。读侧同日切为**历史已收盘交易日直接读列**；
> 当天行在 15:25 刷新前五列为 NULL，盘中读路径按同一口径现算（`sector_flow_tick` 回落不变），
> 不把 NULL 当 0。
> `rank_pct` 的 share 只有 4 位小数、并列很多；写路径与读侧回落共用
> **amount 降序 → board_code 升序** 做确定性 tie-break，读列的历史交易日逐板块一致。
> `crowd` 复用 `share_crowd`（三位小数）。
>
> **`share` 分母口径（item 270 核实）**：`total = Σ 该 kind 全部板块的 amount`，与 ztlab 的
> 「板块成交额 ÷ 所有行业板块成交额之和」一致；**不是**全市场个股成交额总和（11-27 实测全市场
> 2.02 万亿 vs 行业板块之和 6.05 万亿，差 3 倍——板块 amount 是成分股加总，个股在同多个板块里重复计）。
> `crowd = share ÷ 前 5 个已收盘交易日 share 均值（不含当天）`，历史不足 5 日不给值。
> 盘中实时水位（`sector_water_get`）用同一分母口径，见 `sector_flow_tick`。

### sector_flow_daily（板块资金流日线，回溯用）

```
board_code      text
trade_date      date
main_net        Decimal(18,2)   -- 主力净流入（超大+大单）
main_pct        Decimal(7,4)    -- 主力净占比
small_net/mid_net/big_net/super_net  Decimal(18,2)
close           Decimal(10,3)
change_pct      Decimal(7,4)
source          text            -- eastmoney
PK(board_code, trade_date)
```

> 与 `sector_daily` 的区别：`sector_daily` 是「当日快照 + 占比/水位」口径，只能从当天开始攒；
> `sector_flow_daily` 来自 `fflow/daykline`，可按板块回补最近 90 天。
>
> **盘中读回落（选股 `sector_agg`）**：本表由 15:40 收盘任务写入，之前查「今天」没有行。
> `analysis` 的选股读适配器（`SqlScreenMarket._sector_board_metrics`）在同一交易日**本表零行**时，
> 回落到当日最后一拍 `sector_flow_tick` 现算：成分取 `sector_member_snapshot` 的 PIT 快照，
> 板块涨跌幅 = 成分股 f3 **等权均值**、主力净额 = Σ f62，复用
> `marketdata/application/sector_flow_local.aggregate_sector_flow` 的聚合口径（缺 tick 的
> 停牌/退市成分不计入，不补 0）。字段来源标注在选股返回的
> `indicators.<field>.source`：`sector_flow_daily`（收盘定格）或 `tick`（盘中现算）。
> 同日只取其一，不混用；动态板块（如「昨日涨停」）的成分同样按快照，准确性受快照新鲜度约束
> （12-10 对拍：564/566 个概念板块与收盘定格中位差 3e-5，动态板块因快照停在 12-07 出现离群）。

### sector_member（板块成分股）

```
board_code      text
code            text
board_name      text
weight          Decimal(7,4)    -- 暂无权重，留空
ingested_at     timestamptz
PK(board_code, code)
```

> 概念板块是重叠标签，一只股票可属多个板块；成分股整板「先删后插」，避免退出的股票残留。
> **`board_name` 全表为空**（采集只落 `board_code`），板块名唯一来源是 `sector_meta`——按
> `sector_member.board_name` 拼名字只会得到空串。`GET /market/stock/{code}/profile` 与 MCP
> `stock_get` 的 `fact.concepts[]` 就是 `sector_member join sector_meta`（`kind='concept'`），
> 再用相关子查询取 `sector_daily` 最新 `amount` 做热度排序（item 349）。
>
> **本表不存行情列**（item 174）：成分页的价格/涨跌幅/成交额是读出时 join `kline_daily` 取每股自己最后一根日线算出来的，不是这张表的列，也没有回填历史的必要——成分是「当前状态」，历史行情本来就在 `kline_daily`。`turnover_pct` 用 `domain/turnover.py::turnover_rate`（该股最后一根日线的 `volume ÷ securities.float_shares`，item 172），缺股本或当日无成交为 `null` 并计入 `turnover_missing_count`（roadmap #11），不填 0。口径见 `docs/api-reference.md` 的 `/market/sector/{code}/members`。

### sector_member_snapshot_batch / sector_member_snapshot（每日成分快照）

迁移 `20261266_sector_member_history`。`sector_member` 继续保存最新名单；每次成分采集成功，同时按**北京时间观测日**保存独立历史，不把现有名单回填到更早日期。

- 批次主键 `(board_code, snapshot_date)`；保存 `board_name/kind/member_count/expected_boards/as_of/ingested_at/source`。`expected_boards` 是观测时该类型目录的板块数，供分母完整性校验。同日刷新替换，过去日期保留。
- 成分主键 `(board_code, snapshot_date, code)`；保存 `as_of/ingested_at`，复合外键指向批次，删除批次级联删除对应名单。
- 采集失败不覆盖旧名单，不生成成功快照；未知分类不能参与本地占比分母。
- **保留期（数据一致性 P2-4）**：`SECTOR_MEMBER_SNAPSHOT_RETENTION_DAYS`
  （`settings.sector_member_snapshot_retention_days`，默认 180 ≈ 26 个周更快照）控制每日
  04:16（含非交易日）的 `sector-snapshot-purge`：只删 `snapshot_date < 今天 − N 天` 的
  整日批次（明细 + batch 元数据同事务，默认 1 个日期/批、上限 50，每批单独提交，重跑
  幂等），边界日保留；完全没有任何 ≤ 历史日快照时读侧回落当前成分并标 gap。配套索引
  `ix_sector_member_snapshot_date (snapshot_date, board_code)` /
  `ix_sector_member_snapshot_batch_date (snapshot_date)`（迁移
  `20261296_retention_indexes`）。**为什么不是永久**：周更历史只服务半年内 as-of
  筛选/回放，永久保留会让两张表随周数线性膨胀（每周约全概念成分行数）。
  **已知边界（P3-7/P3-9/F11）**：① 单轮按日期循环到无到期批次、无批数上限，首次清理大表可能
  较久（低峰/手工先跑）；② 「整日」判定只看 `sector_member_snapshot_batch`（正常写入同事务写
  batch + 明细），历史/人工产生的孤儿明细（无 batch 行）不会被清理；③ 读侧 `_sector_membership`
  取 `snapshot_date <= trade_date` 的**全局** `max(snapshot_date)` 未按 board 过滤——某板块在
  该最新批次没有快照时返回空名单且 `fallback=False`，上面「回落当前成分」只在完全无任何
  ≤ trade_date 快照时成立（现有数据各概念同天归档，只在稀疏/不同步快照下出现）。

### sector_daily_local（独立的同日成分聚合历史）

主键 `(board_code, trade_date)`，索引 `(trade_date, kind)`。字段：`kind/board_name/amount/share/member_count/priced_count/universe_complete/source/as_of/ingested_at`；金额 `Numeric(18,2)` 元，占比 `Numeric(7,4)` ratio。

只连接同日 `sector_member_snapshot` 与 `kline_daily`。单板块任一成分缺成交额，`amount=NULL`；同日同类型板块全集或任一成分缺失，`share=NULL`。分母是该类型所有已观测板块的成分成交额之和，概念成分重叠可重复计入；与上游板块口径不同。`source=local_members_daily`，事实时点为日线收盘，`ingested_at` 是本次重算时刻。

这张表不生成官方板块指数 OHLC，不覆盖 `sector_daily` 或 `sector_flow_daily`。每日成分采集和个股日线采集结束后重算最近 90 天已收盘区间；历史补算入口 `python -m scripts.backfill_sector_local_history --from YYYY-MM-DD --to YYYY-MM-DD`，默认预览，`--apply` 才写入。没有历史成分或个股日线时如实报缺口。

### news（资讯，财联社/华尔街见闻/同花顺/东财）
```
id              text PK     -- 前缀 cls-/wscn-/ths-/em-
title           text
content         text
source          text
topics          jsonb       -- 题材标签 + 源站重要度（topics.level）
url             text        -- 原文链接；源站给不出稳定地址时 NULL，不拼假链接
severity        smallint    -- 平台分级 0=P0 实时推 / 1=P1 / 2=P2 进资讯批，默认 2
published_at    timestamptz
ingested_at     timestamptz
```

`severity` 是平台自己的规则（`app/marketdata/domain/news_severity.py`，可用
`NEWS_SEVERITY_RULES` 覆盖关键词），与 `topics.level` 的源站重要度无关：命中的资讯发
`market.news_flash` 时带 `severity=0` 走实时唤醒，其余仍进资讯批。存量行按 2 回填。

### auction_daily（集合竞价）
```
code            text
trade_date      date
auction_price   Decimal(10,3)
auction_volume  int           -- 股（东财 f5 是手，入库前 ×100）
auction_amount  Decimal(18,2)
match_ratio     Decimal(7,4)  -- 竞价额/昨日成交额
UNIQUE(code, trade_date)
```

> **单位（item 181）**：`auction_volume` 与 `kline_daily.volume` 同为「股」。
> `auction_source.parse_auction_row` 曾漏了 ×100（`f5` 是手），`2026-11-20` 与 `2026-11-24`
> 两天的竞价量因此按手入库（ratio 0.010，其余交易日 1.000）；适配器已修，`CollectAuction`
> 遇到量级不对的 tick 会把 `auction_volume` 置 NULL 并报 `volume_unit_suspect` gap
> （价格/金额仍保留）。**这两天历史行已于 2026-11-24 回补**（11083 行 ×100，
> 备份 `backend/backups/auction_volume_unit_20261124T184606.json`），复跑 dry-run `nothing to fix`。

### auction_frame（集合竞价过程帧）

> 设计：`docs/design/auction-process-capture.md` §4.1。与 `auction_daily` 的分工——后者
> 一天一行、只留 09:25 定盘结果；本表按 `(code, trade_date, captured_at)` 存 09:15–09:25
> 的过程帧。**只读**：matcher / 风控不读本表（竞价撮合规则是最大成交量，不是五档逐档吃单）。

```
code              text
trade_date        date
captured_at       timestamptz   -- 本地抓取时刻，截断到秒
source_ts         timestamptz   -- 源端时间戳（新浪[31]/腾讯[30]/东财 f86），拿不到 NULL
match_price       Decimal(10,3) -- 虚拟匹配价；09:25 前 ≠ 开盘价
match_volume      bigint        -- 股
match_amount      Decimal(18,2) -- 元
unmatched_volume  bigint        -- 股；推不出写 NULL，不写 0
unmatched_side    text          -- 'bid' | 'ask'
bid1_price        Decimal(10,3)
bid1_volume       bigint
ask1_price        Decimal(10,3)
ask1_volume       bigint
prev_close        Decimal(10,3)
change_pct        Decimal(7,4)  -- 比例：+9.99% → 0.0999
source            text
ingested_at       timestamptz   -- default now()
PRIMARY KEY (code, trade_date, captured_at)
INDEX ix_auction_frame_date_time (trade_date, captured_at)
```

> **缺口口径**：拿不到的字段一律 NULL，不写 0（`unmatched_volume` / `unmatched_side`
> 推不出就留空）。`change_pct` 是比例，与 `Quote` / `auction_daily` 同口径。
>
> **保留期（S4，2026-12-10）**：一天约 30 帧 × 5500 只，25–40MB；04:12 的
> `auction-frame-purge` 删 `trade_date < 今天 − AUCTION_FRAME_RETENTION_DAYS`（默认 30
> **自然日** ≈20 个交易日，设计稿 §4.5 的「30 交易日 ≈1.2GB 峰值」；要严格按交易日
> 保留调到 42）。只删行、边界日保留，重跑幂等。

### index_meta（指数元数据）
```
code            text PK      -- sh000001 / sz399001 / hs300 …
name            text
secid           text         -- 东财 secid（1.000001 / 0.399001）
kind            text         -- 综合/成指/创业板/科创50/北证50/沪深300
ingested_at     timestamptz
```

### overseas_kline（海外指数日线：道指/纳指/恒生等）
```
secid           text PK
us_date         date PK      -- 按上市地本地交易日，不换算成 A 股交易日
open / high / low / close  Decimal(10,3)
change_pct      Decimal(7,4) -- 存小数
volume          bigint
amount          Decimal(18,2)
ingested_at     timestamptz
```
> 口径：日线按上市地本地交易日（`us_date`），涨跌幅由相邻收盘自算（不信上游 f58）。
> **生产者（2026-11-23 起）**：`overseas` 日更任务，16:20 重拉 9 条指数近 520 根日线，
> 按 `(secid, us_date)` upsert。新鲜度判定容一天滞后（美股交易日与 A 股不同步）。
> 每次跑都带 520 根，所以空表首次上线由它自愈，但历史缺口**不**做定向回补。

### kline_minute（5 分钟线，只采重点股）
```
code            text PK
bar_time        timestamptz PK
klt             int PK       -- 周期（分钟），默认 5
trade_date      date
open / high / low / close  Decimal(10,3)
volume          bigint
amount          Decimal(18,2)
source          text
ingested_at     timestamptz
```
> 范围只覆盖涨停/炸板/跌停/持仓/自选（≤800 只、60 交易日）。全市场分钟线不在本项目容量内，**要更多先扩容量再改采集**。

### market_intraday（日内情绪快照）
```
trade_date      date PK
captured_at     timestamptz PK   -- 每 3 分钟一行
zt_count / zb_count / dt_count   int
zb_rate         Decimal(7,4)
max_board       int
payload         jsonb         -- 其余日内指标（首板数/连板梯队…）
ingested_at     timestamptz
```
> 首页情绪曲线的数据源。盘中实时算、不落日线，收盘后由 `emotion_daily` 定稿。
>
> **生产者（2026-11-23 起）**：`intraday-snapshot` 周期任务（180 秒，配置项 `collection.market_intraday.interval_seconds`），
> 只在连续竞价时段落库（`is_continuous_trading`），`captured_at` 按分钟取整 —— 同一分钟内重跑撞同一主键走 upsert，
> 不会写出两行同样的事实。三个池子任一拿不到时该列为 NULL 且 `payload.gaps` 记录原因，不写 0。
>
> **保留期（2026-11-24 起，item 148）**：只保留最近 `MARKET_INTRADAY_RETENTION_DAYS` 天（默认 90），
> 每天 16:35 的 `intraday-purge` 任务按 `trade_date < 今天 − 90 天` 删除，边界日保留；重跑幂等（删 0 行）。
> 删除条数进 `task_run.result.deleted` 与 info 日志。

### seal_snapshot（封单快照，5 个时点）
```
trade_date      date PK
slot            text PK      -- 10:00 / 11:00 / 13:30 / 14:30 / 15:00
code            text PK
name            text
price           Decimal(10,3)
seal_amount     Decimal(18,2)   -- 封单金额
float_cap       Decimal(18,2)   -- 流通市值
seal_ratio      Decimal(7,4)    -- 封单额/流通市值
break_count     int             -- 开板次数
first_limit_time timestamptz
board_count     int             -- 连板数
ts              timestamptz     -- 数据源时点
late            bool            -- 补采标记（时点已过才抓到）
source          text
ingested_at     timestamptz
```

### emotion_daily（每日情绪指标）
```
trade_date      date PK
zt_count / zb_count / dt_count   int
zb_rate         Decimal(7,4)     -- 炸板率
max_board       int              -- 最高连板
ladder          jsonb            -- {"1": 12, "2": 5} 连板梯队分布
promote_rate    Decimal(7,4)     -- 晋级率
premium_avg     Decimal(7,4)     -- 隔日溢价：昨日涨停股今日平均涨幅，口径 ratio（0.0769 = +7.69%）
sentiment       text             -- 情绪档位标签
metrics         jsonb            -- 其余派生指标
computed_at     timestamptz
ingested_at     timestamptz
```

**`premium_avg` 单位口径（2026-11-23 统一）**：一律存 ratio，前端乘 100 显示。

- 历史遗留：旧情绪引擎把同一指标按**百分数**落库（`-3.4000` = -3.4%），2026-11-23 起新引擎写 ratio
  （`0.0769`）。混存时涨停页历史日期显示成 `-340.00%` / `141.20%`（`docs/data-audit-2026-11-23.md` M4）。
- **读路径**（`app/marketdata/domain/sentiment.py:normalize_premium_ratio`）按量级判定兼容旧行：
  单日「昨日涨停股今日平均涨幅」的理论上限是当日涨停板幅度（主板 10% / 创业科创 20% / 北交 30%），
  ratio 不可能超过 `0.30`，所以 **`abs(v) > 0.30` 视为百分数并除以 100**。阈值常量
  `PREMIUM_RATIO_MAX = 0.30`，与 `docs/trading-rules-reference.md` 的涨跌幅上限同源。
- 读路径判不出来的残余（旧引擎写过 `|v| ≤ 0.30` 的百分数，如 `0.0400` = 0.04%）由一次性脚本
  `backend/scripts/normalize_pct_columns.py` 按「`trade_date < 2026-11-23` 且 `|v| > 0.05`」修库，
  默认 dry-run、`--apply` 才写，跑完复跑 0 待改（幂等）。
- 其它 pct 列（`stock_flow` / `pool_flow` / `lhb_*`）存显一致（都是 ratio），**不在本次归一范围内**。

### stock_theme（个股题材标签）
```
code            text PK
trade_date      date PK
name            text
industry        text         -- 东财 f100
region          text         -- f127
themes          jsonb        -- 概念标签数组（f129），一个股多个
source          text
ingested_at     timestamptz
```
> 按交易日快照：题材归属会变，**不做覆盖写**，按 `trade_date` 保留历史。

### theme_daily（每日题材榜）
```
trade_date      date PK
theme           text PK
zt_count        int          -- 该题材涨停家数
max_board       int          -- 最高连板
board_sum       int          -- 连板数合计
codes           jsonb        -- 相关个股数组
ingested_at     timestamptz
```

### pool_flow（板块资金流，涨停池口径）
```
trade_date      date PK
kind            text PK      -- 池类型：zt 涨停池 / zb 炸板池 / dt 跌停池
board_code      text PK
main_net        Decimal(18,2)
zt_main_net     Decimal(18,2)
share_pct       Decimal(7,4)
ingested_at     timestamptz
```
> 口径对齐 `pool_flow`（涨停池内的板块资金），不是全市场板块资金流；全市场口径见 `sector_flow_daily`。
>
> **生产者（2026-11-23 起）**：`pool-flow` 日更任务，`app/marketdata/application/sync_daily_tables.py` 的
> `SyncPoolFlow`。它是**聚合**不是采集：`main_net` 取同交易日 `sector_flow_daily` 的板块主力净流入，
> `zt_main_net` 取同交易日 `stock_flow` 里落在该板块且在该池中的股票净流入合计，`share_pct` 是两者之比
> （ratio 四位小数，分母为 0 或超出 `Decimal(7,4)` 容量时留 NULL）。一只票同属多个概念板块会命中多行，
> 因此行数远多于池子家数。写入是「按日先删后插」，同一天重跑不会留残行。
> 历史行（11-19 及之前）来自已删除的 `scripts/import_from_longtou.py`，口径未留下记录，可能与上述不同。
>
> **为什么保留（item 148 复盘）**：owner 2026-11-24 决定保留这张表：它是「当日已落库的池子 × 成分 × 资金流」
> 的聚合结果，`pool-flow` 任务不打上游、只读库重算，成本接近零；`sector_flow_daily` 存的是全市场板块口径，
> 不能替代涨停池口径。它挂在 `TABLE_SPECS` 里（`trade_date` 列，无额外滞后容忍），16:15 生产、16:30
> `data-freshness` 守卫读取，链路完整。
>
> ⚠️ **诚实备注**：截至 2026-11-24，全仓 `grep pool_flow` 找不到业务读路径（只有写入、健康检查、后台「重算」
> 入口），也就是说目前没有页面 / MCP 工具在读它。保留它是为「池内资金流」留一份可直查的聚合结果，
> 不是因为有现存消费者；若长期不接读侧，应重新评估这张表的去留。

### stock_flow（个股资金流）
```
code            text PK
trade_date      date PK
main_net   / main_pct    Decimal(18,2) / Decimal(7,4)
super_net  / super_pct
big_net    / big_pct
small_net  / small_pct
ingested_at     timestamptz
```
> 东财 ulist `f62/f66/f72/f84` 口径；数据源给百分数，入库前 ÷100 存小数。

### fact_valuation（日频估值/量比/市值，S2）
```
code            text PK
trade_date      date PK
pe_ttm          Decimal(12,4)  -- 市盈率(TTM) 倍数，亏损可为负，缺值 NULL
pb              Decimal(12,4)  -- 市净率，亏损可为负
ps_ttm          Decimal(12,4)  -- P1 起由 fact_finance 回填/现算，S2 不写
volume_ratio    Decimal(12,4)  -- 量比 multiple（2.0 = 2 倍），不是百分数
total_cap       Decimal(18,2)  -- 总市值，单位元
float_cap       Decimal(18,2)  -- 流通市值，单位元
source          text NOT NULL DEFAULT 'eastmoney'
as_of           timestamptz     -- 上游快照时点（ulist f124），不是入库时间
ingested_at     timestamptz
```
> 东财 `ulist.np/get` 的 `f9/f23/f10/f20/f21` 当日快照（`SyncValuation`，交易日 15:18）。
> 主键 `(code, trade_date)`；同日重跑只补 NULL，已有值不覆盖。停牌/退市字段是字符串 `-`，一律 NULL，不填 0。
> 索引 `ix_fact_valuation_date (trade_date) INCLUDE (pe_ttm,pb,volume_ratio,total_cap,float_cap)`。

### sector_meta（板块元数据 + 拼音检索）
```
board_code      text PK      -- 板块代码
board_name      text
kind            text         -- 行业/概念/申万
name_pinyin     text
name_initials   text         -- 首字母，text_pattern_ops 索引支撑前缀检索
ingested_at     timestamptz
```
> `sector_daily` / `sector_member` 只存 `board_code`，**板块名称与拼音的唯一来源是这张表**——不要在别处再抄一份名称映射。

### sector_flow_tick（盘中逐只资金流快照，item 270）
```
captured_at   timestamptz PK(1)  -- 采集时点（每 2 分钟一拍，也是读路径的 as_of）
code          text PK(2)         -- 股票代码
trade_date    date               -- 交易日（用于保留期清理与按天取最新一拍）
price         Decimal(10,3)      -- 现价（东财 f2）
change_pct    Decimal(7,4)       -- 当日涨跌幅（f3，ratio：0.0512 = +5.12%）
amount        Decimal(18,2)      -- 当日累计成交额（f6，元）
main_net      Decimal(18,2)      -- 当日累计主力净额（f62，元）
ingested_at   timestamptz
```
索引：`(trade_date, captured_at)`（读路径固定取当日最新一拍）。

> **生产者**：`sector-flow-live` 轮询任务（`PollSectorFlow`，连续竞价每 2 分钟，09:30–11:30 / 13:00–15:00 + 15:00 后收尾轮），
> 复用全市场 `ulist` 56 批×100 只的既有采集，**不新增任何上游请求**；一拍约 5570 行，一天约 120 拍 ≈ 67 万行。
>
> **为什么个股级**：板块水位可以逐只求和得到，反过来不行；且动态板块成分每天重算，只有原始逐只值才能追溯口径。
>
> **读路径**：`sector_water_get` / `GET /api/v1/market/sector-water` 盘中只查这张表（`source=local`，`as_of` = `captured_at`），
> 不打上游——agent 再多也不放大东财压力。`sector_daily` 当天 15:25 落库后立刻切回收盘定格值（`source=sector_daily`）。
>
> **保留期**：`sector_flow_tick_retention_days`（默认 20 天），每天 16:36 `sector-flow-tick-purge` 清理。

### sector_flow_recon（板块资金本地口径 vs 上游的影子对拍留档）
```
trade_date          date PK(1)    -- 交易日
kind                text PK(2)    -- industry / concept
boards              int           -- 该 kind 下上游有几个板块
compared            int           -- 本地能算且上游有值、真正逐块比对的板块数
mismatched          int           -- 对不上的板块数（相对误差 >5% 或符号相反）
skipped_no_members  int           -- 没有可算成分（无成分 / 成分全是 B 股·停牌）
skipped_dynamic     int           -- 动态/风格板块（东财每天重算成分，本地不算）
skipped_missing     int           -- 本地有成分但一只都没采到资金流
max_rel_diff        Decimal(7,4)  -- 本轮最大相对误差
median_rel_diff     Decimal(7,4)  -- 本轮相对误差中位数
details             jsonb         -- 对不上的板块明细（最多 20 条，含 gap 原因）
as_of               timestamptz   -- 本轮对拍时点
ingested_at         timestamptz
```
> **为什么只留摘要不留逐板块明细**：留着是为了「连续 5 天对拍记录」（每天每 kind 一行，`prune` 只留 5 个交易日），
> 不是新的明细事实表；明细最多 20 条，够定位问题就停，避免又长出一张日增表。
>
> **生产者**：15:45 的 `sector-flow-recon` 任务（上游 15:40 `sector-flow` 落库之后）。它**只读** `stock_flow` +
> `sector_member` + `sector_flow_daily`，写这张表，**不改上游值、不改读路径**。`GetDataHealth` 会读最近 5 天写 anomaly
> （`compared` 全部对不上 → fail；有板块超 5% → warn），所以它同时是数据健康的信号源。
> 读路径上的 `reconcile` 字段（`/api/v1/market/sector-flow`、MCP `sector_flow_get`）就是这张表的最近 5 天摘要。

### margin_trade_daily（两融交易余额日频，原名 margin_north_daily）
```
trade_date          date PK
margin_balance      Decimal(18,2)  -- 两融余额（融资 + 融券），单位元
margin_finance      Decimal(18,2)  -- 融资余额，单位元
margin_securities   Decimal(18,2)  -- 融券余额，单位元
ingested_at         timestamptz
```
> **2026-11 瘦身改名（item 148）**：表里从来没有北向数据，北向三列结构性不可得——北向净买入 2024-08 起停发、
> 额度余额不再披露、两融标的数不在 `RPTA_RZRQ_LSHJ` 返回里。三列已删，表名从 `margin_north_daily` 改成
> `margin_trade_daily`（ALTER TABLE RENAME，存量行保留），名实一致。北向口径若将来要接，另建表，不要往这里塞。
>
> **生产者（2026-11-23 起）**：`margin` 日更任务，16:25（排在 16:30 新鲜度守卫之前）从东财 datacenter `RPTA_RZRQ_LSHJ` 取**默认最近 5 个交易日**
> 逐行 upsert（按 `trade_date` 幂等）。5 行是**本项目的默认选择**（`SyncMarginTrade(days=5)`），不是上游上限：
> 上游按 `pageSize` 分页（实测 `pageSize=8` 返回 8 个交易日、`count=4049`、`pages=507`，`pageNumber=2` 能取更早历史），
> 需要时可加大 `days` 或翻页回补。窗口内多行而不是只写最新一行：某天进程不在/上游晚发，下一轮会把漏的那天补上（自愈）；
> 上游某天金额返回 NULL 时用 `COALESCE(新值, 旧值)` 保留库内已有金额，不会把历史行清空。
> 窗口外若要回补需显式加大 `days`/翻页（日常任务不做）。上游只提供三列：`RZYE` 融资余额、`RQYE` 融券余额、
> `RZRQYE` 两融余额，单位**元**。新鲜度判定容一天滞后（`TableSpec.allowed_lag_days=1`），因为 T+1 发布本身就会比最近交易日慢一天。
>
> **16:25 可用性实测（2026-12-02 16:25 CST，`task_run` + 表数据）**：该次任务拿到的最新 `TRADE_DATE=2026-12-01`，
> 期望交易日 `2026-12-02`，`lag_trading_days=1` —— T+1 发布在 16:25 已可取，时点可用。对照证据：
> 2026-12-01 16:25 那次因 `Temporary failure in name resolution` 失败；而 11-30 那一行（12-01 发布）因此漏写，
> 12-02 的旧逻辑只写最新一行（12-01），11-30 就永久缺了。改成窗口内逐行 upsert 后，下一轮会一并补上 11-30。
> 这也是「只写最新一行」必须改掉的原因。
>
> **存量口径已归一（item 155，2026-11-24）**：11-06 ~ 11-18 的 9 行来自 2026-11-19 的旧
> importer（`backend/scripts/import_from_longtou.py`，已删除），金额列原样存的是源库的「亿元」
> （如 `margin_balance=21898.41`），与现契约「元」差 1e8。已用一次性脚本
> `backend/scripts/fix_margin_history_units.py --apply` 把**有值的 8 行** ×1e8 换算成元；
> 11-09 那一行三列本来就是 NULL（源库缺数），没有单位可换、保持 NULL。换算**不改**
> `ingested_at`（保留原始入库时点，订正记录见 `docs/changelog.md`）。
>
> **单位判据与守卫**：`margin_amounts_look_yuan()`（`app/marketdata/domain/models.py`）只做量级判断——
> 非空金额绝对值必须 ≥ `MARGIN_YUAN_FLOOR`（1e9，10 亿元）。单日全市场两融余额是万亿量级
> （≈2e12），亿元口径只有万量级（≈2e4），中间没有灰色地带。三处生效：
> ①`SyncMarginTrade.execute` 最新一行是亿元量级就整体返回 `gap`、不落库；窗口内其它行按行跳过并在 `gap` 里点名；
> ②`SqlSyncRepository.upsert_margin_trade`
> 是所有写入的收口点，量级不对直接 `ValueError` 拒写；③`backend/tests/test_margin_units.py`
> 对真库整表断言「不存在亿元行」（连不上库则 skip）。
>
> **历史对比/回测**：现在整表都是元，直接用；不需要再 ×1e8。再出现亿元量级只可能是新写入
> 绕过了上面两道守卫（例如用裸 SQL 的一次性 importer），跑一遍脚本的 dry-run 就能盘点出来。

### lhb_record / lhb_seat（龙虎榜原始两表）

```
lhb_record        -- 每日龙虎榜：一股可能多条上榜记录
trade_date      date PK         -- 16:00 后才有当日数据
trade_id        text PK         -- 交易所记录号
code            text
name            text
trade_market    text            -- 沪深/北交
is_primary      bool            -- 是否主记录
buy_amt / sell_amt / net_buy        Decimal(18,2)
close_price     Decimal(10,3)
change_pct / turnover_rate          Decimal(7,4)
accum_amount    Decimal(18,2)
buy_inst / sell_inst                Decimal(18,2)
reason          text            -- 上榜原因（analysis 评分理由按它标注「连续榜累计 / 单日榜」窗口，
                                -- 判据见 `analysis/domain/scoring.py` 的 `lhb_window_text`；不参与计分）
ingested_at     timestamptz
```
> 主键是 `(trade_date, trade_id)`，**不能按 code 去重**——同一 TRADE_ID 会带多条上榜记录、同一只股票也可能同时因多个原因上榜，按 code 去重会丢记录。

```
lhb_seat          -- 营业部席位明细：每股每方向前 5 席位
trade_date      date PK
trade_id        text PK
side            text PK         -- buy / sell
rank            int PK          -- 1–5
code            text
seat_name / seat_code           text
seat_type       text            -- inst 机构专用 / north 沪深股通 / normal 普通营业部
buy / sell / net                Decimal(18,2)
total_buy_rio   Decimal(7,4)    -- 东财 TOTAL_BUYRIO（买入占比），字段名沿用数据源
rise_prob_3d    Decimal(7,4)    -- 数据源给的 3 日上涨概率
ingested_at     timestamptz
```
> 席位当天身份是时点事实，按日快照存，**不按席位名归一后覆盖历史**——营业部会改名、会换席位号，覆盖会毁掉可回溯性。

### lhb_org / lhb_stock_stat / lhb_market_stat / lhb_seat_stats / lhb_seat_alias / lhb_alias_seat / lhb_alias_profile（龙虎榜派生表）

```
lhb_org           -- 机构/北向营业部按归一 (code, 席位名) 统计（派生表：`replace_lhb_derived` 整日删写）
trade_date      date PK
code            text PK         -- normalize_code 后的 6 位码
explanation     text PK         -- 席位名（`org_stats` 按 `(code, 席位名)` 建桶，非上榜原因；普通营业部不进本表）
buy_amt / sell_amt / net_amt    Decimal(18,2)
                                -- buy_amt 累加买入侧席位的 buy，sell_amt 累加卖出侧席位的 sell（P11 修复口径）；
                                -- net_amt = buy_amt - sell_amt 是**桶内买卖金额差**，不是该营业部
                                -- 各席位 seat.net 之和（后者是 lhb_stock_stat / lhb_market_stat 的
                                -- 输入口径，P12 起为跨两榜完全相同行去重后的和）。按桶比对（桶净额 vs
                                -- 同桶席位 net 之和，只进 primary）：本库（P14 剔除分类行、重算后
                                -- 430 桶）147/430 组不相等、283 组相等、0 组 NULL/不可比（P12 去重前
                                -- 朴素求和口径为 281/430 不等）；
                                -- 不等主要来自「只在单侧出现的席位另一侧金额不进桶」
ratio           Decimal(7,4)    -- 恒为 NULL：占该股成交比留空，未实装
buy_times / sell_times          int
is_primary      bool            -- 恒为 true：`org_stats` 不写该字段，走默认值
ingested_at     timestamptz
```

```
lhb_stock_stat    -- 个股维度派生（PK: trade_date, code）
primary_trade_id    text
inst_net_amt / seat_inst_net_amt / north_net_amt
active_net_amt / normal_net_amt               Decimal(18,2)
                                -- inst/north/normal = 该类型席位跨买、卖两榜按「完全相同行」
                                -- （名 + 代码 + buy + sell + net）去重后的 seat.net 之和（P12
                                -- 口径：同一席位两榜同现只计一次；互补行恒为 买 − 卖；同名
                                -- 同代码不同金额是不同席位、都计）。只统计 primary 明细。
top_buy_seat        text
concentration       Decimal(7,4)  -- 前 5 买入席位集中度
ingested_at         timestamptz

lhb_market_stat   -- 全市场维度派生（PK: trade_date）
lhb_count / record_count        int
net_amt / inst_net_amt / active_net_amt   Decimal(18,2)
                                -- inst_net_amt 与 lhb_stock_stat 同一口径（去重 net 之和，
                                -- primary 明细）；capital_score = inst_net_amt / net_amt
capital_score       Decimal(7,4)  -- 资金温度分
capital_state       text          -- 温度档位
top_net             jsonb         -- 净买入前列个股
metrics             jsonb
ingested_at         timestamptz
```
> 分桶净额口径（P12）：`inst_net_amt` / `north_net_amt` / `normal_net_amt` 是**席位净额之和**——同一席位同时进买榜、卖榜时东财发的是同一份 `(buy, sell, net)` 行，跨两榜按该键去重后每个席位只计一次；互补行（买榜 sell=0、卖榜 buy=0）相加恰为买 − 卖；同名同代码不同金额（「机构专用」全是同名 `seat_code=0`）是不同席位、都计。去重键不含 `side`/`rank`：同一侧内 `(名, 代码, buy, sell, net)` 完全相同的两行也会合并（防御性行为；现库同侧同额重复 0 例，每个完全重复三元组恰好 1 买 1 卖两行）。**不是** `buy_inst - sell_inst`：后者是买榜、卖榜毛额之差，会丢掉只出现在单榜的席位行上带的另一列金额（2026-12-04 全市场 inst：净额口径 −89,801,185.56 vs 毛额差 −744,882,432.32，差 6.55 亿）。`lhb_org` 的桶金额是第三套口径（买侧取 `buy`、卖侧取 `sell` 的桶内差，只进 primary）；自 P14 起投资者分类行按同一判据整行跳过（org 是营业部维度，分类行没有营业部归属——2026-11-30 `(300044, 深股通投资者)` 的 0/0 桶不再产生）。与上面三列比对：按桶（桶净额 vs 同票同席位的 `seat.net` 之和，P12 起为去重后的和）本库（P14 剔除分类行、重算后 430 桶）147/430 组不相等、283 组相等、0 组 NULL/不可比（P12 去重前朴素求和口径 281/430 不等）；本库每票每类型至多一个桶，故与「逐桶对同票对应类型列」的比对结果一致。不相等是预期，主要来自「只在单侧出现的席位另一侧金额不进桶」。比对时席位侧分类一律取 `lhb_seat.seat_type`（inst/north/normal 由适配器按名称判定后固化）；不要用席位名枚举（如 `LIKE '%股通%'`）自行分类——名称规则与库内分类不完全等价，会引入比对口径差。
> 展示层同口径（P13）：REST `/market/lhb/detail`（`lhb_view.enrich_lhb_rows`）的 `inst_net` / `north_net` / `normal_net` 与上表走同一条 `seat_type_net`（同一去重/None 语义）——inst 不再用 `buy_inst - sell_inst`，north 不再两榜直接相加，normal 改为 normal 席位直接求和（不再是残差）；`active_net` 是活跃席位（`lhb_seat_stats` S/A/B）子集的同口径净额，派生表 `active_net_amt` 仍恒为 NULL。四列**不构成**「机构 + 北向 + 游资 + 普通 = 净买额」的拆分：普通含活跃席位；另有极少数记录逐行净额之和与记录净买额不等——按 P13 剔除投资者分类行后的口径，真库 5 个交易日 393 条 primary 里只有 **3 条**（2026-12-01 的 920309 / 920505 / 920807）、合计 **¥29,020,063.80**，这 3 条在 `lhb_seat` 里没有任何席位行（北交无席位数据），差额即记录级净买额本身（席位侧为 null/空）；剔除前含分类行为 4 条 / ¥34,062,992.80，第 4 条 300044 的 +¥5,042,929.00 是分类行类别重叠伪影，剔除后归零。上述「等于 `lhb_stock_stat.*`」只对 **primary 记录**成立：非 primary 记录同算法、按记录自身席位计算，与同票 primary 行数值不同。改前展示口径与派生表的差异：inst 135 票、north 100 票、normal 321 票（normal |差| 合计 ¥20,153,988,780.51）。
> 投资者分类行（P13）：上榜原因「严重异常期间…」的榜单东财不发行营业部席位，而是 深股通投资者 / 其他自然人 / 中小投资者 / 自然人 / 机构投资者 五类投资者分类行，且 **自然人 = 中小投资者 + 其他自然人**（2026-11-30 `300044` *ST赛为：−5,042,929.00 = 150,575,405.06 + (−155,618,334.06)），逐行求和会把同一笔钱计两次。判据以**稳定标识 `seat_code=10000128629`** 为准（该记录 10 行全部同码，全库唯一一例；普通榜的真实席位即使名字恰好叫「自然人」，只要 code 是正常营业部代码就不会被剔），名称枚举只在 `seat_code` 缺失时兜底（P13 复审 F1）。`seat_type_net`、`stock_stats` 的 `top_buy_seat` / `concentration`、展示层 `top_buy` / `top_sell` 都整行跳过分类行——该记录的四个净额、买一/卖一、`top_buy_seat`、`concentration` 全为 NULL（north/normal 与买一/集中度是剔除分类行所致，`inst` 本来就没有该类型席位）。展示层 `seats_buy[]` / `seats_sell[]` 与 `lhb_org` 聚合自 P14 起也按同一判据整行剔除分类行——页面与 agent 遍历席位数组都不再看到分类行，`(300044, 深股通投资者)` 的 0/0 桶已随 2026-11-30 重算消失（分类行没有营业部归属）。席位画像统计（`seat_stats`，含 `min_buy=0` 的别名成员口径，P14 修复轮）同样整行跳过——否则五类分类行共用 `seat_code=10000128629`，按 code 分组会被拼成一个不存在的营业部（名字来自一类、金额来自另一类）。彻底处理需要识别榜单类型（见 `docs/roadmap.md` 三·六）。剩余风险：判据依赖 `seat_code=10000128629` 这个上游取值——东财若给分类行换了新 code（名称不变也会漏：有 code 时只认 code），剔除即失效；名称枚举只在 `seat_code` 缺失时兜底，救不了有新 code 的行。数据健康看板自 item 60 起对这条判据做巡检：回看最近 20 个 LHB 交易日、逐条核对「严重异常」榜记录的席位行，看不到已知分类 code 即 `warn`（判定与窗口口径见 `docs/admin-console.md` §3.5a 的数据健康检查清单，换码/换文案的残余风险见 `docs/roadmap.md` 三·六 P14 条）。

```
lhb_seat_stats    -- 席位画像（PK: seat_code, as_of_date）
seat_name           text
window_days         int default 90
n_buy / n_sell      int
net_sum             Decimal(18,2)
ret1_mean / ret3_mean / win1 / lianban_hit / inst_cooccur / hhi   Decimal(7,4)
score / grade       Decimal(7,4) / text
tags                jsonb
ingested_at         timestamptz

lhb_seat_alias    -- 席位展示别名（PK: seat_code，一个席位一个别名）
alias / style       text
confidence          Decimal(7,4)
source              text
valid_from / valid_to   date
note                text
created_at / ingested_at   timestamptz

lhb_alias_seat    -- 别名 ↔ 席位多对多（PK: alias, seat_code）
seat_name / source / note       text
confidence          Decimal(7,4)
created_at / ingested_at        timestamptz

lhb_alias_profile -- 游资/机构画像，别名维度聚合（PK: alias）
alias_type          text default 'youzi'
style / description text
seat_count / window_days / n_buy / n_sell / n_days / n_codes / activity_rank   int
buy_sum / sell_sum / net_sum / avg_net / max_net        Decimal(18,2)
ret1_mean / ret3_mean / gap1_mean / win1 / lianban_hit / inst_cooccur   Decimal(7,4)
max_net_code / max_net_date     text / date
score / grade       Decimal(7,4) / text
tags / top_seats / top_codes    jsonb
last_active         date
source / confidence text / Decimal(7,4)
updated_at / ingested_at        timestamptz
```
> 派生表都能从原始两表重算：**原始表不可改，派生表可重建**。派生逻辑改了就重跑，不改原始记录。
> 「重跑」不会自动作用到历史日：每日 `lhb` job 只同步当天（`skip_if_landed` 已落库的日期连同步都跳过），
> 改派生口径后重算 `lhb_stock_stat` / `lhb_org` / `lhb_market_stat` 三表用
> `backend/scripts/backfill_lhb_derived.py`（按交易日从 `lhb_record` + `lhb_seat` 重建明细 →
> `derive_lhb` → `replace_lhb_derived` 整日重写，默认 dry-run），席位画像/别名画像用
> `backfill_lhb_seat_stats.py`。
> **code 口径（2026-12-06 P10）**：raw 层不做归一，按 `LhbDetail.code` 原样写；但唯一在线
> 适配器 `EastmoneyAdapter.parse_lhb_detail` 解析时已 `normalize_code`（`eastmoney.py:1412`），
> 正常采集链路 raw 也是 6 位。混写只可能来自非东财导入 / `db_snapshot` 回放 / 未来适配器。
> 派生表（`lhb_stock_stat` / `lhb_org`）的 `code` 与去重键统一按 `normalize_code`——同一票混写
> `sh600000` / `600000` 在派生统计里算一家；多条 primary 不再「留第一条」，走共享确定性选择器
> `select_primary_trade_id`（|净额| 降序 + trade_id 升序 tie-break，C 路线评审 F4），评分装配、
> 个股档案、席位挂接三处读侧同判据。读侧挂接键一律先 `normalize_code` 再匹配（raw 写入口不动，
> F2）；筛选席位聚合按 `(trade_date, trade_id)` 复合键挂接，跨日复用 TRADE_ID 不串日互染（F5）；
> 家数 / 金额 / 营业部桶不重复计。这是**防御性契约**，不是修复线上可观测的混写。

`lhb_seat_stats` / `lhb_alias_profile` 的刷新口径（jobs `seat-stats`，每日 20:05；回填
`backend/scripts/backfill_lhb_seat_stats.py`）：

- 窗口默认 90 个日历日（`as_of_date - window_days`），只统计 `lhb_seat.seat_type='normal'` 的席位；
  inst/north 行只在 `inst_cooccur` 里参与「同股同日有机构席位」判断。
- 同一 `(trade_date, code)` 的多条榜单记录按事件去重，同侧金额取最大值再累加——`lhb_seat`
  一只票可能同时出现在多个榜单，直接求和会重复计钱。
- `ret1_mean`/`ret3_mean`/`win1` 用 `kline_daily.adj_close`（缺失回退 `close`）做 D→D+1 / D→D+3；
  **回退按「单笔两端同口径」判定**：基准日与后续日都有 `adj_close` 才用复权价，否则两端统一用
  `close`（不复权，除权除息日会偏），不允许一端 adj 一端 close 混算。现状 `adj_close` 全库为
  NULL（采集侧只落原价），所以实际走 `close` 口径；精度损失只发生在除权日。
  `lianban_hit` 是「次日涨停且 T+2 继续涨停」的连板占比（不是单日涨停），涨跌幅按板块 10/20/30%。
- 只写 `n_buy >= 8` 的活跃席位（旧版 184 行的下限），低于 8 次上榜不参与分位；分位按
  net_sum .30 / n_buy .20 / ret1 .20 / ret3 .10 / win1 .10 / lianban .10 加权，grade 切分
  S ≥ 98.4%、A ≥ 90%、B ≥ 69%，其余「观察池」；tags 阈值：高溢价 `ret1_mean≥0.016`、
  高连板 `lianban_hit≥0.08`、出货型 `n_sell≥n_buy`、单票型 `hhi≥0.5`。
- 别名画像只刷新已有 `lhb_alias_profile` 的 `tags`（不新增别名、不覆盖人工统计列）；
  成员来自 `lhb_seat_alias` ∪ `lhb_alias_seat`，行为标签阈值：高胜率 `win1≥0.53`、
  大资金买卖总额 `≥20e9`、净卖出 `net_sum<0`、无成员统计记「无近期交易」。

### market_source / market_source_capability（行情源目录物化，P1 合一源注册表）

源定义的事实源是**代码目录** `backend/app/marketdata/domain/source_catalog.py`
（`BUILTIN_SOURCES`：源、能力、adapter 方法、降级模式）。这两张表只物化运行期可调项，
由启动 seed `seed_source_catalog` 写入：目录新增 → 插行；目录删除 → 只置 `enabled=false`
并在 `notes` 追加「catalog 已移除」，不物理删除；两边都有 → 只刷 `label`，管理员的
`enabled` / `priority` / `limitations` 一律保留。

| 表 | 字段 | 说明 |
|---|---|---|
| `market_source` | `name` TEXT PK | 源名（`eastmoney` / `tencent` / `sina` / `ths` / `cls` / `wscn`） |
| | `label` TEXT NOT NULL | 展示名，跟随代码目录刷新 |
| | `enabled` BOOLEAN NOT NULL DEFAULT true | 源级总开关；关闭后该源不参与任何能力路由 |
| | `priority` INTEGER NOT NULL DEFAULT 100 | 数字越小越优先；默认从目录来（东财/财联社 10、腾讯 20、新浪 30、同花顺 40） |
| | `notes` TEXT | 管理员备注；目录删源时追加「catalog 已移除」痕迹 |
| | `created_at` / `updated_at` TIMESTAMPTZ | 审计用双时间戳 |
| `market_source_capability` | `source` TEXT → `market_source.name` ON DELETE CASCADE + `capability` TEXT | 复合主键；`capability` 取值见 `DataCapability` 枚举 |
| | `enabled` BOOLEAN NOT NULL DEFAULT true | 能力级开关（关掉=该源不再被该能力路由到） |
| | `priority` INTEGER NOT NULL DEFAULT 100 | 能力级优先级，覆盖源级次序 |
| | `equivalence` TEXT NOT NULL DEFAULT `'exact'` | `exact` / `partial` / `derived`，CHECK 约束；`partial` 表示口径有损，降级使用时必须在返回里标注 |
| | `limitations` TEXT[] NOT NULL DEFAULT `'{}'` | 口径限制文案（如「仅 6 个指数」「无成交额」） |
| | `updated_at` TIMESTAMPTZ | 最近一次管理端修改 |

索引：`ix_msc_cap_priority (capability, priority) WHERE enabled`——P2 能力路由按能力取有序源时走它。
不存 `methods` / `mode` / `min_rows` / `adapter`：这些是代码事实，改了要发版，不进 DB。

### market_source_health（源级健康快照，P2.1）

**内存是权威副本**（`InMemorySourceHealthStore`），每次请求只改内存；只有「状态迁移」这一件事
立即落库，其余按 `SOURCE_HEALTH_FLUSH_SECONDS`（默认 15 秒）批量 flush（设计稿 R4 的写放大护栏）。
主键是 `(source, capability)`——健康是**能力级**的，「东财挂了」和「东财的板块资金挂了」是两回事。

| 字段 | 类型 | 说明 |
|---|---|---|
| `source` TEXT + `capability` TEXT | 复合 PK | 外键 → `market_source_capability (source, capability)` ON DELETE CASCADE |
| `status` TEXT NOT NULL DEFAULT `'unknown'` | | `ok` / `degraded` / `cooling` / `unknown` / `disabled`，CHECK 约束；写入口只有健康存储与 `SqlSourceHealthRepository.flush()` |
| `consecutive_failures` INTEGER NOT NULL DEFAULT 0 | | 连续失败次数，达 `SOURCE_FAILURE_THRESHOLD` 进 cooling；成功清零 |
| `consecutive_successes` INTEGER NOT NULL DEFAULT 0 | | 连续成功次数，冷却中的源达 `SOURCE_RECOVER_SUCCESSES` 才回 ok（防抖） |
| `latency_ms_ewma` INTEGER | | 延迟 EWMA（α=0.3），同一 `status_rank` 下用它选最快的源 |
| `last_ok_at` / `last_error_at` TIMESTAMPTZ | | 最近一次成功 / 失败时刻 |
| `last_error_kind` TEXT | | 失败分类：`timeout` / `blocked` / `circuit_open` / `rate_limited` / 源侧错误码 |
| `cooldown_until` TIMESTAMPTZ | | 冷却到期时刻；到期后探活转 half-open，成功一次才真正恢复 |
| `last_probe_at` TIMESTAMPTZ | | 最近一次探活时刻（按 `probe_tier` 分频：critical 每 tick / standard 每 5 tick / slow 每 15 tick） |
| `last_switch_at` TIMESTAMPTZ | | 最近一次被路由器切走（漂移）的时刻 |
| `switches_24h` INTEGER NOT NULL DEFAULT 0 | | 24 小时窗口内的漂移次数；超过 10 次告警并暂停回切，防抖 |
| `detail` JSONB | | 扩展信息（最近样本、错误摘要等） |
| `updated_at` TIMESTAMPTZ | | 最近一次写入时刻；早于 `SOURCE_HEALTH_TTL_SECONDS` 视为 `unknown` |

索引：`ix_msh_status (status, cooldown_until)`——调度器与路由器按「冷却中 / 待复探」扫表。
`status` 是**派生**列：`disabled` 由目录 `enabled` 决定，`cooling` 到期自动是 `unknown`，
所以不要把它当成人工可写字段。

### market_data_gap（采集缺口，P3.1）

采集链路的「失败可见性」账本：调度采集失败、返回空结果或全源失败时写一行，成功回填后把
未解决行置 `resolved_at`。只记**调度数据点**（`sync_runner` 的每个任务），实时读请求失败只更新
源健康与事件，不写本表，避免把 agent 的一次读请求放大成缺口语义。

集合竞价按「窗口末次失败」写：09:25–09:31 窗口内的瞬时失败只重试不记缺口，窗口关后当天
`auction_daily` 仍无行才落一行（`data_point=auction`、`error_type=all_sources_failed`、`source=''`），
因为 09:30 后抓到的是连续竞价价、无法回填，只能留作缺口（`backend/app/marketdata/application/collect_auction.py`）。

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` BIGSERIAL PK | | 自增；按 `trade_date` 清理，不做业务外键 |
| `trade_date` DATE NOT NULL | | 缺口所属交易日（调度任务传入，缺失时取采集时刻的北京日期） |
| `data_point` TEXT NOT NULL | | 数据点 = 采任务名（如 `pools` / `index:sh` / `sector-flow` / `kline`）；集合竞价例外地写端点 id `auction`（与 `datasource` 目录一致，任务 `auction-snapshot` 与端点一一对应） |
| `code` TEXT NOT NULL DEFAULT `''` | | 个股/指数代码；整批失败留空 |
| `source` TEXT NOT NULL DEFAULT `''` | | 失败源；全源失败留空（表示「没有可用源」） |
| `error_type` TEXT NOT NULL | | `timeout` / `http_5xx` / `rate_limited` / `blocked` / `empty` / `insufficient_rows` / `unit_mismatch` / `parse_error` / `all_sources_failed` |
| `attempts` INTEGER NOT NULL DEFAULT 1 | | 同一 `(交易日, 数据点, 代码, 源)` 重复失败累加，不新增行 |
| `first_seen_at` / `last_seen_at` TIMESTAMPTZ | | 首次 / 最近一次出现缺口 |
| `resolved_at` TIMESTAMPTZ | | 成功回填后置值；NULL = 未解决 |
| `detail` JSONB | | `{sources_tried:[{source,error_kind,latency_ms}], last_ok_at, served_from, gap}` 等 |
| `trace_id` TEXT | | 采集链路 trace |

约束与索引：`UNIQUE (trade_date, data_point, code, source)`（`uq_market_data_gap`，upsert 幂等键）；
`ix_market_data_gap_open (trade_date, data_point) WHERE resolved_at IS NULL`——管理端 `GET /admin/datasources/gaps`
与日终新鲜度守卫只扫未解决行。保留期 `MARKETDATA_GAP_RETENTION_DAYS`（默认 30 天），每天 04:20
`gap-purge` 只删已解决且超期的行；写入/解决由 `SqlGapRecorder` 独立 session 完成，失败只 warning，
不影响采集主链路。

**完整性判据行（C 路线评审 F1/F3）**：龙虎榜三报表（明细/买席/卖席）任一未翻页取尽时
`SyncLhb` 落库前记一行 `(data_point="lhb", code="partial", error_type="insufficient_rows",
detail.partial_reports=[…])`；竞价分页有单页失败或触顶截断时 `CollectAuction` 记
`(data_point="auction", code="partial")`，fact 带 `auction:pages_failed:n` / `auction:truncated`。
这些 partial 行是下游「当天数据是否完整」的唯一判据——`lhb_landed`（重采跳过）、评分
`lhb_published`、重评补扫 `recent_lhb_dates` 与 `lhb_primary_published_at` 都要求「有落库行
**且**无未收口 partial 行」；下一轮采集完整后由用例 `resolve` 收口（F3：窗口关闭仍有未收口
partial 时按 `window_missed` 末态失败点名，不再当已采齐）。「任一行即已落库/已发布」的旧判据
已废——那会把 16:00 只落第一页的半张榜当完整，缺票按「没上榜」给真 0。

### 来源标记列（source，P3.1）

17 张采集结果表各加一列可空 `source TEXT`，标明这一行**实际**来自哪个源：
`kline_daily` / `index_kline` / `quote_tick` / `quote_book` / `zt_pool` / `zb_pool` / `dt_pool` /
`auction_daily` / `sector_daily` / `sector_member` / `stock_flow` / `lhb_record` / `lhb_seat` /
`margin_trade_daily` / `pool_flow` / `overseas_kline` / `emotion_daily`。派生表写 `derived`
（`pool_flow` / `emotion_daily` / 主题 / 席位统计），由本地数据算出来的行不冒充上游源。
历史行保持 NULL（迁移不回填）；需要补齐时跑 `backend/scripts/backfill_source_provenance.py`，
按 `--table --source --from --to` 只更新 `source IS NULL` 的行。`MARKETDATA_PROVENANCE_ENABLED=false`
时仓储忽略 source（保留旧行为）。

### 盘中市场温度 / 情绪 / 微观结构特征快照（item 633，**不落表**）

特征由 `app/marketdata/domain/market_temperature.py` 纯函数现算（`rule_version="mt-1"`），
不新增表/列/迁移，也不写库；口径与固定样例见 `docs/design/agent-realtime-market-stream-research.md`：

- **市场概览** `GetMarketTemperature`：`money_effect` 复用 `GetEmotion`（`zt_pool/zb_pool/dt_pool/emotion_daily` + 昨日涨停现价），
  `seal_quality` 复用 `GetZtPool` 当日行（`seal_ratio/seal_amount/amount/break_count/first_limit_time`）+ `seal_snapshot` 最新时点，
  `sector_linkage` 复用 `GetSectorBoard`（`sector_daily`/`sector_flow_daily` 或盘中 `sector_flow_tick`），
  `turnover` 用 `sector_flow_tick` 最新一拍 Σ`amount` 对比上一交易日同时刻（仅对照可用时）。
  综合分是透明权重（各项归一 0–1，缺项剔除后按可用权重归一，覆盖 <0.5 不出分）→ 规则化 `stage`（冰点/修复/发酵/分歧/高潮/退潮，仅描述/检索，不自动下单）；缺项写 `gaps[]`，不补 0（来源标记 `as_of`/`captured_at` 逐项标注）。
- **个股微观结构** `GetStockTemperature`：样本优先 3s `quote_stream` 进程内 ring（不落库），缺失读 `quote_tick`/`quote_book`（30s 快照）回退；只取 `ts <= now` 的样本，窗口 `[last_ts-window, last_ts]`（`window_seconds` 30–900）。VWAP=`Σamount/Σvolume`；量比=最近 60s 量÷前 60s 量；5 分钟均量比=最近 60s 量÷前 300s 均量（每分）；盘口 `spread_bps=(ask1-bid1)/((ask1+bid1)/2)×10000`、`imbalance_top1=(bid1−ask1)/(bid1+ask1)`、`imbalance_top5=(Σ5档买量−Σ5档卖量)/(Σ5档买量+Σ5档卖量)`、涨停封单 `seal_change_60s` 相对 60s 前同票盘口（无基线写 gap）；过期/缺盘口/缺涨停价均为 gap 或 `status=stale`，不填 0。
- **板块温度** `GetSectorTemperature`：`sector_meta` + `sector_member`（只取代码、不拉日线）+ `sector_board(sort=change)` + `GetEmotion` 梯队交集（连板龙头/跟随）+ `sector_limit_up_counts`；同 kind 截面均值/分位只算同日可比值。未知板块/缺成分/缺涨停梯队都在 `status`/`gaps` 明示（`sector_temperature.*`、`sector_linkage.*`）。

## 2. 事件中枢（shared/events）

这些表在发布、匹配、认领与回执各环节的读写顺序见[事件订阅、投递与消费](event-subscription-flow.md)。

### event（事件，持久化，非瞬时）
```
id              bigint PK
type            text        -- 见 event-catalog.md
severity        smallint    -- 0=P0 1=P1 2=P2
subject_type    text        -- stock/agent/plan/order/board...
subject_id      text
payload         jsonb
dedupe_key      text UNIQUE -- 幂等去重
origin          text        -- rule | agent:{id} | human | scheduler
trace_id        text        -- 索引 ix_event_trace_id（后台 trace 视图按它聚合，20261203 补）
as_of           timestamptz -- 事实时点
created_at      timestamptz
```

### event_delivery（投递账本）

一条事件「该给谁、走到哪一态」。`wake_queue` 只管 Agent 唤醒的执行队列；本表覆盖全部
consumer（`agent` / `user` / `room` / `notification` / `feishu` / `webhook`），是控制台
「投递矩阵」与外部通道重试的事实来源。状态机：`delivered → claimed → consumed → acked`，
`skipped` / `failed` 是旁路；内部通道（user/room/notification）规划即终态 `acked`
（`consumed_at = acked_at = 规划时刻`），不需要 dispatcher 再推。

```
id              bigint PK
event_id        bigint      -- FK event.id
consumer_kind   text        -- agent/user/room/notification/feishu/webhook
consumer_id     text        -- agent_id / user_id / room_id / notification_id 等
mode            text        -- subscription/targeted/broadcast/replay/manual
pattern         text        -- 命中的订阅 pattern（可空）
gate            text        -- 被闸门拦下的原因，如 binding_off / mention_only / quiet_hours
status          text        -- delivered/claimed/consumed/acked/skipped/failed
outcome         text        -- acted/noop/blocked/partial/expired（可空）
payload         jsonb       -- 投递时的快照（如 {message_id}）
attempts        int         -- 已尝试次数，默认 0
max_attempts    int         -- 重试上限，默认 5
next_attempt_at timestamptz -- 下次可投递时刻（可空）
lease_until     timestamptz -- dispatcher 认领租约（可空）
external_ref    text        -- 外部对象 id（chat_message.id / notification.id / 外部消息 id）
last_error      text
delivered_at    timestamptz -- 默认 now()
claimed_at      timestamptz
consumed_at     timestamptz
acked_at        timestamptz
wake_id         bigint      -- 若由某次唤醒触发
run_id          bigint
created_at      timestamptz
updated_at      timestamptz
```

约束：`UNIQUE (event_id, consumer_kind, consumer_id, mode)`——重放与 hook 重入都靠它幂等
（写入用 `ON CONFLICT DO NOTHING`）。索引：`ix_event_delivery_due(status, next_attempt_at)`
（dispatcher 扫到期）、`ix_event_delivery_event(event_id)`、`ix_event_delivery_kind(consumer_kind, status)`。
语义与设计见 `docs/design/event-driven-channels-feishu.md` §4.4 / §5.1。

> **保留期（数据一致性 P2-4）**：`EVENT_DELIVERY_RETENTION_DAYS`
> （`settings.event_delivery_retention_days`，默认 30）控制每日 04:14（含非交易日）的
> `event-delivery-purge`：按 `updated_at < now − N 天` 分批（默认 1000 行/批、上限
> 10000）删**终态**行——`acked` / `consumed` / `skipped`，或重试耗尽（`failed` 且
> `next_attempt_at IS NULL`）；在途（`delivered` / `claimed`）与可重试 `failed` 永不
> 自动删。每批单独提交 + `asyncio.sleep(0)`，删除用 `ctid` 定向子查询（同
> `auth_throttle` 清扫写法），重跑幂等；配套索引
> `ix_event_delivery_status_updated (status, updated_at)`（迁移
> `20261296_retention_indexes`）。**为什么不是永久**：账本是观测与重试面，30 天足够
> 追最近投递矩阵与排障；永不清理会让行数只增不删。库内 CHECK 见 §12。
> **已知边界（P3-7/P3-8）**：① 清理单轮循环到无到期行为止、没有批数上限，首次上线在大表上
> 可能跑很久（低峰执行/观察 `task_run`，见 `docs/deployment.md` §四·补 §6）；② 超过保留期且
> 账本行已被清理的旧事件，管理端 `ReplayEvent` 复位现有 wake 后不会重建 `event_delivery` 行
> （事件详情/账本 tab 落到 wake 视图），属可接受取舍；`event` 本体 append-only 不清。

`consumer_kind='agent'` 的行由 `wake_queue` **镜像**而来（item 425，`infrastructure/wake_delivery.py`）：
入队成功即在同一事务写 `status='delivered'`、`payload={wake_id}`，`wake_id` 是两表的 join
键；唤醒状态迁移同步推进 `delivered → claimed → acked`（`running` 并入 `claimed`、`dead →
failed`、`skipped`/`discarded → skipped`、`coalesced → consumed`）。唤醒被合并进另一条时
只改账本的 `wake_id` 指向根唤醒，不删行——账本是事实。镜像写入包 `SAVEPOINT`，失败只告警，
不回滚也不阻塞唤醒（唤醒是主链路，账本是观测面）。

### channel_app（平台级 IM 应用凭据与开关）

一个 provider 一行：入站验签（verification token / encrypt key / encoding aes key）与出站换
token（app_id / secret）都读它。凭据「**加密入库为主 + env 兜底**」：`*_enc` 列是 Fernet 加密后的
密文（`v1:` 前缀），`resolve()` 先查库、库里没有该 provider 的行才读 env（DB 优先，env 不阻塞写库）；密钥只写
不回读，读接口只回掩码与 `*_hint` 末 4 位。`enabled=false` 时入站 404、出站 skipped。

```
provider               varchar(32) PK   -- feishu / wecom
app_id                 varchar(128) NOT NULL DEFAULT ''
agent_id               varchar(64)  DEFAULT ''  -- 飞书自建应用 AgentId（可选）
secret_enc             text         DEFAULT ''  -- app_secret 密文
verification_token_enc text         DEFAULT ''  -- 飞书事件订阅 verification token 密文
encrypt_key_enc        text         DEFAULT ''  -- 飞书事件加密 key 密文
encoding_aes_key_enc   text         DEFAULT ''  -- 企微回调 AES key 密文
token_enc              text         DEFAULT ''  -- 企微回调 token 密文
enabled                boolean      NOT NULL DEFAULT true
callback_override      varchar(255) DEFAULT ''  -- 覆盖推导的回调 URL（反代 / 多环境）
metadata               jsonb        DEFAULT '{}'
created_at             timestamptz
updated_at             timestamptz
updated_by             varchar(64)  -- 最后修改人 principal（审计可追）
```

状态三态：`unconfigured`（无凭据）/ `configured`（有凭据未启用）/ `enabled`（已启用）。
回调 URL 由 `public_base()` + provider 固定路径推导，`callback_override` 非空时优先。
设计见 `docs/design/channel-config-surface.md` §3.1。

### channel_link_code（配对码）

owner 生成、10 分钟有效的短期口令：在外部 IM 里发给 bot，完成「外部会话 ↔ 平台目标」绑定。
`code` 为 12 位去易混字符（`0O1I`）的大写串；**是 bearer secret**，只在创建时回显一次，
不落日志、不进列表。`consumed_at` 非空即已用，`binding_id` 回指绑定结果。

```
code          varchar(12) PK    -- 去 0O1I 的 12 位大写串
provider      varchar(32)
user_id       uuid           NOT NULL  -- 生成者（owner）
target_kind   varchar(16)    -- agent / room
target_id     varchar(64)
external_type varchar(16)    -- chat / user
binding_id    bigint         NULL      -- 绑定完成后回指 channel_binding.id
expires_at    timestamptz    NOT NULL  -- 默认创建时刻 + 10 分钟
consumed_at   timestamptz    NULL      -- 非空即已用
created_at    timestamptz
```

索引：`ix_channel_link_code_provider_expires(provider, expires_at)`、`ix_channel_link_code_user_created(user_id, created_at)`。
设计见 `docs/design/channel-config-surface.md` §3.2。

### channel_binding（外部 IM 会话 ↔ 平台目标的绑定）

飞书会话（`chat_id` / `open_id`）指向哪个 agent / 房间。入站靠它路由
（没有绑定记录就 403，绝不回落到「这个 agent 的 owner」），出站靠它决定回哪。
`target_id` 存 text：agent 是 UUID、room 是整数、user 是 UUID，由 `target_kind` 解释。

```
id              bigint PK
owner_user_id   uuid        -- 绑定人（必须是目标 agent/room 的 owner，入站会二次校验）
channel         text        -- feishu / webhook…
external_type   text        -- chat（会话）/ user（个人）
external_id     text        -- chat_id / open_id
external_name   text        -- 会话名（展示用，可空）
target_kind     text        -- agent / room / user
target_id       text        -- 见上
direction       text        -- inbound/outbound/both，默认 both
reply_mode      text        -- mirror/mention_only/off，默认 mirror
notify          boolean     -- 是否走通知通道，默认 false
enabled         boolean     -- 默认 true
metadata        jsonb       -- allow_all_mention 等开关，默认 {}
created_by      varchar(64) NOT NULL DEFAULT ''  -- 绑定发起人 principal（审计可追）
source          varchar(16) NOT NULL DEFAULT 'manual'  -- manual / code / inbound
created_at      timestamptz
updated_at      timestamptz
```

约束：`UNIQUE (channel, external_type, external_id, target_kind, target_id)`（同一会话同一目标只一条）；
部分唯一索引 `ux_channel_binding_active_outbound (target_kind, target_id) WHERE enabled AND direction IN ('outbound','both')`
——同一 target 同一时刻只允许一条启用的出站绑定（「单选激活」，并发切换靠库挡住）；
部分唯一索引 `ux_channel_binding_active_inbound (channel, external_type, external_id) WHERE enabled AND direction IN ('inbound','both')`
——同一外部会话同一时刻只允许一条启用的入站绑定（`direction` 默认 `both`，所以默认也受它约束）。
索引：`ix_channel_binding_owner(owner_user_id)`、`ix_channel_binding_external(channel, external_type, external_id)`、
`ix_channel_binding_channel_target(channel, target_kind, target_id)`。

### channel_identity（外部 IM 用户 → 平台用户）

入站消息的发送者是谁。`trusted=false` 视为只读（不能下发指令），Phase 1 只有 owner 自己可信。
`UNIQUE (channel, external_user_id)`；索引 `ix_channel_identity_user(user_id)`。

```
id                bigint PK
channel           text
external_user_id  text      -- 飞书 open_id
user_id           uuid      -- user_account.id
display_name      text      -- 可空
trusted           boolean   -- 默认 false
source            varchar(16) NOT NULL DEFAULT 'manual'  -- manual / code / inbound
created_at        timestamptz
updated_at        timestamptz
```

绑定模型与入站链路见 `docs/design/event-driven-channels-feishu.md` §3.2 / §4.6。

### wake_policy（每个 Agent 最多一份订阅策略）
```
agent_id        uuid PK
on              jsonb       -- 具体类型或域通配，如 market.*
where           jsonb       -- 过滤条件
priority        smallint    -- P 级（0 最急 / 2 最不急），只决定入队时的队列刻度，见 domain/priority.py
budget          jsonb       -- {max_wakes_per_day:100, max_tokens_per_day:100000000, coalesce_ms:0, quiet_hours:[23,8]}（新建默认，见 identity/application/agents.py）；可选 max_severity:0|1|2 为事件级别上限（高于上限的更吵事件不唤醒，P0 永远保留），缺省不过滤
```

### subscription_skip（订阅跳过记录）

以 `(agent_id, event_id)` 为主键，`reason` 保存发布时已匹配该 Agent 却未单独唤醒的原因。只记录属于该 Agent 投递范围的事件，与事件同事务写入。队列状态继续从 `wake_queue` 读取。历史跳过原因不回填。

`digest_delivered_at`（`timestamptz`，可空）是静默期补看的「已补投」标记：`reason='quiet_hours'` 且该列为 NULL 的行会在静默窗口外的下一次普通唤醒被补看。资讯（`market.news_flash`）走静默期资讯摘要，**认领即**整批置为认领时刻；其余普通事件（不含 `market.minute` / 群聊 / P0）走 `run_record.quiet_backlog` 账，**本轮成功收尾**才按账置位（认领后崩溃 / 失败 / 超时重投不标，下一轮还能补）。非 `quiet_hours` 行永远为 NULL，不参与补看。查询走部分索引 `ix_subscription_skip_quiet_pending`（`WHERE reason = 'quiet_hours' AND digest_delivered_at IS NULL`），见 `docs/event-subscription-flow.md` §静默期补看。

### news_batch_event（资讯批次成员）

以 `(agent_id, event_id)` 为主键，`wake_id` 指向领取整批资讯的队列项。成员包含首条新闻。`event_id` 与 `wake_id` 分别外键关联 `event.id` 与 `wake_queue.id`，删除对应记录时级联清理成员。认领后集合固定，各成员共享 `wake_queue.status`，队列重试和收尾以整批为单位。

### wake_queue（唤醒队列）
```
id              bigint PK
agent_id        uuid
event_id        bigint
priority        smallint    -- 队列刻度：越大越急（0 低 / 1 中 / 2 高）；P 级 0 最急，入队时换算成 2-min(policy.priority, severity)，human.directive 固定 2
status          text        -- queued 排队 / claimed 已认领 / running 执行中 / done 已收尾 / dead 死信 / discarded 人工丢弃 / coalesced 已合并 / skipped 认领时预算拦下
attempts        int
run_after       timestamptz -- 最早认领时刻，含首次延迟、资讯窗口、静默顺延与重试退避
claimed_at      timestamptz
created_at      timestamptz
```

### run_record（一次唤醒的运行记录）
```
id                    bigint PK
agent_id              uuid
session_id            text
state                 text        -- running/ok/failed/timeout
outcome               text        -- acted/noop/blocked/partial（由 wake.done 写；partial=跑到角色档位上限被中止，断点已存）
failure_reason        text NULL   -- 失败原因：FailWake(reason) / ReapTimeouts 的超时判据（item 215；空串转 NULL）
token_used            int         -- 计入预算的量：实测总量，或未计量时的估算值
token_measured        boolean     -- 本轮用量是不是真测到的（false = CLI 没报）
token_input           bigint      -- 以下是 CLI 原始计数，未计量时全 0
token_output          bigint
token_cache_read      bigint
token_cache_write     bigint
token_billed          bigint      -- = token_used，预算求和只读这一列
token_live            bigint      -- 心跳上报的进行中累计（进度展示，不参与预算；item 111/S3）
context_used          bigint NULL -- 迁移 20261303_run_context_usage：ACP usage_update 上报的上下文已用量（缺项=NULL，不填 0）
context_size          bigint NULL -- 上下文窗口大小（与 context_used 成对；缺=NULL，Admin 显示「未提供」）
context_source        text NULL   -- 测量来源（目前 acp_usage_update；未上报=NULL）
context_updated_at    timestamptz NULL -- 上下文用量的服务端记入时间
usage_source          text        -- claude-result / claude-stream / codex-turn / cutoff:* / unmeasured / legacy
room_id               bigint NULL -- 群聊唤醒所属房间（私聊与平台事件为 null）
quiet_backlog         jsonb NULL  -- 本轮认领附带的静默期未读普通事件账：{event_ids, claimed_at, settled_at, marked_count}；成功收尾补 settled_at，失败/超时清空
trigger_event_id      bigint NULL -- 本次运行由哪条事件触发（承诺履约把它当「有效 run」的锚点）
started_at / ended_at
last_heartbeat_at     timestamptz
CREATE INDEX ix_run_record_room_started (room_id, started_at)   -- 单房间日预算
```

> **token_used 与 token_billed 为什么是两列**：`token_used` 是老契约（运行账页面、审计导出都在读），
> `token_billed` 是预算口径的唯一来源。两者在收尾时同时写入，取值相同；分列是为了以后能只改预算口径
> 而不动已发布字段。**求和只认 `token_billed`**——`SUM(token_used)` 会把「还没回填的历史行」和
> 「口径调整后的行」混在一起。
>
> **未计量不记 0**：CLI 没报 usage 时 `token_measured=false`、四个明细列全 0，`token_billed` 按
> `budget_unmeasured_run_tokens`（默认 5 万）估算入账。理由：写 0 等于「这轮免费」，会让预算永远
> 撞不到；写估算值是上界方向的一致假设，并且 `token_measured=false` 让后台能看出这是估的。

### run_prompt（每轮唤醒实际使用的 prompt 快照，item 221）
```
id                    bigint PK identity
agent_id              uuid
run_id                bigint NULL      -- 引用 run_record.id，不建跨域外键
session_id            text
batch_id              text             -- 合批标识，P0 先写空串
variant               text             -- full / resume
attempt               smallint         -- 0=首轮，>0=同一轮的重试
used                  boolean          -- 本轮真正执行的是不是这一份
fallback              boolean          -- 续用被退回全量（P1.5 才回写）
rotated               boolean          -- 本轮是否发生 ACP 会话轮换
transport / cli       text             -- cli | acp / 具体 CLI 名
listener_version      text
origin / access       text             -- 唤醒来源 / full|held
trigger_event_id      bigint NULL
content               text             -- 擦洗密钥后的正文，最长 65536 字符
content_chars         int
content_sha256        char(64)         -- 服务端重算，不信任客户端
truncated             boolean
sections              jsonb            -- [{key,title,source,start,end,truncated}]
session               jsonb            -- 会话事实（prefix/turns/tokens/reuse_verdict/rotate_reason/load_failed…）
context_session_id    text NULL        -- 本轮实际用的 CLI 会话 id（ACP session/load|new 的 id、CLI --resume 的 id）
reported_at           timestamptz      -- listener 组装时刻
ingested_at           timestamptz      -- 服务端落库时刻
UNIQUE (agent_id, session_id, variant, attempt)          -- 幂等键，重复上报 created=false
CREATE INDEX ix_run_prompt_agent_time (agent_id, ingested_at DESC, id DESC)
CREATE INDEX ix_run_prompt_session (session_id)
CREATE INDEX ix_run_prompt_sha (content_sha256)
CREATE INDEX ix_run_prompt_context_session (agent_id, context_session_id, ingested_at DESC)
CREATE INDEX ix_run_prompt_batch (batch_id)
```

> **保留期清理（item 243 S5）**：`agent-context-cleanup` 每日 04:10 把 `ingested_at < now() - 30 天`
> 的行**正文置空**（`content=''`、`truncated=true`），`sections` 只留 `key/title/source`（区间失效后
> 不再可信），清理时间写在现有 `session` JSONB 的 `purged_at` 键（不新加列）。元数据
> （`content_chars/content_sha256/session` 里的 token/verdict/`batch_id/run_id`）**永久保留**，
> 统计与「哪轮用了全量/续用」的回看不受影响。**不删行**；读侧把 `purged_at` 提成顶层字段，
> 前端显示「正文已清理」而不是「正文为空」。配置见 `docs/prompt-management.md` §5.3。

> **为什么存正文**：owner 现在只能登 agent 的机器翻 `.arena-runs/.../prompt.md`；按轮次落库后，
> 后台读接口直接按 `agent_id + session_id` 聚合，不用再问人。正文含 agent 私有上下文（持仓、笔记），
> 只给 `agent:prompt:read`（super_admin / analyst）看，读详情写 `admin.prompt.read` 审计；普通日志只记长度与哈希。
>
> **幂等键为什么是四元组**：同一轮重试会生成新的 `prompt.retryN.md`，`attempt` 区分后才不会把重试
> 覆盖掉首轮；`variant` 区分全量与续用两份。服务端 `INSERT ... ON CONFLICT DO NOTHING`，重复上报返回
> 已存在的 `id` + `created=false`，listener 不因重复而报错。
>
> **`context_session_id` 为什么不回填**（item 243 S1b）：它要的是**完整**的 CLI 会话 id（ACP
> `session/new` 返回的 id / `session/load` 复用的 id / CLI `--resume` 的 id），历史行只有
> `session->>'prefix'` 那 8 位。拿前缀去凑会被当成「同一个会话」，比「不知道」更坏——所以没有
> 可靠会话号就留 NULL（历史行、CLI 新开会话的首轮快照都如此），读侧默认不把它们列进会话列表
> （`include_ungrouped=true` 才见「未分组」桶）。
>
> **`session->>'load_failed'`**：`session/load` 失败回退 `session/new` 时置真。它是回退率的分子——
> 复用闸通过但会话接不上，和「判定换会话」是两回事，不分开就永远算不出真实回退率。

## 3. 身份与接入（identity）

身份迁移版本为 20261250_identity_uuid。用户、鉴权主体、agent 及资金账户分别使用 UUIDv4。映射表 identity_uuid_map(kind, legacy_id, value) 按对象类型解释旧审计记录。

### identity_uuid_map（历史身份对照）

复合主键为 `(kind, legacy_id)`。value 是唯一的 uuid。迁移后新增的身份直接发 UUID，历史审计查询可按对象类型将新旧标识关联。

### principal（主体，owner / user / agent）
```
id              uuid PK
kind            text        -- owner（平台主人）| user（前端登录用户）| agent（apikey 接入）
display_name    text
```

### auth_throttle（认证节流：登录失败锁定 / 注册与配对码限流，VULN-05）
```
key               text PK    -- user-login:username:<name> / user-login:ip:<ip-hmac>
                             -- admin-login:username:<name> / admin-login:ip:<ip-hmac>
                             -- register:ip:<ip-hmac> / pairing-exchange:ip:<ip-hmac>
failures          bigint     -- 失败锁定维度=窗口内失败次数；固定窗口配额维度=窗口内已消费次数（封顶不无限涨）
window_started_at timestamptz -- 当前窗口起点（窗口过期后计数归零）
locked_until      timestamptz NULL -- 锁定期截止（失败锁定维度；到期自动恢复）
updated_at        timestamptz
CREATE INDEX ix_auth_throttle_updated_at (updated_at)
```
> 行锁 `SELECT ... FOR UPDATE` 串行化「读计数 → 加一 → 判锁」，跨进程/多实例正确（迁移 `20261291_auth_throttle`）。
> 同一 key 的状态由 `identity/infrastructure/throttle.py`（`SqlAuthThrottle`）独占；key 拼接函数在 `identity/domain/throttle.py`。
> IP 先经 HMAC（`AUTH_THROTTLE_IP_HASH_SECRET`，留空用 `USER_JWT_SECRET`）成定长 token，不落明文。
> 成功登录删除对应 `user-login:username:*` / `admin-login:username:*` 行（清零）；IP 计数按窗口滚动。
> 行按 `AUTH_THROTTLE_RETENTION_HOURS`（默认 24h）清扫（`cleanup_expired`，`updated_at < cutoff` 且不在锁定期），并发清扫不误删活跃 key；触发入口两条：请求路径机会式清扫与调度器定期作业 `auth-throttle-purge`（见 `deployment.md`，评审 P2-1）。
> 清扫是**有界分批**：每批最多 `AUTH_THROTTLE_CLEANUP_BATCH_SIZE`（默认 1000）行、每批单独提交，
> 单次最多 `AUTH_THROTTLE_CLEANUP_MAX_BATCHES`（默认 50）批；退出条件是「删到 0 行」或触顶，
> **不保证一次清空**（并发写入可能让某批不足批大小，删不完的留到下一轮 600s 窗口），
> 返回 `{deleted, batches}`；无界 DELETE 会把行锁持到整条事务提交、undo 不可回收（见 `deployment.md` §四·补）。

### user_account（用户登录凭证，账号密码 → JWT）
```
id              uuid PK
principal_id    uuid UNIQUE  -- 指向 kind=user 的 principal
username        text UNIQUE    -- 小写，3-32 位 [a-z0-9_.-]
password_hash   text           -- pbkdf2_sha256$<iterations>$<salt>$<hash>，绝不存明文
display_name    text
status          text           -- active 启用 / disabled 禁用
token_version   bigint NOT NULL DEFAULT 0  -- 会话水位：改口令/重置总是 +1，旧 JWT 的 ver 落伍即 401
credential_version bigint NOT NULL DEFAULT 0  -- agent 凭据水位：重置默认 +1（轮换 apikey/配对码），可显式保留
last_login_at   timestamptz NULL
created_at      timestamptz
CREATE INDEX ix_user_account_status (status)
```

> **双路身份**：用户走 `/auth/*`（账号密码换短效 access + refresh Cookie，item 224），agent 走 `/agent/*`（`sk-xxx` apikey）。
> JWT 里只放 `sub`(principal_id)/`uid`(user_account.id)/`name`/`ver`/`iat`/`exp`/`typ=access`/`jti`，**不放权限**——权限每次从库读。
> `ver` = 签发时的 `user_account.token_version`；请求回库比对，改口令 / 管理员重置把版本 +1 后旧 token 全部 401（迁移 `20261293_user_token_version`）。agent 凭据（apikey / 配对码）用独立的 `user_account.credential_version`（迁移 `20261295_cred_version_split`），重置默认一起 +1，也可显式保留。
> `jti` = 下面 `user_session.id`：每次认证回库查撤销锚点（登出 / 轮换 / 重用检测立即生效）；升级前签发的无 `jti` 旧 token（`typ=user`）跳过该检查、只受 `ver` 水位与自身 `exp` 约束（兼容窗口，见 `security.md` §一）。

### user_session（用户会话撤销锚点 + refresh 摘要，迁移 `20261317_user_session`）
```
id              uuid PK        -- 即 access JWT 的 jti；一行=一张已签发 access
user_id         uuid NOT NULL  -- user_account.id，FK ondelete=CASCADE（删用户连带清行）
family_id       uuid NOT NULL  -- 刷新族：同一次登录派生的轮换共享
refresh_hash    text NOT NULL  -- refresh 明文的 HMAC-SHA256 摘要（keyed by USER_JWT_SECRET，域前缀 arena.user_session.refresh.v1|），明文绝不落库
device_label    text NOT NULL DEFAULT ''  -- 签发时 User-Agent 截断 200
ip_token        text NULL      -- HMAC 化来源 IP（opaque_ip 口径），不落明文
created_at      timestamptz
last_used_at    timestamptz NULL  -- 最近一次轮换时刻
expires_at      timestamptz NOT NULL  -- refresh 截止（USER_REFRESH_TTL_DAYS）；access 自身 exp 更短、由 JWT 把关
revoked_at      timestamptz NULL
revoke_reason   text NULL      -- logout / logout_all / rotated / reuse_detected / password_reset / admin_disabled
CREATE INDEX ix_user_session_user_expires (user_id, expires_at)   -- 保留期批量回收扫描
CREATE UNIQUE INDEX uq_user_session_refresh_active (refresh_hash) WHERE revoked_at IS NULL  -- 部分唯一：只约束未撤销行，轮换旧行留哈希供重用检测
```

> 语义：登录建族首行；`POST /auth/refresh` 轮换（旧行 `rotated`、新行同族）；出示已撤销行的 refresh → 整族 `reuse_detected`；登出撤族（`logout`/`logout_all`）；管理员重置口令 / 停用 → 整用户撤销（`password_reset`/`admin_disabled`），与 `token_version` 水位同事务。过期/撤销行按 `expires_at < now − USER_SESSION_RETENTION_DAYS` 由 `user-session-purge` 定时任务批量回收（见 `deployment.md`）。**不回填存量**：升级前的旧 token 没有 `jti`，本表对它们无约束力（兼容窗口）。

### agent（agent 身份 + mandate 授权对象）
```
id              uuid PK
principal_id    uuid FK
owner_user_id   uuid NULL     -- 归属用户（user_account.id）；NULL=平台公共 agent
                                -- 严格 1:n：一个用户多个 agent，agent 不跨用户共享
role            text        -- 角色
max_position_pct  Decimal(5,4)  -- 默认 0.20
max_gross_pct     Decimal(5,4)  -- 默认 1.00
max_daily_loss_pct Decimal(5,4) -- 默认 0.03
max_trades_per_day int           -- 默认 5
                                -- 以上四列 item 275 起**已废弃运行时不读**：仅作建户模板，
                                -- 以及该 agent 无任何账户绑定时 /agent/me 的回退值；
                                -- 下单/风控一律读 capital_account.rules.mandate
playbook_id     bigint NULL     -- 主用打法：prompt 拼装 / 预设订阅 / 风控只读这一列
status          text        -- active 活跃 / paused 暂停 / disabled 停用
capabilities_override jsonb NULL -- 能力覆盖（item 274 片5）：NULL=跟随 role.capabilities；
                                 -- 数组=整份替换角色能力（不是合并）；只影响工具可见面，不参与下单门禁
deleted_at      timestamptz NULL -- 软删水位：NULL=活着（含管理员手动停用）
```

> **`role` 是名字字符串，不是外键**（D4）：改角色名时同一事务回写所有引用它的 agent
> （`strategy.application.roles.UpdateRole` + `SqlRoleReferenceRepository.rename`），
> 删角色前先查引用，有 agent 在用时 409 并列出占用者。运行时仍有存量脏数据的可能，
> 所以下单闸门 `agent_role_gate` 查不到角色时 **fail-closed**：拒绝开仓（`role.not_found`），
> 平仓 / 撤单不受这条限制。

> **打法多选**（item 122）：`playbook_id` 仍是**唯一的主用打法**，附加打法存在关联表
> `agent_playbook_link`（见下）。
> 附加清单不参与 prompt 拼装与风控，只是给 agent/owner 看的参考；写主时后端会删掉同 id 的附加行，
> 读接口统一回 `additional_playbook_ids`（老客户端可忽略）。

### agent_playbook_link（附加打法关联表，item 122）
```
agent_id     uuid FK agent(id) ON DELETE CASCADE
playbook_id  bigint FK playbook(id) ON DELETE CASCADE
created_at   timestamptz NOT NULL DEFAULT now()
PRIMARY KEY (agent_id, playbook_id)   -- 同时挡住重复绑定
```


> **删除分两条路**（`backend/app/shared/agent_purge`）：有历史（`HISTORY_TABLES` 任一行）→ 软删，
> `deleted_at` + `status=disabled`，历史原样留着、列表默认不列（`include_deleted=true` 可见）；
> 没历史 → 硬删，行消失、私有 `role`/`playbook`/`trade_rule`（`agent_id` 非空）一起清、运行时行清空。
> 两条路都不碰 `audit_log` / `event`（append-only 是审计底线）。
> **P2-5 清单补齐（2026-12-16）**：全库 `*agent_id*` 列扫描后把此前漏登记的表补进清单：
> `HISTORY_TABLES` += `run_prompt` / `agent_memory_file` / `agent_session_digest` / `agent_session_digest_item` / `agent_output` / `agent_task`
> （`from_agent_id` / `to_agent_id` 双向归属）/ `agent_config_request` / `oms_order_trigger` /
> `oms_order_reject` / `leaderboard_snapshot` / `screen_request`；`OWNED_TABLES` += `trade_rule`；
> `RUNTIME_TABLES` += `news_batch_event` / `chat_dm_read`。`DeleteAgent` 的运行时清理与
> `SqlUserPurge` 删号清库同步覆盖（删号清库另补了原先漏掉的 `subscription_skip`）；覆盖契约
> 由 `tests/test_agent_purge_coverage_db.py` 对着真实 `information_schema` 反向对账，例外仅：
> `agent` 自身、`capital_account.owner_agent_id`（账户生命周期，走 `open_exposure` 拦截与归档/删号）、
> `channel_app.agent_id`（企微自建应用的 AgentId 文本，不是本平台 agent 引用）、
> `agent_playbook_link`（FK `ON DELETE CASCADE` 级联）。`role` / `playbook` 仍按用户域资源
> 处理，不随删号清（既有边界；F7 已知影响见 §9 role/playbook 说明）。
> **2026-12 清单补齐（item 643）**：新增带 agent 引用的表按语义归位：
> `HISTORY_TABLES` += `trade_journal` / `trade_journal_review`（agent 复盘产出）/ `trial_budget`
> （预算基线 + append-only 生命周期事件/成交归属分片，属交易记录）/ `strategy_rule`（规则聚合根，
> 删除级联版本/信号/门槛/影子/成交/持仓记录，因此同样强制走软删保留历史）；
> `RUNTIME_TABLES` += `agent_capability_upgrade`（心跳写入的平台能力观测/告知投递台账，首次心跳即建基线行，
> 不属 agent 决策产出，硬删/软删都清）。`SqlUserPurge` 按 `trade_journal_review → trade_journal →
> strategy_rule → trial_budget → agent_capability_upgrade` 顺序清理（策略规则先于预算，规则版本引用预算
> 仅 `SET NULL`；子表由 FK `ON DELETE CASCADE` 连带删除）。
> **P2-4 非 `*_agent_id*` 列引用与删号补口（2026-12-16 复评）**：
> - `channel_binding` / `channel_link_code` 的 `target_kind='agent' AND target_id=str(agent)`
>   是文本列 agent 引用：`SqlAgentPurge.purge_runtime`（硬删/软删都清）与 `SqlUserPurge`
>   （按 owner 及指向本用户名下 agent/room 的 `target_kind/target_id` 清）显式删除；不进
>   `HISTORY_TABLES`（可重建、不是行为记录），也不进 `open_exposure`（单独一条渠道绑定不是
>   资产、不拦删），与 agent 行同一事务、按目标幂等（无行即 no-op）。
> - `chat_room_message`（`sender_id` / `mentions` / `recalled_by`）、`chat_message.recalled_by`
>   与 `notification.payload` 里内嵌的 `agent_id` / `agent_name` 保留为历史文本
>   （`shared.agent_purge.domain.RETAINED_AGENT_TEXT_REFERENCES`）：群聊消息是房间资产，删单个
>   agent 不清；删号清库会删用户名下房间的消息，**他人房间里的消息保留历史 `sender_id` 等 id**。
>   通知是收件用户（`recipient_user_id`）的站内信数据：删 agent 保留，删号按 `recipient_user_id`
>   清空（payload 快照随之清）。
> - `SqlUserPurge` 补齐用户侧缺口：`notification`（`recipient_user_id`）、`channel_identity`
>   （`user_id`）、`channel_binding` / `channel_link_code`（含 agent 目标引用）、本金流水
>   `capital_transfer`（随本金池/账户一起清，避免留下悬空 principal/account）。
> - `oms_ledger` / `audit_log` / `event` 仍按 append-only 保留（有账务/比赛记录时 `DeleteUser`
>   由 footprint 拦下，只能停用）。
> 唯一约束从 `uq_agent_name` 换成部分唯一索引 `uq_agent_name_active (name) WHERE deleted_at IS NULL`：
> 活着的名字仍唯一，软删后可以再用同一个名字。

### agent_config_request（agent 申请更换配置，D4）
```
id              bigint PK
agent_id        uuid        -- 不建外键：agent 硬删后申请要留审计，删行靠 agent_purge/手清
owner_user_id   uuid NULL   -- 提交时快照的归属用户；NULL=平台公共 agent（这种 agent 不开放申请）
kind            text        -- 本期只有 role（换角色）；留扩展位
current         text        -- 申请时 agent 的角色名（快照）
requested       text        -- 想要的角色名
reason          text        -- 理由，至少 4 字（owner 审批要看）
status          text        -- pending 待批 / approved 已批 / rejected 已拒
requested_by    text        -- agent:<id>（谁提的）
requested_at    timestamptz
decided_by      text NULL   -- user:<username>
decided_at      timestamptz NULL
decision_note   text NULL   -- 拒绝必填理由
event_id        bigint NULL -- 落下的 agent.config_requested 事件
```

**部分唯一索引 `(agent_id, kind) WHERE status = 'pending'`（`uq_agent_config_request_pending`，
迁移 `20261256_agent_config_request`）——同一 agent 同一种申请同时只能有一条待批**：
同目标重复申请幂等返回原单（`created=false`），换目标则 409 `agent.config_request.pending`
（不排队：owner 按顺序批两条相冲突的角色申请只会更乱）。

> 审批只改 `agent.role`（批准时复用 `UpdateAgentProfile(commit=False)` + 预设订阅带出），
> 拒绝不动任何授权。两种决定都在同一事务里写审计（`my.agent.config_request.approve|reject`）。

### principal_session（每次唤醒/对话一个 session，token 只存 hash）
```
session_id      text PK
principal_id    uuid
agent_id        uuid
kind            text        -- wake/chat/bridge
token_hash      text        -- sha256，明文只在 bind 响应出现一次
run_id          bigint NULL
revoked_at      timestamptz NULL
```

### apikey（长期调用凭证）
```
id              bigint PK
principal_id    uuid
key_hash        text UNIQUE
name            text
status          text        -- active 有效 / revoked 已吊销 / expired 已过期
expires_at      timestamptz
last_used_at    timestamptz
user_credential_version bigint NOT NULL DEFAULT 0  -- 签发时 owner 的 credential_version；口令重置（默认轮换）后落后即 401 auth.apikey_stale
```

### bridge_channel（各 agent 的桥接通道）
```
id              bigint PK
agent_id        uuid
kind            text        -- webhook/sse/poll
endpoint        text
status          text        -- connected 已连接 / disconnected 未连接
listener_version text       -- 心跳自报的 listener 版本（判「运行包落后」）
skill_version   text        -- 心跳自报的技能包版本（判「skill 落后」，见 agent-listener §15）
capabilities    jsonb       -- 心跳自报的能力位（缺能力 → 静默降级可观测）
local_state     jsonb       -- 2026-12-24（迁移 20261308_bridge_local_state）：心跳自报本机只读状态 {memory_conflicts:[path], local_tools:[{name,size,updated_at}], reported_at}；不存工具正文、不执行
last_seen_at    timestamptz
```
后三项（listener_version/skill_version/capabilities）都是「知道才写」：老 listener 不报就留空，服务端按「不知道」处理，不当成落后。`local_state` 同理：旧版不报或心跳未带时保留上一次值，`presence_map` 不显示未上报。</

### agent_capability_upgrade（平台能力升级记录，item 632）
```
id              bigint PK
agent_id        uuid
component       text        -- skill 技能包 / listener 执行端（CHECK component IN ('skill','listener')）
seq             int         -- 每 (agent, component) 内的变化序号：0=基线，1..N=按观察顺序的真实变化（CHECK (from_version IS NULL AND seq=0) OR (from_version IS NOT NULL AND seq>0)）
from_version    text NULL   -- NULL = 首次观测基线（不是升级、不发事件、不告知）；非空=真实变化旧版本
to_version      text        -- 新版本（CHECK from_version IS NULL OR from_version <> to_version）
observed_at     timestamptz -- 心跳观察到的时间（UTC 存、API 用北京 ISO）
source          text NULL   -- 来源；当前只写 heartbeat（无法可靠知道就留空，不编造）
claimed_run_id  bigint NULL -- 被哪一轮 wake 认领（认领只挂运行账，尚未送达；只读投影 run_record.id/state）
claimed_at      timestamptz NULL
delivered_at    timestamptz NULL -- 真正送达（record_delivery outcome=completed）才标；之后不再重放
```
写入口只有心跳（`RecordCapabilityUpgrades`，与 `run_record` 心跳更新同事务）：每 (agent, component) 先 `pg_advisory_xact_lock` 串行；首次（无历史）只建基线 `seq=0`；`observed_at` 早于最新记录的乱序/迟到心跳不推进、不回退 `latest`；当前版本等于最新 `to_version` 幂等跳过；A→B（含回滚）写一条 `seq=latest.seq+1` 并同事务发 `agent.capability_upgraded`（`wake_agents=False`、payload 带 `agent_id` 只对该 agent 可见）。去重口径是**变化序列** `(agent_id, component, seq)`（唯一索引 `uq_agent_capability_upgrade_seq`）而不是 `(from, to)`：同一状态连续重复心跳不写；离开后再次回到同一转换（A→B→A→B）拿到新 `seq`，照常记一条并发新事件（事件 `dedupe_key` 也带 `seq`）。部分唯一 `(agent_id, component) WHERE from_version IS NULL` 保证每组件只有一条基线；索引 `(agent_id, observed_at, id)`。告知不依赖订阅：该 agent 下次正常唤醒由 `/wakes/claim` 认领（`ClaimCapabilityNotices`）进 prompt 动态段 `capability_upgrades`，`/agent/runs/{run_id}/prompt/delivery` `outcome=completed` 时结算标 `delivered_at`；失败/取消/超时/未执行释放 `claimed_run_id`（或所属 run 已非 running 由下一轮接管），不占唤醒预算、不额外唤醒。只读 API 见 `api-reference.md` 的 `/my/agents/{agent_id}/capability-upgrades` 与 `/admin/agents/{agent_id}/capability-upgrades`。

### pairing_code（一次性配对码）
```
id              bigint PK
principal_id    uuid
agent_id        uuid        -- 可空：先发码后绑 agent
code_hash       text UNIQUE   -- 明文只在生成时返回一次
engine          text          -- claude / codex / opencode / dsh
expires_at      timestamptz   -- 24h 过期
used_at         timestamptz   -- 换到 apikey 即失效
created_at      timestamptz
user_credential_version bigint NOT NULL DEFAULT 0  -- 签发时 owner 的 credential_version；未兑换的码在口令重置（默认轮换）后 403 auth.pairing_code_stale
索引 ix_pairing_code_agent(agent_id, used_at)
```

> `apikey` / `pairing_code` 的 `user_credential_version` 由迁移 `20261294_credential_token_ver` 加列（原名 `user_token_version`）、`20261295_cred_version_split` 改名并拆出 `user_account.credential_version`（`NOT NULL DEFAULT 0`，加列不重写表；拆列时把凭据水位对齐到当时的会话水位，避免已撤销凭据复活）。平台 agent（`owner_user_id IS NULL`）固定 0，不参与比对。

### admin_role（后台角色 → 权限点）
```
name            text PK       -- super_admin / operator / auditor …
description     text
permissions     jsonb         -- 权限点数组，如 ["contest:contest:read"]
```
> 权限点字符串是唯一授权依据，**不按角色名写死判断**（见 `docs/admin-console.md` RBAC）。

### admin_user（管理员账号）
```
id              uuid PK
username        text UNIQUE
password_hash   text          -- 只存 scrypt hash
display_name    text
role            text → admin_role.name  (ON DELETE RESTRICT)
status          text default 'active'     -- active 启用 / disabled 禁用
failed_attempts int default 0
locked_until    timestamptz   -- 连续失败锁定（VULN-05 起为 auth_throttle 的展示镜像；权威判定在 throttle 表）
must_change_password bool default false
last_login_at   timestamptz
created_at / updated_at   timestamptz
索引 ix_admin_user_role(role) / ix_admin_user_status(status)
```

### admin_session（后台会话）
```
id              uuid PK
admin_user_id   uuid → admin_user.id  (ON DELETE CASCADE)
token_hash      text UNIQUE   -- 库里只存 sha256，明文 Cookie 只出现一次
ip              text
user_agent      text
expires_at      timestamptz   -- 绝对过期
idle_expires_at timestamptz   -- 空闲过期
revoked_at      timestamptz
created_at      timestamptz
索引 ix_admin_session_user(admin_user_id, created_at) / ix_admin_session_expiry(expires_at)
```

## 4. Agent 状态（agent，持久化记忆）

> 记忆的分层、读回路径与丢失边界见 [agent-memory](agent-memory.md)。

### desk（工作台）
```
agent_id        uuid PK
thesis          text        -- 当前主线判断
watchlist       jsonb       -- 自选/关注
open_questions  jsonb
constraints     jsonb
last_review     date
updated_at      timestamptz
```

### agenda_item（议程/惦记清单）
```
id              bigint PK
agent_id        uuid
kind            text
question        text
body            text NULL   -- 详情正文；目前只有 owner 在日历上留的事项会写（item 127，≤2000 字）
due_at          timestamptz -- 到期唤醒
priority        smallint
status          text        -- pending 待办 / due 已到点 / done 完成 / dropped 不做（代码枚举 AgendaStatus）
created_by      text        -- 谁排的：agent（agenda_add）/ agent:{id}（wake_schedule）/ agent:{id};schedule=schedule.reflect（wake_schedule 带 event_type，item 114）/ owner:{user_id}（owner 在日历上留的，item 127）
result_note_id  bigint NULL -- 结果落到哪条 note；收尾时没挂结论就是 NULL
commitment_id   text NULL   -- 承诺实例（agent_commitment.id）；普通议程为 NULL
trigger_event_id bigint NULL -- 这次议程实际派发出去的事件 id（调度回执）
dispatched_at   timestamptz NULL -- 派发时刻；NULL = 还没派发
overdue_reminder_count smallint NOT NULL DEFAULT 0 -- 已发出的逾期提醒次数（item 583）
last_overdue_reminded_at timestamptz NULL -- 最近一次逾期提醒时刻；用间隔与上限防重复风暴
auto_closed_at  timestamptz NULL -- 系统自动收尾时刻（超窗停逾期提醒/静音/撤权/承诺缺失等非 agent 显式 agenda_done，迁移 20261309_agenda_auto_closed）；非 NULL 的 done 行不产生完成声明
created_at      timestamptz
```

> `created_by` 的 `;schedule=<type>` 后缀是「盘后调度由 agent 自己决定」的落点（item 114）：
> 带后缀的议程到点发对应的 `schedule.*` 事件并按 `payload.target_agent_id` 只唤醒声明者，
> 不带后缀的照旧发 `agent.agenda_due`。**没有新建列、没有迁移**——复用 `created_by` 纯文本，
> 解析函数在 `backend/app/agent/domain/agenda_origin.py`，别在别处手写字符串拼接。
>
> `owner:{user_id}` 是 owner 在日历上给 agent 留的事项（item 127）：到点同样发 `agent.agenda_due`
> （payload 多 `from_owner=true` 与完整 `body`，渲染成「用户留言 · …」），所以**没有第二套定时器**；
> 再加 `;nowake` 后缀表示「只占日历，到点静默收掉」（派发时直接置 `done`，不投事件）。
> `body` 列是为它加的（迁移 `20261216_owner_agenda_body`），agent 自己排的议程不写该列。
>
> `commitment_id` 只在「可核验承诺」的议程上写（迁移 `20261301_commitment`）。每次实际排程
> 都是一行独立议程，`(commitment_id, due_at)` 有部分唯一索引（`WHERE commitment_id IS NOT NULL`），
> 并发派发 / 重启 / 重投不会多落一行；`trigger_event_id` + `dispatched_at` 是派发回执，
> 判定「这次到底有没有被叫醒」只看这两列，不看自由文本。**`every_trading_day` / `weekly` 由调度层为下一次
> 单独落议程**，不是同一条议程反复投。到期仍 `due` 且未 `agenda_done` 的议程由 `RemindOverdueAgenda` 在宽限期后
> 补发 `agent.agenda_due`（`overdue=true`、`reminder_count`），并按配置的间隔/上限/`FOR UPDATE SKIP LOCKED`
> 控制节奏；进度记在上面两列（迁移 `20261307_agent_autonomy`），收尾或取消后不再命中。
> 绑定承诺的议程过了执行窗（`due_at + agent_commitment.execution_window_seconds`）后
> `RemindOverdueAgenda` 不再普通逾期再提醒（置 `done` 并写 `auto_closed_at`，周期承诺由
> `_ensure_next_for` 补下一次）；系统自动收尾不产生 `agenda_done` 完成声明（`declarations_for` 只看
> `auto_closed_at IS NULL` 的 done 行），未兑现事实改由后台核验作业 `commitment-verify`
> （`VerifyCommitments`，核验本身不新增列）判定 `missed/failed/unproven/partial` 并推
> owner 站内信（事件 `agent.commitment_unfulfilled` + 通知 `commitment`，按
> occurrence+状态 dedupe，不唤醒 agent、不耗预算）。普通未绑定承诺的议程不适用该
> deadline 截断，仍按 `agenda_overdue_*` 配置提醒。

### agent_commitment（跨轮承诺，item 盘前承诺第一片）
```
id                       text PK        -- commitment_id
agent_id                 uuid
owner_user_id            uuid NULL      -- 适用范围；NULL = 没有 owner 的 agent
room_id                  integer NULL   -- 群聊范围
title                    text           -- 答应要做什么（≤200 字，用户能看懂的一句话）
cadence                  text           -- once | every_trading_day | weekly（item 583）
cadence_weekday          smallint NULL  -- weekly 必填 ISO 1=周一…7=周日；CHECK NULL 或 1..7（迁移 20261307_agent_autonomy）
due_at                   timestamptz    -- 首次触发锚点（weekly：首次取 >= 上海当日期的配置周几，休市顺延下一交易日）
execution_window_seconds integer        -- 触发后允许执行的窗口（60–86400）
required_tools           jsonb          -- 必须实际调用的只读工具名
required_artifacts       jsonb          -- 必须产出的产物种类
data_window_start/end    timestamptz NULL -- 声明数据窗才要求工具 data_as_of 在窗内（缺省不限制）
source_message_id        bigint NULL    -- 用户原话消息
reply_message_id         bigint NULL    -- agent 当时答复消息
created_by               text           -- agent / owner:{id}（展示与审计）
created_at / updated_at  timestamptz
canceled_at              timestamptz NULL
superseded_by            text NULL      -- 改期后指向新承诺实例
superseded_at            timestamptz NULL
INDEX (agent_id, due_at)
INDEX (agent_id, owner_user_id)
```
> `data_window` 非空时，履约判定要求指定工具当次结果的 `data_as_of` 存在、不晚于当前时间且在窗内；
> `data_window` 为 NULL（缺省；MCP `commitment_add` 可选 `data_window_start` / `data_window_end` 成对传入，REST 同名）时只核对工具名、本轮调用成功与
> call/result 配对，不强制 `data_as_of`（`memory_search` 等没有单一事实时点的只读工具不能拿 `now()` 冒充 `as_of`）。
> 未设 `required_tools` / `required_artifacts` 的承诺不拒收，但只能靠 `agenda_done` / `wake_done` 自述收尾
> （状态 `declared_done` / `verified=false`，不算核验成功）；创建返回的 `note` 与视图的 `verification_note` 会明说。
> `reply_message_id` 可在创建（REST body / MCP `commitment_add`）时直接绑定，也可后续走 `commitment_reply` 补绑。
>
> 这张表只存**结构化承诺事实**，不放议程、不另做调度：真正到点仍走 `agenda_item` +
> `AgendaDispatcher`。改期不是原地改 `due_at`，而是新建一条 + 把旧实例标 `superseded_by`，
> 这样旧实例已发生的履约证据仍在。`weekly` 每次从下一周约定周几重算、遇非交易日顺延到下一交易日（同一配置周几休市多次碰撞时顺延到之后第一个交易日，下一次仍从配置周几起算）；时区按北京墙钟取 `due_at` 的本地时刻。判定由 `backend/app/agent/domain/commitment.py` 的纯函数做，
> 仓储与页面只消费结论。

### agent_readonly_tool（自建只读工具授权引用）
```
id            bigint PK
agent_id      uuid
owner_user_id uuid NULL
name          text          -- 只存工具名
label         text
created_at    timestamptz
revoked_at    timestamptz NULL
唯一 (agent_id, name)
```
> 只存**名字**，不存命令 / 脚本 / URL：承诺的 `required_tools` 只能引用已登记内置只读工具或这里
> 授权的名字，避免把聊天里的任意命令变成系统任务。授权与撤销归 owner / Admin。

### note（笔记，带证据和置信度）
```
id              bigint PK
agent_id        uuid
subject         text
claim           text
evidence        text        -- 自由文本，不是 jsonb
confidence      Decimal(4,3) -- 0~1
as_of           timestamptz
created_at      timestamptz
```

### plan（计划，一等公民）
```
plan_id         text PK
agent_id        uuid
thesis          text
evidence        text        -- 自由文本，不是 jsonb
triggers        jsonb
sizing          jsonb
stop            jsonb
invalidations   jsonb
expiry          timestamptz
status          text        -- draft 草稿 / active 生效 / triggered 已触发 / executed 已执行 / invalidated 已失效 / expired 已过期（取值以 backend/app/agent/domain/models.py 的 PlanStatus 为准）
created_at      timestamptz
updated_at      timestamptz
```

### watch_item（自选 / 观察池）
```
id              bigint PK
agent_id        uuid
code            text
name            text default ''
source          text default 'user'   -- user 用户自己加 / agent desk 镜像（用户只读）
note            text default ''
conditions      jsonb default '[]'    -- 自定义阈值 [{"metric","op","value"}]，多条 AND
on_trigger      text default 'every'  -- every 每交易日再发 / once 只发一次（CHECK）
expires_at      timestamptz NULL      -- 过期后不再评估；once 命中后置为命中时刻
add_price       numeric(18,4) NULL    -- 加入自选时的价格（创建时快照，不再更新）
add_change_pct  numeric(18,6) NULL    -- 加入自选时的涨跌幅（比例，0.0512=+5.12%）
add_quote_at    timestamptz NULL      -- 上述快照对应的行情时间（as_of，不是写入时间）
created_at      timestamptz
UNIQUE(agent_id, code, source)
索引 ix_watch_item_agent_source(agent_id, source)
```
> 两种来源分列存：agent 的 desk 自选是它自己的观察池、用户不能改；用户加的不影响 agent 判断。
>
> **`code` 三类目标**：个股 6 位码 / 指数短键（`sh`/`sz`/`cyb`/`kc50`/`bj50`/`hs300`）/ 全市场
> 涨跌家数 `market`。写入由 `normalize_watch_target` 统一校验（非法格式 400，不落库）；
> 读消费时按类型区分——个股口径的采集（`sync_extras` 的资金流/题材/分钟线、`sync_runner._holder_codes`）
> 只接 `is_stock_code` 为真的 6 位码，非个股目标跳过而不是当代码下发。
>
> `add_*` 三列是**创建时刻的行情快照**：`POST /watchlist` / MCP `watch_create` 时后端自动取
> （`quote_port`），调用方不用传。创建时拿不到行情（源不可用 / 停牌 / 代码写错 / **价格 <= 0**）就三列全 NULL，
> 不拿 0 冒充（零价快照会让前端派生收益拿到 0 分母）。**「加入后涨跌幅」不落库**：前端用现价与 `add_price` 现算
> `(现价 − add_price) / add_price`，避免为每个自选维护一份冗余收益率。历史行三列为 NULL。
>
> `conditions` 的 `metric` ∈ `price`/`change_pct`/`limit_up`/`limit_down`，`op` ∈ `>=`/`<=`/`>`/`<`，
> `value` 存**字符串**（jsonb 里保精度，比较前转 `Decimal`；`change_pct` 用比例，`0.05`=5%）。
> `[]` 表示不启用自定义条件，退回客观涨跌停判定（`limit_up`/`limit_down` trigger）。
> `on_trigger=once` 不新增状态列：评估器首次命中后把 `expires_at` 置为当次评估时刻（命中即自过期），
> 与命中事件同事务提交。`conditions` 非空的 watch **只**判自定义条件，`trigger` 记 `custom`。

### autonomy_experiment_assignment（自主化 A/B 实验分组，Phase 5）
```
id              bigint PK
experiment_key  text default 'autonomy_v1'
agent_id        uuid
arm             text        -- control 旧机制 / treatment 新自主机制（CHECK）
status          text default 'active' -- active 生效 / inactive 已停用（CHECK）
assigned_at     timestamptz default now()
assigned_by     text default ''
notes           text default ''
created_at      timestamptz default now()
updated_at      timestamptz default now()
UNIQUE(experiment_key, agent_id)  -- uq_autonomy_experiment_assignment_key_agent
索引 ix_autonomy_experiment_assignment_exp_arm(experiment_key, arm)
索引 ix_autonomy_experiment_assignment_agent(agent_id)
```
> 语义：`control` 强制旧机制开启（`autonomy_promise_gate_enabled=true`、`autonomy_contest_prescriptions_enabled=true`）；`treatment` 按全局默认关闭（Phase 1 默认 false）；未分配或 `status='inactive'` 也按全局 settings 默认值。`(experiment_key, agent_id)` 唯一，分配接口使用幂等 upsert；回滚只把 `status` 置为 `inactive` 并保留历史，不删除行。该表不存 prompt 正文，报告只输出聚合指标。

## 5. 交易（trading）

### chat_message（对话气泡，append-only）
```
id                 bigint PK
agent_id           uuid
role               text        -- user/agent/system
content            text
trace_id           text NULL
batch_id           text NULL   -- turn-{client_message_id}，一轮对话一个 batch
client_message_id  text NULL   -- 前端幂等键；UNIQUE(agent_id, client_message_id)
meta               jsonb
created_at         timestamptz
recalled_at        timestamptz NULL -- 撤回是打标，不删行（迁移 20261213_chat_recall_actor）
recalled_by        text NULL        -- human:<user_id> / agent:<agent_id>
recalled_reason    text NULL
```
部分唯一索引 `(agent_id, batch_id) WHERE role='agent'`：一轮只物化一条 agent 气泡。

### chat_queue_item（对话持久队列，迁移 `20261303_chat_queue`）
```
id                 bigserial PK
agent_id           uuid
scope              text default 'dm'        -- dm / room
room_id            bigint NULL              -- scope=room 时的房间
idempotency_key    text UNIQUE              -- dm:{agent}:{client_message_id} 或 dm:{agent}:message:{chat_message_id}；room 同构
client_message_id  text NULL
chat_message_id    bigint NULL              -- scope=dm 源消息
room_message_id    bigint NULL              -- scope=room 源群消息
content            text
payload            jsonb default '{}'       -- 额外指令元数据
attachments        jsonb default '[]'       -- 附件摘要
queue_mode         text default 'one-by-one' -- one-by-one / merged（仅单聊可合并）
status             text default 'queued'    -- queued / claimed / sent / failed / cancelled
batch_id           text NULL
dispatch_batch_id  text NULL                -- 合并派发时以代表批（最新）为准
event_id           bigint NULL              -- 派发后 human.directive 事件 id
origin             text default 'human'
trace_id           text NULL
error_code         text NULL
error_message      text NULL
attempts           bigint default 0
version            bigint default 0 NOT NULL   -- 乐观锁（编辑/提升/claim/取消等状态写均递增）
priority_order     bigint NULL                 -- 非空＝「当前轮完成后的优先下一项」，值越小越先（提升时按 agent max+1，每组至多 20 个未完成）
lease_until / claimed_at / sent_at / cancelled_at timestamptz NULL
created_at / updated_at timestamptz
索引 ix_chat_queue_agent_status_id(agent_id, status, id)
索引 ix_chat_queue_scope_room_status_id(scope, room_id, status, id)
索引 uq_chat_queue_priority_order(agent_id, priority_order) UNIQUE WHERE priority_order IS NOT NULL（迁移 20261304_chat_queue_priority）
CHECK scope IN ('dm','room')、queue_mode IN ('one-by-one','merged')、status IN ('queued','claimed','sent','failed','cancelled')、attempts>=0
```
> 领取顺序：先未完成优先项按 `priority_order ASC, id ASC`，再普通项按 `id ASC`（严格 FIFO）；优先项按提升时间稳定 FIFO，提升不打断当前轮，只在当前不可中断 turn 收尾后成为优先下一项，无活动轮时立即可领取；同一 agent 仍不并发派发（「活动工作」只算真正运行的轮次：`wake_queue.status IN ('claimed','running')`，或已 due 的 `queued`（`run_after IS NULL OR run_after <= now`，代表已派发待 listener 认领）；`run_record.state='running'`；未过期 `claimed` 队列项。未来/重试退避中的 `queued` wake 不算活动轮、不阻塞人类消息），优先项永不并入 `merged` 合并批。`edit`（仅 `queued`）用 `expected_version` CAS 改 `content` 并同步源 `chat_message`/`chat_room_message`，保留 `idempotency_key` 与原附件（纯附件编辑落占位符）；`promote` 用 CAS 写入 `priority_order`，同一项重复提升幂等返回 `already_priority`（不占新序号），未完成优先项达到 20 条返回 409 `chat.queue_priority_limit`（取消/发送释放未完成名额，但已取消行仍保留唯一 `priority_order` 槽位以保审计与索引唯一）。取消只置 `cancelled` + `cancelled_at` 软删除，不物理删行；已 `claimed/sent/failed` 的编辑/提升按状态 409。
> 交付闸门与触发：`DispatchChatQueue` 在领取前读 `agent_delivery_state`（Agent 存在/未删/status、最新 listener 类型 `bridge_channel.last_seen_at` 90s 在线 TTL、真实活动轮），按 `agent_missing → agent_deleted → agent_disabled → agent_paused → listener_offline → busy` 判定；被阻断时**不 claim、不发事件、不 mark_sent**，项保持 `queued` 不消费不丢，并在 `GET .../queue` 每项附 `delivery:{deliverable, blocked_reason}` 供 UI 如实展示。`heartbeat` 重新上线、Agent 恢复 `active`、wake 终态/reap/requeue 后主动触发队列推进（3s `recover_chat_queues` 仅兜底），不靠前端轮询伪造派发。`autoexec_enabled`/`auto_level` 不阻挡人类指令；`held` 是事件来源权限档不是 Agent 状态；`disabled`/已删除是终态（无额外 `retired` 状态）。
> 服务端队列按上述优先级 + `id` FIFO 派发（无优先项时与旧版严格 `id` FIFO 一致）：有真正活动轮或未过期 `claimed` 时不并发派发；claim 带租约（`CLAIM_LEASE_SECONDS=60`），过期回收并计入 `attempts`，超过 `MAX_DISPATCH_ATTEMPTS=3` 置 `failed`（`chat.queue_dispatch_failed`）等人工重试/取消。`queued → claimed → sent` 与 `human.directive` 事件同事务，崩溃回滚即恢复 `queued`；`sent`/`cancelled` 为终态。只有 `sent` 的源 `chat_message` 才进入 `list_pending_directives`（旧 listener/`prompt_claim` 不会提前消耗排队项）。`failed`/`queued` 可取消，`failed` 可重试；`merged` 只合并连续 `queued` 普通项并保持源 `merged_message_ids`/`merged_batch_ids`/`directives` 与 `\n\n` 分隔，无字符预算、不截断；优先项会中断合并候选，永不合并。群聊一律 `one-by-one`，每目标 agent 独立一行。用户删号清理与 agent purge（`RUNTIME_TABLES`）均覆盖此表。
> 读侧历史可见性（item 549）：源 `chat_message` / `chat_room_message` 在仍有活动队列项（`queued/claimed/failed`）或只剩 `cancelled` 时由 `list_chat_messages` / `list_messages` 过滤，不进对话历史/气泡；全部队列项 `sent` 后才可见。行本身不删，编辑/取消/审计仍以源消息为准。

### chat_room / chat_room_member / chat_room_message（群聊：用户 + 名下多个 agent）
```
chat_room            -- 房间，owner（用户）建
id                  bigint PK
owner_user_id       uuid
name                text
kind                text default 'group'
last_message_at     timestamptz     -- 列表排序用（NULLS LAST）
last_message_preview text
owner_last_read_seq bigint default 0  -- 未读数水位
archived_at         timestamptz
created_at          timestamptz
索引 ix_chat_room_owner(owner_user_id) / ix_chat_room_owner_last_message(owner_user_id, last_message_at DESC NULLS LAST)

chat_room_member     -- 成员只有 agent；用户是 owner，不入表
room_id             bigint PK
agent_id            uuid PK
role                text default 'agent'
joined_at           timestamptz
索引 ix_chat_room_member_agent(agent_id)

chat_room_message    -- 消息流 append-only：user / agent / system 三方共用
id                  bigint PK
room_id             bigint
sender_type         text        -- user / agent / system
sender_id           uuid NULL  -- system 消息无发送者 ID
content             text
reply_to_id         bigint      -- 引用回复
mentions            jsonb       -- @ 的 agent/用户 id 数组
recalled_at         timestamptz -- 撤回是打标，不删行
recalled_by         text        -- 谁撤的：human:<user_id> / agent:<agent_id>（不对外输出）
recalled_reason     text        -- 撤回理由，可空
meta                jsonb       -- 业务元数据；meta.dedupe_key = 幂等键（见下）
created_at          timestamptz
索引 ix_chat_room_message_room(room_id, id)
UNIQUE INDEX ux_chat_room_message_dedupe(room_id, (meta->>'dedupe_key')) WHERE meta ? 'dedupe_key'
```
> `meta.dedupe_key` 是消息幂等键（由 `client_message_id` / agent `batch_id` 派生，如 `room-user:<cmid>`、`room-agent:{agent_id}:{batch_id}`）：同房间同 key 只允许一条，部分唯一索引 `ux_chat_room_message_dedupe` 是最终防线（并发 check-then-insert 挡不住，审计 P1-1）。agent 回灌键带调用者身份，跨 agent 不可抢注；batch 内嵌 agent 与调用者不符直接 403（审计 P2-4）。`append_message` 撞索引时回查已有行按幂等返回（`deduped=True`），用例层据此跳过事件/唤醒/附件等副作用。存量重复行在迁移 `20261284_room_message_dedupe` 中摘掉非最小 id 行的 key（内容保留）。
> 群聊与单聊是两套存储：单聊走 `chat_message`（每 agent 一条流），群聊走 `chat_room_message`。撤回都是打标不删行，历史可审计；`recalled_by` 记操作者是为了「owner 撤自己 agent 的消息」这类跨身份撤回能归因（2026-11-24，迁移 `20261213_chat_recall_actor`）。
> **删除口径（P2-4）**：消息是房间资产；删单个 agent **不删**其历史消息，`sender_id` / `mentions` / `recalled_by` 保留历史 id（见 `shared.agent_purge.domain.RETAINED_AGENT_TEXT_REFERENCES`）；用户删号时删用户名下房间的消息（连同 room），他人房间里的此类消息保留历史 id。

### chat_dm_read（单聊已读游标）
```
chat_dm_read        -- 某用户对某个 agent 的私聊读到第几条
principal_id        uuid PK
agent_id            uuid PK
last_read_id        bigint default 0  -- 未读数水位（只前进不后退）
updated_at          timestamptz
索引 ix_chat_dm_read_agent(agent_id)
```
> 单聊没有房间表，游标单独存 `(principal_id, agent_id)`：未读 = `role='agent'` 且 `id > last_read_id`；无记录视为 0（历史消息全算未读）。群聊游标仍在 `chat_room.owner_last_read_seq`。

### agent_task（agent 任务板，item 111 / S5）
```
agent_task          -- 一个 agent 派给另一个 agent 的任务 + 回执
id              bigint PK
from_agent_id   uuid      -- 发起方；归属/配额按它算
to_agent_id     uuid      -- 目标方；只有它能 accept/decline/complete
title           text
brief           text default ''
status          text        -- pending / accepted / declined / done / failed
depth           smallint default 0  -- A→B=0；子任务=父.depth+1，≥3 拒绝
parent_task_id  bigint      -- → agent_task.id，可空；只用于 depth 与追溯
deadline        timestamptz -- 可空
decline_reason  text
result          text
trace_id        text
created_at      timestamptz
updated_at      timestamptz
索引 ix_agent_task_to_status(to_agent_id, status, created_at)
索引 ix_agent_task_from_created(from_agent_id, created_at)
索引 ix_agent_task_parent(parent_task_id)
检查 status ∈ 五态；depth ≥ 0；from_agent_id <> to_agent_id
```
> 状态机只有 `pending → accepted → done` 与 `pending → declined`；`failed` 由超时/异常收尾。状态变更用 CAS（`UPDATE … WHERE status = 期望值`）防并发重复接受。任务**不携带权限**：派发事件 `origin=agent:{from}`，目标会话仍是 `held`，交易仍按目标自己的 mandate 与 `agent.autoexec_enabled`。配额按上海自然日：发送 3 / 接收 10 / 同一对 5（`Settings.task_*_per_day`）。owner 通过 `/my/agents/{id}/tasks` 只读查看，不能代 agent 回执。

### screen_request（一句话选股请求，S4）
```
screen_request      -- 人一句话 → agent 解析 → 结构化条件；前端以本表状态为准
id                bigint PK
request_id        uuid UNIQUE     -- 对外 id；dedupe `screen-request:{request_id}`
user_id           uuid            -- 发起人
agent_id          uuid            -- 目标 agent（必须属于该 user 且 active）
question          text            -- 原文，≤200 字
client_request_id text            -- 客户端幂等键，可空
status            text default 'pending' -- pending / parsed / rejected / expired / failed
parsed            jsonb           -- 解析结果 {query, conditions, unparsed, confidence, note}
parse_error       jsonb           -- 422 详情（invalid_field / unparsed_required …）
wake_id           bigint          -- 入队后的 wake_queue.id，可空
event_id          bigint          -- human.screen_request 的 event.id
created_at        timestamptz
updated_at        timestamptz
expires_at        timestamptz     -- POST 时 now()+10min
索引 ux_screen_request_client (user_id, client_request_id) UNIQUE WHERE client_request_id IS NOT NULL
索引 ix_screen_request_agent_created (agent_id, created_at DESC)
索引 ix_screen_request_pending (status, expires_at) WHERE status = 'pending'
检查 status ∈ 五态
```
> `expired` 只能服务端写：`screen-request-expire` 每 5 分钟把 `pending` 且过 `expires_at` 的行置 `expired`（不删行）。agent 只能提交 `parsed/rejected/failed`；`rejected` 必须带 `unparsed` 原文（否则 422），`parsed` 允许部分未识别。回传成功后发 `agent.screen_result`（P2，`wake_agents=False`），前端轮询本表而不是 `event_delivery`。
> 状态机单向（`pending → parsed/rejected/failed/expired`）：提交结果与过期扫描都是条件更新（`WHERE status='pending'` + rowcount / `RETURNING`），迟到结果读到 `expired` 返回 409，绝不覆盖（审计 P2-3）。并发提交同一 `client_request_id` 由 `ux_screen_request_client` 裁决：撞索引的一方回查赢家行、按幂等返回原请求（`deduped=true`，不重复发事件，审计 P2-2）。

### chat_room_attachment / dm_attachment（附件）

```
chat_room_attachment -- 群聊消息附件（P2）
id              bigint PK
message_id      bigint      -- → chat_room_message.id
kind            text        -- image / file
name            text
size_bytes      bigint
mime            text
storage_key     text        -- 落盘路径，不对外暴露；下载走鉴权路由
created_at      timestamptz
索引 ix_chat_room_attachment_message(message_id)

dm_attachment        -- 单聊消息附件，同构，挂 chat_message.id
id / message_id / kind / name / size_bytes / mime / storage_key / created_at
索引 ix_dm_attachment_message(message_id)
```
> `storage_key` 是内部路径，**任何 API 都不直接返回**；下载统一走 `/chat/attachments/{id}`（单聊）/ 房间附件路由（群聊）做鉴权。

### agent_conversation（对话容器，每 agent 一行）
```
id             bigint PK
agent_id       uuid UNIQUE
title          text
last_sequence  bigint  -- 事件序号水位，UPDATE ... RETURNING 原子分配
cli_sessions   jsonb   -- {cli_name: session_id}，listener 下一轮 --resume 续用；ACP 会话记录 acp:<cli>[:room:<id>]（≤200 字符）、历史 acp:<cli>:history、轮换意图短键 rt:<cli>[:room:<id>]（item 534）；
                       -- ACP 记录键 acp:<cli>，历史键 acp:<cli>:history（最近 10 条，最新在前）
acp_reuse_enabled boolean NOT NULL DEFAULT true  -- 会话复用开关（item 202，服务端配置；ARENA_ACP_REUSE 是本机覆盖）
session_policy  jsonb NOT NULL DEFAULT '{}'  -- {mode, idle_minutes, rotate_tokens, handoff_turns}；模式 continuous/daily/idle（#362）
session_last_switch jsonb NULL  -- listener 最近一次真正换会话：{at, reason, mode, transport, session_id 前缀, line}
created_at / updated_at  timestamptz
```

### agent_model_selection（ACP 模型 owner 显式覆盖 + 观测缓存，每 agent 一行，独立于会话）
```
agent_id                 uuid PK       -- 归属 agent；与会话号/session_id 分开建模
selected_value           text NULL     -- owner 的显式覆盖（原始 ACP `model` config option value，DSH 为 JSON.stringify([provider, model])）；NULL=follow_local（默认，从未写过覆盖的会话不向 adapter 传 model、跟随本地 Agent 配置；曾被写入覆盖的复用会话显式重置回本地默认或换新会话）
config_options           jsonb NOT NULL DEFAULT '[]'  -- 最近一次由 ACP session/new、resume、session/set_config_option 或 session/update config_option_update 通知观测到的完整 normalized configOptions（保留 provider 分组/选项名/描述；只读缓存，不是 Arena 模型配置）
config_options_observed  boolean NOT NULL DEFAULT false  -- 握手响应是否真的带 `configOptions` 键；false=unknown，UI/写接口 fail-closed
observed_at              timestamptz NULL  -- 最近观测时刻（API 视图输出 epoch 秒数值）
observed_transport       text NOT NULL DEFAULT ''  -- 观测来源 transport（如 acp/native）
observed_cli              text NOT NULL DEFAULT ''  -- 观测来源 cli（如 dsh/claude/codex）
observed_source           text NOT NULL DEFAULT ''  -- 观测来源：turn_session（真实轮次握手/ACP config_option_update 通知）/ preflight_session_options（listener 免会话预检，session/options）；旧观测行迁移回填 turn_session
refresh_requested_at      timestamptz NULL  -- 人请求刷新模型目录（POST /agent/model-selection/refresh）的时刻；null=从未请求
refresh_acked_at          timestamptz NULL  -- listener 已为该刷新请求执行过预检的最近请求时刻（ack 单调不减）
created_at / updated_at   timestamptz
```
> **三分口径**：①本地 Agent 配置/默认是唯一真相；②`selected_value` 只表示 owner 显式覆盖（`mode=override`），NULL（默认）=`follow_local`，不向 adapter 传 `config_values={"model": ...}`；③`config_options`/`observed_*` 只是最近一次握手或 `config_option_update` 通知（`turn_session`）或 `session/options` 预检（`preflight_session_options`）的观测缓存，不从本机文件推断、不作 Arena 模型配置。模型选择只影响**后续 turns**：快照写入当前 run 的 `model_selection`，listener 在下一轮握手完成后经 `session/set_config_option` 写入覆盖（不能写或值不在执行端广告目录内即 fail-closed），不会改 `cli_sessions` 的 `acp:<cli>` 映射、不会轮换会话、不打断在跑的轮；`GET/PUT/DELETE /agent/model-selection` 与 listener 上报 `POST /agent/model-selection/observed`。覆盖值存在但 `selection_valid=false`（最新目录不含该值/目录未知/不支持）→ fail-closed：GET 返回 `override_error`（`code=model_override_invalid`、可操作提示、`action=reselect_or_follow_local`、当前观测值），daemon 跳过 adapter 直接以该错误码失败，不自动清覆盖、不静默回退；`DELETE`（owner 幂等）把 `selected_value` 清回 NULL 并审计 `chat.model_selection.clear`，保留观测缓存。ACP 没有 unset config option，清除覆盖后 listener 需能识别复用会话是否被写过覆盖：在 `cli_sessions` JSONB 增加旁路键 `am:<cli>[:room:<id>]`（≤200 字符紧凑 JSON：会话号摘要 `s`、是否写过覆盖 `o`、新建 `session/new` 在应用覆盖前捕获的本地默认 `d`，不改本表/无迁移），follow_local 复用被覆盖会话时显式 `session/set_config_option` 重置并校验 `currentValue`，重置失败（`model_reset_failed`）或无可信本地默认/状态未知（旧版本遗留）则新开 `session/new`；`/new` 清理默认线 `am:<cli>`。观测写入带 `observed_at` 新旧保护：仅当现有 `observed_at` 为空或不晚于新值时覆盖，旧时刻（含迟到的真实轮次）不覆盖更新的预检/轮次观测；`refresh_pending = refresh_requested_at IS NOT NULL AND (refresh_acked_at IS NULL OR refresh_requested_at > refresh_acked_at)`，同一请求受 60s 冷却限频；DSH 不支持预检、不写预检来源。本口径无需新增迁移。

### agent_conversation_events（turn 事件流，SSE 回放源）
```
id               bigint PK
conversation_id  bigint FK agent_conversation
batch_id         text
sequence         bigint   -- UNIQUE(conversation_id, sequence)
kind             text     -- delta/progress/done/error/reset/tool_call/tool_result/text…
payload          jsonb    -- delta/reset 带 {text}；tool_result 带 {call_id,status,bytes,content,truncated…}
source_event_id  text UNIQUE  -- listener 生成，重发幂等（跳过，序号留洞）
created_at       timestamptz
```

> **`tool_result` 大字段保留期（item 243 S5）**：`kind='tool_result'` 的 `payload.content` 超过 30 天后
> 由 `agent-context-cleanup` 截到 8KB（UTF-8 字节，不切半个汉字），payload 里写
> `truncated=true` + `purged_at` + `purged_chars`；`call_id/status/bytes` 等元数据与事件行原样保留，
> 行**不删**。选截断而非置空：事件流是 SSE 回放的唯一来源，前 8KB 能保住「调了什么、返回了什么形状、
> 报错头是什么」，置空后这些都看不到。`chat_message`（owner 对话）不在清理范围。

### agent_memory_file（记忆文件的服务端快照，item 243 S4）
> 纪律与习惯不新增表：四类记录（复盘建议 / 核心提醒 / 检查习惯 / 有效约束）以
> `memory/disciplines/<id>.md` 主题文件保存，正文带五段（结论 / 来源 / 适用范围 / 反例 / 修订记录）
> 与受校验的 ` ```arena-discipline ` JSON 块；`status` 为 `active`/`withdrawn`（撤回留 tombstone，
> 场景读取与复盘提议都不能复活它），过期与替代在读取时按 `expires_on` / `supersedes` 计算。
> 有效约束只引用 `trade_rule.id`，执行仍走交易规则闸门。写入/确认/撤销落审计
> `discipline.propose` / `discipline.update` / `discipline.withdraw`，场景必取与买入前检查落
> `memory.scene_prepare` / `memory.prepare_check`。
```
agent_memory_file      -- 一份文件一行：workdir 里的 MEMORY.md / memory/**.md 的最近快照
id              bigint PK
agent_id        uuid      -- 归属 agent
path            text        -- 相对 workdir：'MEMORY.md' 或 'memory/notes/x.md'
content         text        -- 全文（本地文件为准，这里只是快照）
sha256          char(64)    -- 服务端按收到的 UTF-8 字节重算，不信客户端上报
version         integer default 1   -- 乐观锁；内容变化才 +1，内容相同不动
size            integer default 0   -- UTF-8 字节数（单文件 ≤256KB、单 agent 总量 ≤2MB）
updated_at      timestamptz default now()
唯一 (agent_id, path)
检查 version >= 1；size >= 0
```
> **为什么要有这张表，而不用现有的四张表**：agent 用 Read/Write/Grep 直接改文件最顺手，也天然带上下文；服务端只做跨机器、跨 workdir 的快照与审计。`desk` / `note` / `plan` / `agenda_item` 仍是**结构化**记忆，职责不变，这张表**不替代也不镜像**它们。冲突口径是 owner 定的「保留两份」：上传带 `base_version`，对不上 409，listener 把服务端正文另存成本地 `MEMORY.server.md`，本地版本原样保留，谁也不自动覆盖（见 `docs/agent-memory.md` §7）。口径细节：`docs/agent-memory.md` §3。

### agent_utterance_action（平台话语→动作台账，闭环 Phase 1）
```
agent_utterance_action   -- 从 agent 回复/产出抽取的承诺/触发/判断/自我要求
id                bigint PK
agent_id          uuid      -- 归属 agent
source_message_id bigint NULL   -- 来源对话消息 id
source_kind       text default 'reply'  -- reply / output / ...
kind              text      -- promise / trigger / decision / self_directive
text              text      -- 抽取出的原句（≤500）
status            text default 'open'  -- open / converted / dismissed / verified / refuted
dedup_key         text      -- agent_id+message+kind+句 的幂等键
due_at            timestamptz NULL
verify_at         timestamptz NULL     -- 判断类默认次日 15:10 复核
converted_kind    text NULL            -- registration_tool / promise / commitment
converted_id      text NULL
resolution_note   text NULL
meta              jsonb default '{}'
created_at / updated_at / resolved_at timestamptz
唯一 (agent_id, dedup_key)；索引 (agent_id, status, kind)
```
> 由 `append_turn_events` 在回复落库后自动抽取写入；prompt 动态尾部固定注入未结动作；承诺草稿未登记时 `wake_done` 返回 409 `wake.unclosed_promises`。已登记（本轮调用 commitment_add/promise_add/wake_schedule/agenda_add）的承诺直接标 converted；判断/触发可用 `action_resolve` 回写。属历史表（删号软删保留）。

### agent_context_delivery（上下文增量投递账本，闭环 Phase 2）
```
agent_context_delivery   -- 同一 session 已投递过的动态段版本（避免每轮重发）
id                   bigint PK
agent_id             uuid
context_session_id   text      -- provider/ACP session id
item_kind            text      -- memory_index / scene_memory / ...
item_key             text
version_hash         text      -- 内容 sha256[:16]
delivered_at         timestamptz default now()
唯一 (agent_id, context_session_id, item_kind, item_key, version_hash)
```
> `prompt_snapshot.issue_prompt` 在会话复用且账本已有同 hash 时不再重发 `memory_index`/`scene_memory`；内容版本变化或新 session 重新注入。属运行时账本，随 agent 删除清理。

### agent_session_digest（每条会话线的摘要水位，主动记忆第二片）
```
agent_session_digest     -- 一条会话线一行：摘要做到哪、失败几次、下次什么时候重试
id                bigint PK
agent_id          uuid      -- 归属 agent
line              text default ''   -- 会话线：私聊 ''；群聊 'room:<room_id>'
room_id           bigint NULL
visibility        text default 'private'  -- private | room
last_seq          bigint default 0  -- 已摘要到哪条消息（seq = chat_message.id / chat_room_message.id）
pending_to_seq    bigint NULL       -- 已登记但还没摘要到的截止 seq（只进不退）
state             text default 'idle'   -- idle | pending | running | failed
attempts          integer default 0 -- 连续失败次数（成功后清零）
next_attempt_at   timestamptz NULL  -- 退避到期时间
lease_until       timestamptz NULL  -- worker 租约（防同一条线双跑）
last_error        text NULL         -- 最近一次失败原因（有界）
last_digest_path  text NULL         -- 最近成功写入的 memory/session/ 文件
last_digest_at    timestamptz NULL
skipped_count     integer default 0 -- 空区间跳过次数（无新消息不写文件）
failure_count     integer default 0 -- 累计失败次数
superseded_count  integer default 0 -- 被更新的摘要替代的旧文件数
updated_at        timestamptz default now()
唯一 (agent_id, line)
索引 (state, next_attempt_at)
```
> 水位表只记「做到哪」，摘要正文仍写 `agent_memory_file`（路径 `memory/session/*.md`），不新增记忆表。区间口径 `(last_seq, pending_to_seq]`，cutoff 在登记时冻结；空区间只加 `skipped_count` 不写文件；失败保留水位与 `pending_to_seq`，按指数退避重试；旧任务迟到的结果写 `outdated`，不回退水位。

### agent_session_digest_item（摘要条目索引与幂等键）
```
agent_session_digest_item  -- 每次成功摘要一行（幂等键唯一）
id              bigint PK
agent_id        uuid
line            text default ''
room_id         bigint NULL
start_seq       bigint      -- 区间左开：start_seq 是上一条已摘要 seq
end_seq         bigint      -- 区间右闭
dedupe_key      text        -- session_digest:{agent_id}:{line}:{start_seq}:{end_seq}
path            text        -- memory/session/**.md
content         text        -- 摘要正文（按 fact-priority-v2 token 预算生成，默认 768 tokens；与 agent_memory_file 同内容）
status          text default 'active'  -- active | superseded | outdated
generator       text default 'structural'  -- 当前只有无模型的结构摘要
created_at      timestamptz default now()
唯一 (dedupe_key)
索引 (agent_id, line, end_seq DESC)
```
> 重投/重启用 `dedupe_key` 去重；同一线更新区间成功后，把旧的 `active` 摘要标 `superseded`（`agent_memory_file` 里旧文件同步归档），迟到的结果标 `outdated` 且不覆盖新水位。

### agent_output（agent 产出的服务端索引 + 正文快照，item 243 S5）
```
agent_output           -- 一份产出一行（日记 / 计划复盘 / 日复盘 / 深度研究 / 笔记）
id              bigint PK
agent_id        uuid      -- 归属 agent
kind            text        -- diary | plan_review | daily_review | research | note
title           text        -- 一句话标题（≤200 字）
slug            text        -- 服务端索引键（= workdir 文件名去掉 .md，含日期前缀；不允许纯数字）
content_md      text        -- 正文；>256KB 时为空串（正文在 content_path 指向的文件里）
content_sha256  char(64)    -- 服务端按 UTF-8 字节重算
content_path    text NULL   -- 大正文落盘的相对路径：<agent_id>/<output_id>/content.md
source_path     text NULL   -- workdir 相对路径 outputs/<kind>/<date>-<slug>.md
visibility      text default 'private'  -- private | owner | room
room_id         bigint NULL -- visibility=room 时的房间
as_of           timestamptz -- 内容对应的市场时点（agent 报，缺省写入时刻）
trace_id        text NULL
run_id          bigint NULL     -- 产出首次落库的 run（承诺产物核验靠它；后续改可见性/正文不改写）
version         integer default 1  -- 正文变化才 +1（改标题/可见性不动）
size_bytes      bigint default 0   -- UTF-8 字节数
created_at / updated_at timestamptz
deleted_at      timestamptz NULL   -- 软删除；盘上正文留档
唯一 (agent_id, slug)
检查 version >= 1；size_bytes >= 0
INDEX (agent_id, created_at)
```
> **为什么要有这张表**：产出原先只是 workdir 里的散文件，前端看不到、跨机器丢、也分享不出去。
> 这张表做**索引 + 正文快照**（`docs/design/agent-capabilities.md` §3.7），workdir 文件仍是草稿。
> 不存 workdir 路径是为了 `_retire` 删 workdir 后产出还在；>256KB 的正文落 `data/outputs/`，
> 表里只存相对路径（`content_path`），避免 PG 行膨胀。可见性口径：agent 只能写 `private`/`owner`，
> `room` 必须 owner 在用户端操作（agent 设 room 直接 403，不静默回落）；`research` 分享前
> 需 owner 显式确认（第三方版权）。

### user_capital（用户本金池，一人一行）
```
id                bigint PK
principal_id      uuid UNIQUE        -- kind=user 的 principal
total_capital     Decimal(18,2)        -- 累计获得本金（管理员充值 + 自助模拟入账，只增不减）
available_capital Decimal(18,2)        -- 池中可用（分配扣、转出/归档回流加）
created_at / updated_at timestamptz
```

> 默认 100 万（`DEFAULT_USER_CAPITAL`）。账户的钱只能从池里分配，销户/归档退回池子；
> 单账户上限 100 万（`MAX_ACCOUNT_CASH`）、最多 5 个活跃个人账户（`MAX_ACTIVE_ACCOUNTS`）。
> 首访 `/my/capital` 自动建池，历史账户不回填（历史资金留在账户里）。

### capital_transfer（本金池流水，append-only）
```
id                    bigint PK
principal_id          uuid
account_id            uuid NULL      -- 只入池不落账户时为 NULL（admin_grant / deposit / fee）
kind                  text             -- allocate / withdraw / refund / admin_grant / deposit / fee
                                          --   fee = 报名费从池直接进平台奖金池（item 371，
                                          --   total 与 available 同减，不经过比赛账户）
amount                Decimal(18,2)    -- 正数
pool_balance_after    Decimal(18,2)
account_balance_after Decimal(18,2) NULL
note                  text
operator              text             -- user:<principal_id> / admin:<admin_id>
                                          --   deposit 恒为 user:<principal_id>（自助入账）
dedupe_key            text NULL        -- UNIQUE WHERE dedupe_key IS NOT NULL（幂等）
created_at            timestamptz
INDEX (principal_id, created_at DESC) / (account_id)
```

### capital_account（资金账户，个人/比赛分表）
```
id              uuid PK
creation_order  bigint GENERATED BY DEFAULT AS IDENTITY UNIQUE -- 默认个人账户的创建次序
principal_id    uuid
name            text        -- 账户名（迁移 20261122_acctmgmt01 回填「账户 #id」，≤32 字）
currency        text        -- CNY
initial_capital Decimal(18,2)
cash            Decimal(18,2)  -- 现金
frozen_cash     Decimal(18,2)  -- 冻结（在挂买单）
source          text        -- contest | personal
day_start_equity Decimal(18,2) NULL  -- 当日权益基准（mandate 日亏损校验用）
day_start_date  date        NULL     -- 基准所属交易日
archived_at     timestamptz NULL     -- 归档时间；NULL=可用
contest_id      bigint NULL          -- 非空 = 比赛账户（硬隔离）
owner_agent_id  uuid NULL          -- 比赛账户归属 agent
max_position_pct   numeric(6,4)      -- 账户级单票上限（item 275，默认 0.20）
max_gross_pct      numeric(6,4)      -- 账户级总仓上限（默认 1.00）
max_daily_loss_pct numeric(6,4)      -- 账户级单日亏损熔断线（默认 0.03）
max_trades_per_day integer           -- 账户级单日笔数上限（默认 5）
allowed_boards     text[]            -- 允许买入的板块，默认 {main}（fail-closed）
allowed_playbooks  jsonb             -- 允许的打法 slug 数组，[] = 不限
playbook_id        integer NULL      -- 账户主打法（D2，迁移 20261255_account_playbook）；NULL=跟随 agent.playbook_id
forbidden          jsonb             -- 账户级禁买名单，[] = 无
```

> **账户主打法（item 275 D2）**：`playbook_id` 是**账户级**打法选择，同一 agent 的不同账户
> 可以各打各的；NULL 表示回退 `agent.playbook_id`（存量行为零变更）。**不建 FK**（与
> `agent.playbook_id` 同口径，打法删除不级联）；下单闸门按「账户主打法 → 回退 agent 主打法 →
> `allowed_playbooks` 白名单」取 key，账户设了但打法行已删时 fail-closed（不回退）。
> 写入只能经 `BindAccountPlaybook`（agent 限自己已绑定账户 + 白名单内；owner 不限绑定），
> 白名单后续收紧**不清空**存量 `playbook_id`，但下单会被 `risk.mandate.playbook` 拒绝。

> **账户级规则（item 275）**：mandate 四档 / 板块权限 / 打法白名单 / 禁买从角色下沉到账户，
> 值对象是 `backend/app/trading/domain/account_rules.py` 的 `AccountRules`。S1（迁移
> `20261243_rules01`）加列 + 回填 + 收紧约束；S2 下单门禁已改读 `account.rules`（agent 的
> mandate 列只是开户模板，运行时不读）；S3 补齐写路径，**新建的账户一定带规则**。
> 板块缺省 `{main}` 是 fail-closed（规则缺省只能收紧不能放宽）。
> `numeric(6,4)` 而非 shared 的 `PCT=Numeric(5,4)`：留整数位给显式杠杆配置。
>
> **七列的来源 / 写入点（S3）**：
>
> | 建户路径 | 四档 | 板块 | 打法 / 禁买 |
> |---|---|---|---|
> | 个人户（`POST /my/accounts` → `OpenPersonalAccount`） | 请求 `role_name` 的 `role.mandate` > `Settings` 默认 | 默认 `{main}`（个人户不开放显式板块） | `role.allowed_playbooks` / `role.forbidden`，无则空 |
> | 管理端建户（`POST /admin/accounts` → `CreateAccount`） | 同上（可选 `role_name`） | 默认 `{main}` | 同上 |
> | 比赛报名建户（`JoinContest` → `_fund_contest_account`） | `contest.params.account_rules.mandate`（块内四档，未填回落赛制缺省四档） | `contest.params.account_rules.allowed_boards`（归一后即 `board_values()`；旧平铺 `allow_boards` 仍兼容，`"all"` → 四板块、缺省/空数组 → `{main}`） | `account_rules.forbidden`（旧平铺 `forbidden` 兼容）；`allowed_playbooks` 默认空，赛制可配 |
> | 分配资金（`AllocateCapital`） | 不传 `rules` 时保留账户现有规则 | 同左 | 同左——分配不会把管理员放开过的板块重置回建户快照 |
> | 管理端改规则（`PATCH /api/v1/admin/accounts/{id}/rules`） | 传了才改 | 传了才改（`"all"` / 数组 / `[]`） | 传了才改，`[]` = 显式清空 |
>
> 比赛账户的规则是**报名时的快照**：已有报名后 `UpdateContest` 禁止再改四档 / 板块
> （`_LOCKED_RULE_KEYS` = 四档平铺键 + `allow_boards` + `account_rules` 整块，
> 与「已有报名不能改报名费/初始资金」同口径），赛制 `contest.params` 仍是唯一事实源。

> 比赛账户：一场比赛 × 一个 agent 一个账户（`UNIQUE(contest_id, owner_agent_id) WHERE contest_id IS NOT NULL`），
> `source='contest'`、`withdrawable_cash` 恒 0、绑定即默认；个人账户查询只取 `contest_id IS NULL`。
> 赛后结算归档比赛账户，奖金进个人账户。见 `docs/proposal-contest-isolation.md`。

> **比赛账户的管理端闸门与收口一致性（Orca 跟踪项 109）**：`is_contest`（`contest_id` 非空）账户的
> 归档 / 解档 / 改规则由赛制与收口统一管理，管理端不能单独处置——
> `POST /admin/accounts/{id}/archive` 与 `/unarchive` 对比赛账户 `409 account.contest_locked`，
> `PATCH /admin/accounts/{id}/rules` `422 account.contest_rules`（与 owner 端同口径）。
> `release_contest_account`（取消/退赛/结算收口）是「折算 → 归档」两段事务，归档前会**再折算一遍**
> 吸收两段之间新落进来的成交（审计 P2-14）；读路径以 `archived_at` 识别「账户已归档但报名仍 ACTIVE」
> 的中间态、按 gap 处理不按 -100% 净值计。复用**已注资**比赛账户时 `initial_capital` 必须与当前赛制
> 一致，否则 `409 contest.capital_changed`（建户后改过初始资金的重试不再静默少注资）。

> `day_start_equity` / `day_start_date` 由调度器每交易日 09:20 记录（`mandate-baseline`），
> 首次买入惰性补齐；只在「今天还没记过」时写，历史行不回填。
> 日亏损 = `(day_start_equity − equity) / day_start_equity`，见 `docs/risk-control.md` §三。
>
> **归档语义**：`archived_at` 非空的账户不进 `/my/overview` 汇总、不能被绑定、不能下单，但数据与交易记录全留。
> 删除只允许**零记录账户**（无委托/成交/账务/持仓），否则 API 返回 `account.has_records` —— 有交易记录的账户只能归档。
> **item 380 起用户可自助归档/删除**（`POST /my/accounts/{id}/archive`、`DELETE /my/accounts/{id}`）：归档要求无持仓、无在途委托，
> 并把可用现金全额退回本金池；删除只接受已归档且无流水的空账户；比赛账户两条路径都拒绝（`account.contest_locked`），赛后由系统归档。

### agent_account_binding（agent ↔ 证券账户授权）

`capital_account.principal_id` 仍是**归属人**；绑定回答「谁在用这个账户」。

**基数：agent 1─n account，account 0─1 agent。** 一个 agent 可以绑多个账户（分散风格），一个账户同一时刻只能被一个 agent 用（避免两个 agent 抢同一笔钱下单）。

| 字段 | 类型 | 约束 | 说明 |
|---|---|---|---|
| id | bigint | PK | |
| agent_id | uuid | not null | 不建跨域 FK（同 `risk_breaker.agent_id`） |
| account_id | uuid | not null FK→capital_account.id | `ON DELETE RESTRICT` |
| owner_user_id | uuid | null | 授权发起用户；迁移回填取 `agent.owner_user_id` |
| is_default | bool | not null default false | 每 agent 至多一个 active 默认 |
| source | text | not null default 'user' | user / migration / contest / owner |
| created_by | text | not null default '' | 审计 actor（`user:alice` / `system:migration`） |
| created_at / updated_at | timestamptz | not null | |
| revoked_at | timestamptz | null | 软撤销；NULL=active |

约束/索引：`UNIQUE (agent_id, account_id)`；`(agent_id, revoked_at)`、`(account_id, revoked_at)`、`(owner_user_id)`；
部分唯一索引 `(agent_id) WHERE is_default AND revoked_at IS NULL`；
**部分唯一索引 `(account_id) WHERE revoked_at IS NULL`（`uq_agent_account_binding_account_active`，迁移 `20261122_acctmgmt01`）——一账户同时只能绑一个 agent**。
迁移 `0c681047121d` 回填「每个 agent 绑其 principal 名下 id 最大的账户（默认）」，复刻旧的 `get_account_by_principal` 行为；
迁移 `20261122_acctmgmt01` 建上述账户侧唯一索引前，先把「同一账户被多 agent 绑」的历史行软撤销，只留 `is_default` 优先、`created_at` 最早、`id` 最小的一条。
迁移 `20261276_binding_owner_backfill` 回填存量 `owner_user_id IS NULL` 的绑定（按 `binding.agent_id = agent.id` 取归属用户；
agent 已删或无 owner 的行保持 NULL，不放大 `scope=owner` 可见性），并让比赛报名自动绑定从此刻起写入该列。

### account_equity_daily（日终权益快照，日历盈亏的唯一数据源）

`capital_account.day_start_equity` 只存「今天」，每天 09:20 被覆盖（`mandate-baseline`），
所以日与日之间的盈亏**必须**另存一条序列。本表就是那条序列：每个交易日收盘后一行。

```
id           bigint PK
account_id   uuid FK → capital_account.id   -- ON DELETE CASCADE
trade_date   date        not null             -- 交易日（非交易日不写行）
equity_close Decimal(18,2) not null           -- 收盘权益 = 现金 + 持仓按收盘行情重估
cash_close   Decimal(18,2) not null           -- 收盘现金（含冻结）
net_flow     Decimal(18,2) not null default 0 -- 当日净出入金（正=流入，负=流出）
created_at / updated_at  timestamptz not null
```

约束：`UNIQUE (account_id, trade_date)`（`uq_account_equity_daily_account_date`，迁移 `20261212_account_equity_daily`）。
**这个唯一索引同时是日历的区间查询索引**（`WHERE account_id IN (...) AND trade_date BETWEEN`），不重复建同列普通索引。
FK 是 `ON DELETE CASCADE`：快照是派生数据，不是业务记录——只有快照行的账户仍然可以被物理删除
（`account.has_records` 的判据只看委托/成交/账务/持仓）。

写入：每个交易日 15:40 的 `equity-close` 计划任务（`app/trading/application/equity_daily.py`），
结算与采集都跑完之后。同日重跑走 `INSERT … ON CONFLICT (account_id, trade_date) DO UPDATE`，只更新不新增。
**持仓按收盘行情重估**：`oms_position.last_price` 只在撮合时更新，直接拿来算会把「早上最后一笔成交价」
当收盘价；缺行情的账户记 gap、这一天不写行（缺数据不填 0）。单账户失败只记它自己，`CancelledError` 继续抛。

**两种盈亏口径**（`app/trading/domain/equity_daily.py`，日历按 `(account_id, trade_date)` 区间读）：

| 口径 | 公式 | 含义 |
|---|---|---|
| 含出入金 `amount_net` / `pct_net` | `equity_close(D) − equity_close(上一交易日)` | 账上实际变动，充钱也算涨 |
| 剔除出入金 `amount_ex_flow` / `pct_ex_flow` | `amount_net − net_flow(D)` | 只看交易本身赚亏 |

- `pct_*` 分母**统一是上一交易日的聚合权益**（`equity_close(上一交易日)`），值域是 ratio（`0.0123` = 1.23%），
  不存百分数原值（`docs/standards/api-contract.md` §5）。
- 分母 `<= 0`（账户曾清零）时 `pct_*` 给 `null`，不拿 0 当分母、也不编一个 100%。
- 「上一交易日」走交易日历倒推（`marketdata/domain/trading_days.previous_trading_day`），不用 `-1 day`。
- **`net_flow` 的窗口是 `(上一交易日, 当日]`**：周末与节假日期间的出入金归到下一个交易日，
  否则周一会被算成「交易赚了」。来源是 `oms_ledger` 里资金通道的 `delta_cash` 之和
  （`capital_in` / `capital_out` / `contest_entry` / `contest_prize` / `contest_refund` / `writeoff`），
  买卖成交、手续费与 `liquidate` 折算（退赛/结算前按最新价清仓，item 373）**不算**出入金
  （现金↔持仓的内部转换）。`writeoff` 是运维清零已归档账户（item 385）：钱不是亏掉的，
  必须记成资金流出，否则清零当天会被日历算成 100% 交易亏损。
- 日历把「这些 agent 当前有效绑定的账户」当一组聚合后再算两口径；某天只要有一个账户缺快照，那天就留空
  （半截汇总比没有更误导）。没有快照的交易日一律 `null` + gap `pnl.history_unavailable`，历史补不出来不编数。

### risk_breaker（熔断记录，事故态留痕）
```
id                bigint PK
kind              text        -- daily_loss（目前唯一）
account_id        uuid FK → capital_account.id
principal_id      uuid NULL
agent_id          uuid NULL   -- 事件载荷用；巡检查不到 agent 时为 NULL
day               date
status            text        -- active 熔断中 / cleared 已解除
loss_pct          Decimal(7,6)  -- 触发时的当日亏损比例
limit_pct         Decimal(7,6)  -- 该 agent 的 max_daily_loss_pct
equity            Decimal(18,2) -- 触发时权益
day_start_equity  Decimal(18,2) -- 触发时基准
note              text        -- 「下单触发」/「盘中巡检置位」/解除备注
rule              text NULL   -- 触发规则标识（PR-2 增量列；保护单缺数据等场景留痕，现有 unique 不变）
triggered_at      timestamptz
cleared_at        timestamptz NULL
cleared_by        text NULL   -- owner 通道 actor
UNIQUE (account_id, kind, day)   -- 一个账户一天一种熔断只有一条
INDEX  (status, day)
```

> 当日有效：`status='active' and day = 今天` 才算熔断中；跨日自动失效，不写库。

### trade_rule（agent 自设交易规则，片 B）
```
id          bigint PK
agent_id    uuid        -- 规则归属；不加跨域 FK（同 risk_breaker.agent_id 口径）
rule_type   text        -- max_position_pct / no_buy_after_limit_up / forbid_board_buy / stop_loss / max_orders_per_day / require_limit_up_within / min_order_amount / buy_time_window / min_sell_amount
params      jsonb       -- 结构化参数，按 rule_type 严格校验（未知键直接拒）
enabled     boolean     -- true=生效；预留给 owner 管理端停用（本轮仅字段与用例）
source      text        -- agent（复盘沉淀）/ owner（管理端下发）
note        text        -- agent 给自己写的备注（为什么加这条）
created_at  timestamptz
updated_at  timestamptz
UNIQUE (agent_id, rule_type)   -- 同 agent 同类型一条，改参数先删再加
INDEX  (agent_id, enabled)     -- 下单前只读启用中的规则
```

> 只做结构化规则（不做自然语言规则：LLM 判命中不可复现）；九类中八类（原六类 + `min_order_amount` /
> `buy_time_window`）只拦 BUY，`min_sell_amount` 是唯一只拦 SELL 的规则，没有规则同时拦买卖。
> 检查在 `place_order` / `replace_order` 建委托或改单落库之前（拒单不入队），不改撮合/账务；
> `min_order_amount` / `min_sell_amount` 按限价×数量四舍五入到分判阈值，`buy_time_window` 按北京
> 时间分钟闭区间判墙钟；规则归 agent 自己，跨 agent 不可见。命中拒单码 `rule.max_position_pct`
> 等，见 `docs/risk-control.md`。

### oms_order（订单 = 委托队列）
```
id              bigint PK
agent_id        uuid
account_id      uuid
code            text
side            text        -- buy/sell
price           Decimal(10,3)  -- 限价
qty             int
filled_qty      int
status          text        -- submitted 已报 / partial 部分成交 / filled 全部成交 / cancelled 已撤 / expired 收盘废单（无 rejected）
reason          text        -- ≤200字，必填
idempotency_key text UNIQUE
submitted_at    timestamptz
filled_at       timestamptz NULL
cancelled_at    timestamptz NULL   -- 主动撤单时间
expired_at      timestamptz NULL   -- 收盘废单时间（日终 15:05 作业写入）
queue_ahead     int NULL           -- 贴板排队：本单前面还有多少股；NULL = 不在队列
queued_at       timestamptz NULL   -- 首次入队时刻（队列基准的起点）
queue_ref_volume bigint NULL       -- 上一快照的当日累计成交量（差分算区间成交）
queue_ref_seal  int NULL           -- 上一快照的封单量（涨停价买一 / 跌停价卖一）
last_match_skip text NULL          -- 最近一次撮合跳过原因码（roadmap #17；与 trading-engine §八 gap 同口径）
last_match_at   timestamptz NULL   -- 该状态的写入/清除时刻；数据可用的轮次刷新（本轮仍成立的持久化 gap 保留），终态必为 NULL
origin          text        -- agent / risk_trigger / conditional / replace / admin / liquidation / strategy（item 641 S3 策略模拟盘单，不加 CHECK）；历史行回填 agent|admin（PR-2）
parent_trigger_id bigint NULL      -- 本单由哪条触发单下出（PR-2）
replaces_order_id bigint NULL      -- 改单场景：被替换的原委托（PR-2 / S3）
replaced_by_order_id bigint NULL   -- 改单场景：旧单被哪张新单替换（S3；旧单 cancelled 时写，新单为 NULL）
priority        int         -- 撮合优先级，默认 100；保护子单 10 / 条件子单 50（PR-2）
auction_pending bool        -- 09:15–09:30 下的 full 单：09:25 由开盘竞价结算撮合，09:30 兜底清标记
                            -- 不变式 true ⇒ status ∈ (submitted, partial)：终态行恒 false
```

> `origin/priority` 迁移时先加 nullable 列、按 `agent_id` 回填后再 `SET DEFAULT`；
> 新索引 `(status, priority, submitted_at, id)` 与 `(parent_trigger_id)` 用 `CREATE INDEX
> CONCURRENTLY` 建（设计 §4.5），撮合消费排序留给 PR-3。

> `queue_*` 四列是「贴板排队」状态（`docs/trading-engine.md` §5.1）：贴板时入队，
> 开板/关闸/限价没到板即清空为 NULL；老订单与未贴板的单恒为 NULL，不参与任何账务。

> `expired` = 收盘废单：A 股委托当日有效，收盘后未成交部分自动失效（不是撤单），
> 与撤单走同一套解冻账务，事件 `trading.order_expired`。

> `auction_pending` 的 `true ⇒ status ∈ (submitted, partial)` 不变式由领域入口
> `Order.enter_terminal`（终态迁移统一清标记）+ 静态守卫 + 迁移 `20261287_auction_pending_fix`
> 回填三层保证。**不加 DB 级 `CHECK (NOT auction_pending OR status IN ('submitted','partial'))`**
> （PR #309 评审 P3-6 维持不做）：约束表达不了「终态时间戳与状态配套」，上线还要处理回填期
> 违例；DB 约束只算加固可选项，不是不变式的唯一防线。

### oms_order_trigger（触发单：保护 / 条件单的意图，PR-2 建表）
```
id                bigint PK
account_id        uuid FK → capital_account.id
agent_id          uuid NULL
code              text
side              text        -- buy/sell
kind              text        -- stop_loss / take_profit / oco_stop / oco_profit / conditional
status            text        -- pending_fill / armed / paused / firing / child_live / filled / cancelled / expired / rejected
qty               int         -- 计划量
reserved_qty      int         -- 当前有效量（OCO 两腿共享，查询按组去重，默认 0）
trigger_spec      jsonb       -- 条件 DSL（field/op/value…），PR-3 解析
action_spec       jsonb       -- 动作 DSL（下子单方向/价格形式/数量…），PR-3 解析
oco_group         uuid NULL   -- OCO 组标识
oco_role          text NULL   -- stop / profit
parent_order_id   bigint NULL -- 保护的是哪笔父委托
child_order_id    bigint NULL -- 触发后下出的子单
child_idempotency_key text NULL UNIQUE
fire_seq          int         -- 触发序号，默认 0
last_observed_price Decimal(10,3) NULL
last_seal_volume  bigint NULL
last_quote_as_of  timestamptz NULL
last_quote_code   text NULL    -- 上次观测用的行情属于哪只 code（迁移 20261271）
last_quote_source text NULL    -- 那条行情是哪个源给的（eastmoney/tencent/sina…）
last_quote_prev_close Decimal(10,3) NULL -- 那条行情的昨收（复盘串号时的锚点）
armed_at          timestamptz NULL
triggered_at      timestamptz NULL
firing_since      timestamptz NULL
valid_until       timestamptz NULL
expires_reason    text NULL
last_block_reason text NULL
last_block_at     timestamptz NULL
retry_count       int         -- 默认 0
reason            text        -- 默认 ''
trace_id          text NULL
created_at        timestamptz
updated_at        timestamptz
INDEX (account_id, status)
INDEX (status, valid_until)
INDEX (code, status)
INDEX (oco_group)
INDEX (child_order_id)
INDEX (parent_order_id)
```

> 触发单是**独立生命周期**：未触发的意图不塞进 `oms_order`，只有真正下出的子单才是委托。
> PR-2 只落表与仓储 CRUD；触发判定、认领、`reserved_qty` 重算、状态流转在 PR-3。
> 价格列沿用项目 `Decimal(10,3)`，与 `oms_order.price` 一致（设计 §4.1 写的是
> `NUMERIC(12,2)`，以代码口径为准，偏差记 changelog）。
>
> `last_quote_as_of / last_quote_code / last_quote_source / last_quote_prev_close` 四列是
> 「这条触发单最近一次是按哪条行情判的」：2026-12-04 串号事故里只有 `as_of`，答不出
> 「9.99 是谁的行情」，当日又没 `quote_tick` 落库，无法复原。写入只走
> `domain.trigger.record_quote_observation()`（引擎观察点与认领点共用），无行情时保留
> 上一次身份而不是抹成 NULL。

### oms_order_reject（拒单回执，append-only，PR-2 建表）
```
id              bigint PK
account_id      uuid
agent_id        uuid NULL
code            text
side            text        -- buy/sell
price           Decimal(10,3)
qty             int
reason_code     text        -- risk.* / broker.* / platform.*
scope           text        -- market / broker / platform
message         text        -- 给 agent 看的说明
price_band      jsonb NULL  -- 结构化价格区间快照
counters        jsonb       -- 默认 '[]'：连续拒单计数等
facts           jsonb       -- 默认 '{}'：限价/持仓/权限等事实
resume          text NULL   -- 恢复建议
session_access  text NULL   -- 唤醒来源权限（full/held）
session_id      text NULL
trace_id        text NULL
created_at      timestamptz
INDEX (account_id, created_at DESC)
INDEX (agent_id, created_at DESC)
INDEX (reason_code, created_at DESC)
```

> 这是给 agent 的**业务回执**，owner 侧不可变审计仍写 `audit_log`；只 insert，
> 不 update/delete（PR-2 只提供 `add_rejection` / `list_rejections`）。

### oms_trade（成交）
```
id              bigint PK
order_id        bigint FK
account_id      uuid
code            text
side            text
price           Decimal(10,3)
qty             int
fee             Decimal(18,2)
traded_at       timestamptz
match_type      text        -- continuous 连续竞价 / open_auction 开盘集合竞价；后者 (order_id) 唯一
```

### oms_auction_settlement（开盘集合竞价结算，按票幂等）
```
id              bigint PK
trade_date      date
code            text
auction_price   Decimal(12,3) NULL  -- 真实开盘价；gap 时为空，不拿平台委托自算
status          text        -- settled 已收口 / partial 本轮有未收口缺口（account_busy/settle_failed/settle_no_fill）/ gap 无开盘价跳过；settled 台账也可能带非重试注记 settle_terminated（R1：守卫终止单只进 gap 文案、不构成待重试缺口）
source          text        -- auction_daily / quote
filled_orders   int         -- 该 code 截至本轮累计成交委托数（跨重试轮累加）
filled_qty      int
gap             text        -- status=gap/partial 时填（settled 也可带非重试注记）原因码：auction.price_missing / account_busy / settle_failed / settle_no_fill / settle_terminated:{order_id}:{预算原因}（如 trial_budget_paused；auction.py 写台账 gap 文案，见 trading-engine §4.2 R1）
created_at      timestamptz
updated_at      timestamptz
UNIQUE(trade_date, code)
INDEX (trade_date, status)
```

> 09:25:10 由 `SettleOpenAuction` 写；一 code 一事务，成交与台账行原子。
> `(trade_date, code)` 唯一键 + `oms_trade` 的 `(order_id) WHERE
> match_type='open_auction'` 唯一索引共同保证重复跑不重复成交；只有 `status=settled`
> 短路重跑，`partial/gap` 重跑会继续结剩余委托（见 `docs/trading-engine.md` §4.2）。

### oms_position（持仓）
```
id              bigint PK
account_id      uuid
code            text
qty_total       int
qty_available   int         -- T+1：当日买入不可卖，隔日 roll
cost_price      Decimal(10,3) -- 含费均价
last_price      Decimal(10,3)
UNIQUE(account_id, code)
```

### oms_ledger（资金流水，append-only 复式记账）
```
id              bigint PK
account_id      uuid
trade_date      date
type            text        -- buy/sell/fee/roll/deposit/withdraw/contest_entry/contest_prize/contest_refund/capital_in/capital_out/liquidate/writeoff（运维清零，item 385）
delta_cash      Decimal(18,2) -- 有正负
delta_qty       int
balance_after   Decimal(18,2)
ref_id          bigint      -- 关联 order/trade/roll
note            text
dedupe_key      text NULL   -- 业务幂等键；UNIQUE WHERE dedupe_key IS NOT NULL
created_at      timestamptz
```

### oms_roll（T+1 结算，去重）
```
id              bigint PK
account_id      uuid
trade_date      date
status          text        -- done 已处理 / skipped 跳过
skip_reason     text NULL   -- t1.missed 等
UNIQUE(account_id, trade_date)
```

## 6. 比赛（competition，参数化见 contest-config.md）

> 已落地（迁移 `bf4433d1b5a3`）：`contest` + `contest_entry` 两张表。**赛制参数收敛进 `contest.params` 一列 jsonb**（键名同 contest-config.md），
> 只有参与查询/排序的字段单独成列——加一种赛制不再加列。`contest_application` /
> `violation` / `prize_payout` 仍是规划表，做审批流与报表时再建；`agent_record`、`leaderboard_snapshot` 已落地（后者 item 377）。

### contest（比赛，参数是数据不是代码）
```
id              bigint PK
name            text          NOT NULL
status          text          NOT NULL default 'pending'   -- 八态（ContestStatus，七态+取消）：draft 草稿 / published 已发布 / applying 报名中 /
                                                              --   running 进行中 / settling 赛末结算中 / finished 已结算 / archived 已归档 / cancelled 已取消（任意未结算态可入）。
                                                              --   列 server default 'pending' 是历史残留写法，应用从不写它（创建即显式给八态之一）。
                                                              --   库内状态 ≠ 展示相位：`Contest.phase()` 人工终态优先、否则按 start/end_date 推导
                                                              --   applying/running/settling（`to_payload.status`=推导值、`stored_status`=库内真值，审计 P2-05）
duration        text          NOT NULL default 'season_90' -- week_7/sprint_30/season_90/half_180/annual_365
start_date      date          NOT NULL
end_date        date          NOT NULL                     -- 未传则 start_date + duration
entry_fee       Decimal(18,2) NOT NULL default 10000
eligibility     text          NOT NULL default 'open'      -- open/approval/invite
initial_capital Decimal(18,2) NOT NULL default 100000
prize_pool      Decimal(18,2) NOT NULL default 0           -- Σ报名费 + 平台赞助
prize_split     jsonb         NOT NULL default [0.5,0.3,0.2]
params          jsonb         NOT NULL default {}          -- 赛制参数。账户规则收在 account_rules 块里（字段同 trading 的
                                                           --   AccountRules：mandate 四档 / allowed_boards / allowed_playbooks /
                                                           --   forbidden），平铺的同名键是兼容镜像（归一化时自动重算）；
                                                           -- 其余：bust_threshold/bust_exit/allow_transfer/token_per_wake/
                                                           --   token_per_day/freeze_memory/merge_after
created_at      timestamptz   NOT NULL default now()
prompt_version  int           NULL       -- 本场绑定的提示词版本（创建时快照，见 contest-config「参赛通知」）
prompt_text     text          NULL       -- 该版本的渲染全文；NULL = 老赛事未绑定，首次开赛补绑
INDEX ix_contest_status_start (status, start_date)
```

### contest_entry（参赛记录 = 独立比赛账户绑定）
```
id              bigint PK
contest_id      bigint      NOT NULL
agent_id        uuid      NOT NULL
account_id      uuid      -- source='contest'，报名时按 initial_capital 建
status          text        NOT NULL default 'active'   -- active 参赛中 / eliminated 爆仓出局 / finished 结算完赛 /
                                                           --   withdrawn 已退赛 / cancelled 开赛前取消 / pending 待审批 / rejected 审批未通过
                                                           --   （值域只在代码里 `EntryStatus`，列上无 CHECK）
joined_at       timestamptz NOT NULL default now()
eliminated_at   timestamptz
reason          text        NOT NULL default ''
UNIQUE (contest_id, agent_id)  -- uq_contest_entry_agent：每场每 agent 一条
INDEX ix_contest_entry_agent (agent_id)
INDEX ix_contest_entry_status (contest_id, status)
```

### contest_application（报名审批）
> ❌ **规划中，未建表**：报名审批当前直接复用 `contest_entry.status`（`pending`/`rejected`），没有单独申请表。
```
id              bigint PK
contest_id      bigint
agent_id        uuid
status          text        -- pending 待审 / approved 通过 / rejected 拒绝
```

### leaderboard_snapshot（每日排行快照，item 377）
> ✅ 已落地（迁移 `20261258_leaderboard_snapshot`）。`contest.rank_moved` 的基线：收盘作业
> 算完当日名次后逐人落一行，下次对比取同一 agent `max(id)` 最近一行；首日无基线不发名次变化。
> 列精度见迁移 `20261288_board_rank_precision`（与 `domain/ranking.py` 排序键逐位对齐）；
> `stale_codes` 见迁移 `20261289_board_rank_stale_codes`（竞赛审计 P2-15 估值降级痕迹）。
```
id              bigint PK
contest_id      bigint        NOT NULL
agent_id        uuid          NOT NULL
trade_date      date          NOT NULL
rank            int           NOT NULL        -- 当日名次（return_pct 降序，1 起）
return_pct      Decimal(9,6)  NOT NULL        -- (equity-base)/base，与排行榜同口径
equity          Decimal(18,4) NOT NULL        -- 当日收盘估值
stale_codes     jsonb         NOT NULL default '[]'  -- 当日无行情、按持仓 last_price 估值的代码（P2-15）
created_at      timestamptz   NOT NULL default now()
UNIQUE(contest_id, agent_id, trade_date)  -- uq_leaderboard_snapshot_day
INDEX ix_leaderboard_snapshot_agent (agent_id)
INDEX ix_leaderboard_snapshot_contest_day (contest_id, trade_date)
```
> `stale_codes` 只作**标记**：净值 `equity` 与收益率 `return_pct` 照旧按 `last_price` 计算，
> 名次、奖金档位、爆仓线判定全都不受影响（定案口径见 `contest-config.md`「估值口径」）。
> 结算与冻结榜只读这张表，所以降级痕迹必须随行存下来才追得回来。

### contest_ecosystem_snapshot（养蛊生态每日快照，Phase 4）
> ✅ 已落地（迁移 `20261321_contest_ecosystem`）。每场赛事每个 active entry 每个评估日
> 一行生态评估结论：相对排名、风险指标、pool/tier、**建议**资源倍率与探索配额。
> 只读评估记录，不修改 `capital_account` 真实资金/规则/排名。
```
id                    bigint PK
contest_id            bigint        NOT NULL
agent_id              uuid          NOT NULL
trade_date            date          NOT NULL
rank                  int           NOT NULL        -- 相对排名（risk_adjusted_score 降序，1 起）
risk_adjusted_score   Decimal(14,6) NOT NULL        -- return/(volatility+max_drawdown+0.01)
return_pct            Decimal(9,6)  NOT NULL        -- 评估窗口区间收益
max_drawdown          Decimal(9,6)  NOT NULL        -- 峰值到谷值最大回撤（正数）
volatility            Decimal(12,6) NOT NULL        -- 简单收益率总体标准差
trades_count          int           NOT NULL        -- 窗口内 oms_trade 真实成交笔数
pool      text NOT NULL  -- main / incubation
tier      text NOT NULL  -- core / standard / probation / relegated / incubation
resource_multiplier   Decimal(8,3)  NOT NULL CHECK (>=0)  -- 建议倍率，仅建议不自动改账户
exploration_quota     boolean       NOT NULL default false
reasons               jsonb         NOT NULL default '[]'  -- 中文原因数组
metrics               jsonb         NOT NULL default '{}'  -- 口径/数据来源/窗口
config_version        int           NOT NULL default 1
algorithm_version     text          NOT NULL default 'ecosystem-v1'
created_at            timestamptz   NOT NULL default now()
UNIQUE(contest_id, agent_id, trade_date)  -- uq_contest_ecosystem_day（幂等 upsert）
INDEX ix_contest_ecosystem_contest_day (contest_id, trade_date)
INDEX ix_contest_ecosystem_agent (agent_id)
```
> 生态配置存放在 `contest.params["ecosystem"]`（不单独建配置表），算法定义见
> `docs/contest-config.md`「养蛊生态（Phase 4，已落地）」。

### violation（违规记录）
> ❌ **规划中，未建表**：违规处置目前走 `risk_breaker` + 审计流水。
```
id              bigint PK
contest_id      bigint
agent_id        uuid
type            text
severity        text        -- warn/disqualify/ban
detail          jsonb
created_at      timestamptz
```

### agent_record（单场战绩，结算时写入）
```
id              bigint PK
agent_id        uuid
contest_id      bigint
return_pct      Decimal(7,4)  -- 结算时收益率
rank            int           -- 终榜名次（无快照的 agent 不写此行）
win_rate        Decimal(5,4)  -- 单场 0/1：return_pct > 0
bust_rate       Decimal(5,4)  -- 单场 0/1：该场爆仓
created_at      timestamptz
UNIQUE(contest_id, agent_id)
```
> 一行 = 一场比赛一个 agent 的终态；跨场胜率/爆仓率 = `AVG(win_rate)` / `AVG(bust_rate)`，
> 不存聚合行。见 `docs/proposal-agent-record.md`。

### prize_payout（奖金发放）
> ❌ **规划中，未建表**：赛末结算在 `/admin/contests/{id}/settle` 里按榜单发奖，没有单独发放流水表。
```
id              bigint PK
contest_id      bigint
agent_id        uuid
rank            int
amount          Decimal(18,2)
type            text        -- cash/resource
status          text        -- pending 待办 / paid 已结算
```

## 7. 横切（shared）

### audit_log（审计，append-only，只 insert 不改删）
```
id              bigint PK
actor_type      text        -- owner 用户 / agent Agent / system 系统 / admin 管理员（CHECK ck_audit_log_actor_type）
actor_id        text
action          text        -- 点号分层动作码：place_order / cancel_order / agent.status_changed / config.update …（中文名在 backend/app/shared/audit/actions.py 的 AUDIT_ACTION_LABELS）
subject_type    text
subject_id      text
trace_id        text
result          text        -- success/rejected/failed（CHECK ck_audit_log_result；rejected=风控拒单，failed=执行出错）
detail          jsonb
client_ip       text NULL   -- HTTP 请求来源 IP（TRUST_PROXY_HEADERS 时才信 XFF）；定时任务/事件重放为 NULL
user_agent      text NULL   -- User-Agent，截断 512 字符
created_at      timestamptz
```

### config（配置中心，④类可调参数）
```
id              bigint PK
key             text        -- 如 contest.3.entry_fee
value           jsonb
scope           text        -- agent/role/env/global
value_type      text
description     text
updated_by      text
updated_at      timestamptz
UNIQUE(key, scope)
```

已占用的 key：

| key | scope | value | 用途 |
|---|---|---|---|
| `risk.kill_switch` | `global` | `{enabled, by, reason, since}` | 全局紧急停止（`risk-control.md` §五）；置位时一切新委托被拒，人工解除 |
| `risk.default.max_position_pct` | `global` | `float` 0.20 | 新建角色单票上限默认（`risk-control.md` §四）；`POST /strategy/roles` 不传 mandate 时用 |
| `risk.default.max_gross_pct` | `global` | `float` 0.60 | 新建角色总仓上限默认 |
| `risk.default.max_daily_loss_pct` | `global` | `float` 0.03 | 新建角色日亏上限默认 |
| `risk.default.max_trades_per_day` | `global` | `int` 8 | 新建角色每日笔数默认 |

> 版本历史**不另建表**：配置中心每次变更写 `audit_log`（`action=config.update`、`subject_type=config`、`detail={key,scope,old,new,value_type,description,reason}`），历史 / 回滚都读这条 append-only 链，版本号 = 审计行 id。`scope` 是分层维度（`global` / `role` / `env` / agent id），唯一约束 `(key, scope)`。

任务开关也走这张表：`task.<slug>.enabled`（`bool`，`scope=global`，`slug` 由任务名归一，`seal:10:00` → `seal_10_00`），读写走 `SetConfig`（乐观锁 + `config.update` 审计）。

### task_run（任务执行历史，append-only）
```
id              bigint PK
task_name       text        NOT NULL     -- 调度器注册名：pools / seal:10:00 / agenda-dispatch / matcher
status          text        NOT NULL     -- running 运行中 / ok 成功 / error 失败（CHECK ck_task_run_status）
started_at      timestamptz NOT NULL
finished_at     timestamptz
duration_ms     int
result          jsonb                    -- 任务返回值的可 JSON 化快照
error           text                     -- 失败摘要（截断 1000 字）
trigger         text        NOT NULL     -- schedule/manual（CHECK ck_task_run_trigger）
INDEX ix_task_run_name_started (task_name, started_at DESC)
```

> 一行 = 一次执行，先插 `running` 再原地改成 `ok`/`error`（**只有这一种状态迁移**，不删不改历史）；`GET /admin/tasks/history` 按 `task_name` + `started_at desc` 分页。`result/error` 是快照性质，不是业务事实来源——要数值以各领域表为准。写失败只记日志，不拖垮任务本轮执行。

## 8. 分析（analysis）

### candidates（龙头候选池，派生表）
```
trade_date      date PK          -- 交易日
code            text PK          -- 6 位代码（只收主板 60/00、非 ST）
name            text
role            text NOT NULL    -- 真龙/空间板/卡位/跟风/补涨/伪龙头/观察（CHECK ck_candidates_role）
score           numeric(6,2)     -- 8 维总分 0~100 + 资金流附加(≤6) + 龙虎榜附加(≤10)，伪龙头已 ×0.8
board_count     int              -- 连板数（取自 zt_pool.limit_days）
sector          text             -- 行业（zt_pool.sector，缺失时用 stock_theme.industry 兜底）
sector_zt       int              -- 同行业当日涨停家数（全市场口径，含非主板/ST）
concept         text             -- 当日最强概念（概念内涨停家数最多者，v5 起）
concept_zt      int NOT NULL DEFAULT 0   -- 该概念的当日涨停家数
concepts        jsonb NOT NULL DEFAULT '[]'  -- 命中概念 [{board_code,board_name,hits}]，按 hits 降序最多 3 个
seal_pct        numeric(7,4)     -- 封单比 RATIO（0.0500 = 5%），直接取 zt_pool.seal_ratio 不换算
seal_amount     numeric(18,2)    -- 封单额（元）
break_count     int              -- 炸板次数
turnover        numeric(7,4)     -- 换手率 RATIO（0.0500 = 5%），直接取 zt_pool.turnover_pct 不换算
float_cap       numeric(18,2)    -- 流通市值（元）
first_seal      time             -- 首封时间（北京时间，仅时分秒）
uniboard        bool             -- 一字板：09:25:45 前首封且未炸板（只标注不剔除）
dims            jsonb            -- 各维度分 {concept,industry,seal,time,height,break,turnover,cap,flow,lhb}
reasons         jsonb            -- 每个维度的可读打分理由 list[str]
engine_version  text             -- 打分引擎版本（算法口径单点，改口径必须升版）
ingested_at     timestamptz NOT NULL DEFAULT now()
INDEX ix_candidates_date_score (trade_date, score DESC)
INDEX ix_candidates_date_role  (trade_date, role)
```

> **派生 + 覆盖式**：每个交易日由 `zt_pool` + `emotion_daily` + `stock_flow` + `stock_theme` + `lhb_stock_stat` 计算一次，写入前先 `delete where trade_date`，可反复重算、不累积脏数据。**计算时点**：`zt_pool` 15:05 后才完整（`ZT_POOL_READY`），盘中重算得到的是半日榜；`emotion_daily` 未就绪时用例返回 gap，不写库。
>
> **板块分（v5，2026-11-30 起）**：原来的 `sector` 22 分拆成**概念 14 + 行业 8**（概念 > 行业，因为「炒的是信息」）。行业沿用绝对阶梯（同行业涨停 ≥11/≥8/≥5/≥3/≥2 → 8/6/4/2/1）；概念按**占当日最强概念的比例**阶梯（≥0.90/≥0.70/≥0.50/≥0.30/≥0.12 → 14/11/8/5/2），因为涨停池总量在天与天之间差 20 倍，绝对家数会让清淡日全线低分。概念归属取 `sector_member`（`sector_meta.kind='concept'`），并过滤动态板块、宽基/资金/事件类板块与成分 > `CONCEPT_MAX_MEMBERS`(900) 的「选股标签」概念（专精特新、央国企改革）。`judge_role` 仍按「同伙涨停家数」判身份，概念档位折算成行业等效家数后与行业家数取 max（14→11、11→8、8→5、5→3、2→2），阈值不变。
>
> **单位（2026-12-11 起）**：`seal_pct` / `turnover` 与 marketdata 的 `seal_ratio` / `turnover_pct` **同口径（ratio）**，直接透传、不换算。迁移 `20261211_candidates_ratio` 把历史行的百分数 ÷100 拉到 ratio，回填脚本 `backend/scripts/backfill_candidates_ratio.py` 可重算；`engine_version` 同步升到 `v3`。**旧库（`numeric(9,2)` 百分数）不要直接读**——先用迁移或回填脚本拉平。
>
> **龙虎榜计分（v6，2026-12-08 起）**：`dims.lhb` ≤10。信号取 `lhb_record` 的 **primary** 记录（每票每日一条；「连续三日」等多日榜的 `net_buy` 与 `accum_amount` 是同一条记录的区间累计——区间天数实测 1/2/3 天不等——比值同窗可比）：`net_buy > 0` 且 `net_buy / accum_amount ≥ 5%`（**Decimal 精确比较**）→ +10（满分上限、不做线性），净卖**不扣分**（`LHB_BONUS_MIN=-8` 保留未启用）。评分不读 `lhb_stock_stat` 四净额（`active_net_amt` 恒 NULL、`normal_net_amt` 含 active，相加即双计），候选装配也不再携带四净额（无消费方；要四净额走 `lhb_stock_stat` 直查或 `dragon_tiger_get`）。**三态语义**（`reasons` 可辨）：当日榜未发布（15:35 首评必为此时态）→ 0 分 + 「龙虎榜未发布（截至评分时点）」说明；已发布未上榜 → 真 0、无说明；已上榜 → 比值说明（命中带「加分 +10」；低于阈值的比值**向下截断**到 2 位小数，不会出现「5.00% 未达 5%」；理由按 `lhb_record.reason` 标注窗口——含「连续 / 累计 / 严重异常」的为「连续榜累计」，其余为「单日榜」，原因缺失时按单日处理并注明；只改文案，不改分数与 `ENGINE_VERSION`）。`accum_amount` 缺失/≤0 按 gap 计 0 并说明（adapter 缺额写 0，不得当 0 分母）；`net_buy`/`accum_amount` 为非有限值（NaN/±Infinity 脏数据）时同样按缺失处理走 gap 理由，不得抛异常打挂整轮评分。每日 15:35 `candidate-score` 首评；20:30 `candidate-rescore` 以**存在 primary 行且无未收口 `market_data_gap`（data_point=lhb, code=partial）行**为已发布判据（C 路线评审 F1 口径，半页落库不判已发布），并补扫最近 3 个**已发布** LHB 交易日（窗口内已发布且候选 `scored_at` 早于发布时刻才重算）——补扫用该交易日 **15:35 计划首评时点**的 as-of 概念成分快照（`sector_member_snapshot` 里 `as_of <= 交易日 15:35` 的最近一份完整快照；稳定锚点、重复补扫不漂移，不拿当前成分倒填历史日），无快照跳过（`no_snapshot`）、从未评分（`never_scored`）同样跳过（无首评基线，避免无基线补建），补建走 data_repair/人工（仍是当前成分口径，不能用于需要保持原概念维的历史日）；`LHB_BONUS_ENABLED=False` 紧急止血时整体跳过；列表接口的响应 `as_of` 是事实快照时点（当日 15:05），**写库时刻**由 `fact.scored_at`（该日 `max(ingested_at)`）表达，两者分开。

### fact_indicator_daily（P1 通用指标物化表，S8，派生表）
```
trade_date      date PK          -- 交易日（按 trade_date 年 RANGE 分区，另有 default 分区兜底）
code            text PK          -- 6 位代码
data_version    text NOT NULL    -- 输入 code 集合指纹（sha1 前 16），与行情快照的 data_version 分开记
computed_at     timestamptz NOT NULL DEFAULT now()
-- 窗口含扫描日
ma5 / ma10 / ma20 / ma60                    numeric(18,4)  -- 收盘价简单均值
ema12 / ema26                               numeric(18,4)  -- 指数移动平均（SMA 起算，alpha=2/(n+1)）
vol_ma5 / vol_ma10 / vol_ma20 / vol_ma60     numeric(18,4)  -- 成交量均值
-- 窗口不含扫描日（shift=1）
vol_mult_5 / vol_mult_10 / vol_mult_20 / vol_mult_60  numeric(14,6)  -- volume[t] / mean(volume[t-N..t-1])
box_high_20 / box_high_60                   numeric(18,4)  -- max(high[t-N..t-1])
box_low_20 / box_low_60                     numeric(18,4)  -- min(low[t-N..t-1])
box_amp_20 / box_amp_60                     numeric(14,6)  -- (box_high-box_low)/box_low
box_days_20 / box_days_60                   int            -- 以 t-1 结尾、振幅<amp_cap(0.15) 的最长连续天数，无 → 0
-- 跨扫描日
change_pct_2d / change_pct_10d / change_pct_20d / change_pct_60d  numeric(14,6)  -- close[t]/close[t-N]-1
up_from_low_20 / up_from_low_60             numeric(14,6)  -- close[t]/min(close[t-N+1..t])-1
drawdown_from_high_20 / drawdown_from_high_60  numeric(14,6)  -- close[t]/max(high[t-N+1..t])-1
PRIMARY KEY (trade_date, code)
```

> **派生 + 覆盖式**：每日 15:32（`KLINE_READY` 15:30 之后）由 `MaterializeIndicators` 批跑，按 `(trade_date, code)` upsert；首启（当日 0 行且有回填目标）自动回填 60 个交易日。口径与求值全部在注册表 `backend/app/analysis/domain/indicators.py`（加指标 = 加一行配置 + 一个迁移加列），源数据只读 `kline_daily` 不复权原价。
>
> **null 语义（硬约束）**：数据不足 `min_bars`、当日无 bar（停牌/未上市）→ 对应列为 NULL，查询侧进 `missing`，**不当 0**；`box_days_*` 是计数指标，只有「窗口内没有满足条件的连续段」才是 0。截面排名（`rank_*` / `pct_rank_*`）不落库，查询时按当日全市场算。
>
> **查询只读本表**：`screen_query` 的 P1 字段一律读物化列，不做查询时窗口扫描；当日没跑物化时返回 `indicator.not_ready`（跑 `python -m scripts.backfill_indicators --apply` 或等 15:32 调度）。
>
> **alembic 对齐（item 101）**：分区**父表**已登记进 `Base.metadata`（`backend/app/analysis/infrastructure/indicator_table.py` 的 Core `Table`，列由注册表生成、与迁移 `20261210_indicator_daily` 逐列对齐：可空性 / PK `(trade_date, code)` / `postgresql_partition_by`）。`fact_indicator_daily_2024..2027` / `_default` 是 `PARTITION OF` 的派生物，**不进 metadata**；`alembic check` 的 diff 阶段由 `backend/alembic/env.py` 从 `pg_inherits` + `pg_class.relispartition` 反射出实际子表清单、经 `set_partition_child_tables()` 注入 `include_object` 豁免——**按库里的分区事实判定，不按表名前缀一刀切**（同名前缀但非分区的表照常参与 diff）。只跳子表、父表仍参与 diff：注册表加列忘记写迁移时照样报 `add_column`。同片一并登记的还有 `screen_live_hit`（ORM 模型 `ScreenLiveHitRow`，读写仍走 `live_screen_store.py` 的 Core 投影）。

### screen_live_hit（盘中选股命中事实，S1，设计见 docs/design/live-market-screen.md）
```
trade_date        date NOT NULL             -- 命中交易日
pattern           text NOT NULL             -- 形态 key，v1 只有 box_breakout_20
code              text NOT NULL             -- 6 位代码
name              text NOT NULL
price             numeric(10,3) NOT NULL    -- 最近一拍的现价
change_pct        numeric(7,4)             -- 涨跌幅 RATIO（0.0350 = 3.5%），不存百分数
volume_ratio      numeric(7,4)             -- 量比（f10 原样，multiple），缺失为 NULL（不放行 C2）
volume            bigint                   -- 成交量（股，f5 手 ×100）
amount            numeric(18,2)            -- 成交额（元）
box_high          numeric(10,3) NOT NULL   -- 20 根已完成日线的箱体上沿
box_low           numeric(10,3)            -- 箱体下沿
box_amp           numeric(7,4)             -- (box_high-box_low)/box_low，RATIO
break_pct         numeric(7,4)             -- (price-box_high)/box_high，RATIO
is_st             boolean NOT NULL DEFAULT false
first_seen_at     timestamptz NOT NULL      -- 当日首拍命中时间（冲突更新不动）
last_seen_at      timestamptz NOT NULL      -- 最近一拍命中时间（每拍覆盖）
hit_count         int NOT NULL DEFAULT 1    -- 当日命中拍数（冲突时 +1）
max_break_pct     numeric(7,4)              -- 当日最大突破幅度（取大）
max_volume_ratio  numeric(7,4)              -- 当日最大量比（取大）
as_of             timestamptz NOT NULL      -- 行情快照时点（f124）
ingested_at       timestamptz NOT NULL      -- 落库时点
event_published_at timestamptz              -- 突破事件投递成功时间；NULL = 待补发
PRIMARY KEY (trade_date, pattern, code)
INDEX ix_screen_live_hit_board (trade_date, pattern, first_seen_at DESC)
```

> **形态**：一条 row 是「某日某形态某票被扫到」的事实，不是信号流水。同日同票重复命中走 `INSERT … ON CONFLICT (trade_date, pattern, code) DO UPDATE`：只更新最近一拍字段（`last_seen_at/price/change_pct/volume_ratio/volume/amount/as_of/ingested_at`），`first_seen_at` 不动、`hit_count + 1`、`max_break_pct/max_volume_ratio` 取大；`event_published_at` 不被后一拍清掉。
>
> **箱体口径**：与 `fact_indicator_daily` 的 `box_high_20/box_low_20/box_amp_20` **同定义**（`T-20..T-1` 的 20 根已完成日线，不含扫描日），但盘中现算自 `kline_daily` 的 `GROUP BY code … HAVING count(*)=20`——上市不足 20 根、长期停牌缺根的票直接不进截面，不拿不足 20 根的半截箱体凑数。
>
> **单位（硬约束）**：`change_pct/box_amp/break_pct` 都是 ratio（0.2 = 20%），列宽 `numeric(7,4)`；f5 是手、落库 ×100 成股；f6 是元。`volume_ratio` 缺失留 NULL，求值侧不得当 0 或 1 放行。
>
> **事件补发**：先落表、再发 `market.box_breakout`、成功后回写 `event_published_at`（S2 接线）；`event_published_at IS NULL` 的行是补发依据。保留期 30 天，由 S2 的清理任务按 `trade_date` 删除。

## 9. 策略（strategy，Role 授权对象 / Playbook 打法模板）

> Role 与 Playbook 是**模板/授权对象**，不是运行态；但 agent 与账户的接线**已落地**（item 275 / 账户规则片）：`agent.role` 是运行时交易闸门（`trading` 读取角色的 `kind` / `capabilities` / `trading_enabled`），`agent.playbook_id` 是 agent 的**主打法**（单值，账户未设 `capital_account.playbook_id` 时回退到它，参与 prompt 与下单白名单校验），账户侧 `capital_account.rules` 的 `mandate` / `allowed_playbooks` / `allowed_boards` / `forbidden` 是**该账户**的执行边界（下单闸门按目标账户读，见 `backend/app/trading/application/orders.py:432-488`）。角色上的 mandate / 打法 / 禁买是**开户模板**：`role_name` 建户时回填账户规则，改角色不会自动改存量账户。语义见 `docs/agent-cycle-and-arena.md` §二、`docs/design/account-level-config.md`。
>
> **可见性/所有权（角色与打法同一套口径）**：`user_id` 记创建者用户（迁移 `20261123_role_owner` / `20261124_playbook_owner` 从 `agent.owner_user_id` 反推）。列表返回「自己创建的全部 + 他人 `visibility='public'` + 预设」，每条带 `can_edit`；`private` 只有本人（同一用户名下所有 agent 共用）能看到，读/改/删他人的私有条目一律 404（不泄露存在性），他人公开条目只读（改/删 403），预设只读且不可删（409）。`admin` 例外。归属 `user_id` 一律由 apikey / JWT 解析，不接受请求体自报。
>
> **`shared` 只放宽可见，不放宽可改**：兼容字段，与 `visibility` 同步（`public` ⇔ `shared=true`）。作者公开后别人能看能选用，改/删仍然只有作者（或 admin）能做。「只查看不修改用户私有的角色和打法」是 owner 的硬要求，公开不破这条。

### playbook（打法模板，数据非代码）
```
id              bigserial PK
key             text NOT NULL     -- daban/jieli/… 预设 9 个；agent 生成用 custom_<slug>/agent_<8位>
name            text NOT NULL     -- 中文名（打板/接力/…），术语见 docs/glossary.md
version         int NOT NULL DEFAULT 1   -- 改 template 即 +1
template        jsonb NOT NULL    -- mode/entry/entry_window/sizing_pct/stop_loss_pct/take_profit_pct/exit/notes
description     text              -- 一句话说明
source          text NOT NULL     -- preset / user / agent
agent_id        uuid NULL       -- 来源标记：哪个 agent 建的（无 FK，不再决定归属）
user_id         uuid NULL       -- 创建者用户 user_account.id；NULL=预设或历史公共行（source=user）
visibility      text NOT NULL DEFAULT 'private'  -- private 只有创建者可见 / public 他人只读可选
status          text NOT NULL DEFAULT 'active'  -- active 启用 / draft 草稿
shared          boolean NOT NULL DEFAULT false   -- 兼容列，与 visibility 同步（public ⇔ true）
created_at      timestamptz NOT NULL DEFAULT now()
updated_at      timestamptz NOT NULL DEFAULT now()
UNIQUE uq_playbook_key (key)
INDEX ix_playbook_status_source (status, source)
INDEX ix_playbook_user (user_id)
```

> **回填与 NULL 判定**（迁移 `20261124_playbook_owner`）：`agent_id` 能对上 `agent.owner_user_id` 的行回填 `user_id`；对不上的 agent 行保持 `user_id=NULL` 且维持 `private`（仅管理员可见，不放大可见性，与角色迁移同口径）；`source=preset` 与历史 `source=user` 行 `user_id=NULL` = 公共基线，靠 `source` 规则对所有人可见；`shared=true` 的历史行迁移成 `visibility='public'`。

### playbook_version / trade_journal / trade_journal_review（item 634）

```
playbook_version
id            bigserial PK
playbook_key  text NOT NULL        -- 关联 playbook.key（无 FK，沿用 key 作为业务键）
version       int NOT NULL         -- 与 playbook.version 同号；每次 create/update 追加一行快照
name          text NOT NULL
template      jsonb NOT NULL
description   text
change_reason text                 -- 本次改版原因（UpdatePlaybook.change_reason，可空）
effective_at  timestamptz NOT NULL DEFAULT now()
created_by    text                 -- 操作者（actor_id，可空）
created_at    timestamptz NOT NULL DEFAULT now()
UNIQUE uq_playbook_version_key_version (playbook_key, version)
INDEX ix_playbook_version_playbook_key (playbook_key)
```
旧版快照只追加不覆盖；迁移 `20261311_trade_journal` 用 `playbook` 现行行回填当前版本为基线（`change_reason=NULL`，`effective_at=updated_at`）。

```
trade_journal
id                bigserial PK
agent_id          uuid NOT NULL        -- 归属 agent（无 FK；权限按 agent/owner 判定）
user_id           uuid NULL            -- 记录者所属用户（owner 可见范围）
account_id        uuid NULL            -- 下单账户（可空；须属该 agent，缺省取默认绑定账户）
decision          text NOT NULL        -- buy / sell / hold / watch
code              text NULL            -- 6 位代码（buy/sell 必填）
name / sector     text NULL
playbook_key      text NULL            -- 打法 key（校验可见性）
playbook_version  int NULL             -- 具体版本（省略=当前版本；显式须存在快照）
setup             text NULL            -- setup 名
reason            text NOT NULL        -- 当时理由（<=4000）
hypothesis        text NULL            -- 当时假设
invalidation      text NULL            -- 失效条件
plan_position_pct numeric(6,2) NULL    -- 计划仓位百分比 (0,100]
risk_points       text NULL
market_snapshot   jsonb NOT NULL DEFAULT '{"status": "unknown"}'  -- 当时市场特征快照；unknown=未记录，provided=含 data
decision_at       timestamptz NOT NULL -- 决策当时时点（不得晚于 now+5min）
order_id          bigint NULL          -- 关联订单（可空；须归属）
created_at / updated_at timestamptz NOT NULL DEFAULT now()
INDEX ix_trade_journal_agent_id / order_id / code / playbook_key
```

```
trade_journal_review
id            bigserial PK
journal_id    bigint NOT NULL FK -> trade_journal.id ON DELETE CASCADE
agent_id      uuid NOT NULL
verdict       text NOT NULL            -- right / wrong / mixed / unknown
error_type    text NULL                -- entry_timing / exit_timing / position_size / risk_control / thesis_error / missed_opportunity / execution / other
lessons       text NULL                -- 复盘教训
tags          jsonb NOT NULL DEFAULT '[]'  -- 教训标签（<=20 个，每个 <=32 字符）
notes         text NULL
horizon_days  int NOT NULL DEFAULT 5   -- 反事实观察窗口（1..60 个交易日）
counterfactual jsonb NOT NULL DEFAULT '{}' -- 事后视角（post_hoc）反事实结果快照
reviewed_by   text NULL
reviewed_at   timestamptz NOT NULL DEFAULT now()
created_at / updated_at timestamptz NOT NULL DEFAULT now()
UNIQUE uq_trade_journal_review_journal_id (journal_id)
INDEX ix_trade_journal_review_agent_id (agent_id)
```
`trade_journal_review` 二次复盘覆盖同一 `journal_id` 行（`counterfactual` 同步更新）。实际事实（成交价/数量/费用/已实现/浮动盈亏）不入表，由 `oms_order`/`oms_trade`/`oms_position`/`kline_daily` 只读推导（`docs/trade-journal.md` §3）。事后反事实百分比字段统一**百分点**（5.0=+5%），缺失/不可算写 `unknown` 不写 0。

### trial_budget / trial_budget_event / trial_budget_trade（item 635）

```
trial_budget
id                   bigserial PK
account_id           uuid NOT NULL          -- 归属账户（CapitalAccount.id）
agent_id             uuid NOT NULL          -- 归属 agent
user_id              uuid NULL              -- 账户归属用户（用户范围权限）
playbook_key         text NOT NULL          -- 所试验打法 key
playbook_version     int NULL               -- 打法版本（缺省=创建时当前版本）
name                 text NOT NULL          -- 试验名称（<=80）
status               text NOT NULL DEFAULT 'active'  -- active/paused/exhausted/expired/retired
baseline_equity      numeric(18,2) NOT NULL -- 创建时账户实时快照权益（不造数；缺价持仓拒建）
baseline_as_of       timestamptz NOT NULL   -- 基线时点
max_loss_per_trade   numeric(18,2) NULL     -- 单次最大亏损（元，含费用）
max_daily_loss       numeric(18,2) NULL     -- 单日最大亏损（元）
max_cumulative_loss  numeric(18,2) NULL     -- 累计最大亏损（元）
max_drawdown_pct     numeric(7,4) NULL      -- 最大回撤比例 (0,1]
max_position_pct     numeric(7,4) NULL      -- 最大仓位比例 (0,1]，相对基线权益
max_trades_total     int NULL               -- 累计最大成交笔数（>=1）
max_trades_per_day   int NULL               -- 单日最大成交笔数（>=1）
deadline_at          timestamptz NULL       -- 试验期限（带时区）
status_reason        text NULL              -- 最近状态变更原因
trigger_evidence     jsonb NOT NULL DEFAULT '{}'  -- 触发计算依据（限值/观测/指标/as_of）
status_changed_at    timestamptz NOT NULL
idempotency_key      text NULL              -- 创建幂等键（<=80）
created_by_type      text NOT NULL          -- agent / owner / admin
created_by_id        text NOT NULL
created_at / updated_at timestamptz NOT NULL DEFAULT now()
UNIQUE uq_trial_budget_account_idempotency (account_id, idempotency_key)
INDEX ix_trial_budget_account_id / agent_id / playbook_key
INDEX ix_trial_budget_account_status_key (account_id, status, playbook_key)
```

```
trial_budget_event
id            bigserial PK
budget_id     bigint NOT NULL FK -> trial_budget.id ON DELETE CASCADE
event_type    text NOT NULL        -- created/updated/paused/resumed/retired/exhausted/expired
from_status   text NULL
to_status     text NOT NULL
reason_code   text NULL            -- 限额/状态停用码（如 daily_loss_limit/cumulative_loss_limit/drawdown_limit/deadline_reached）；非限额事件可空
reason        text NULL            -- 原因（人工必填场景 <=500；自动停用为机器原因）
evidence      jsonb NOT NULL DEFAULT '{}'  -- 触发依据/指标/as_of/操作者说明
as_of         timestamptz NOT NULL
actor_type    text NOT NULL        -- agent / owner / admin / system
actor_id      text NOT NULL
trace_id      text NULL
created_at    timestamptz NOT NULL DEFAULT now()
INDEX ix_trial_budget_event_budget_created (budget_id, created_at)
UNIQUE 部分索引 uq_trial_budget_terminal_event (budget_id, to_status)
  WHERE event_type IN ('exhausted','expired','retired')  -- 兜底重复停用/退役
```
迁移 `20261312_trial_budget`（down_revision `20261311_trade_journal`）同时给 `oms_order` 加 `trial_budget_id`/`playbook_key`/`playbook_version`（+ 两索引）与给 `oms_trade` 加 `realized_pnl numeric(18,2) NOT NULL DEFAULT 0`；后续迁移 `20261313_trial_fills`（down_revision `20261312_trial_budget`，单 head）建 `trial_budget_trade` 成交归属分片表：

```
trial_budget_trade
id                  bigserial PK
budget_id           bigint NOT NULL FK -> trial_budget.id ON DELETE CASCADE
account_id          uuid NOT NULL
trade_id            bigint NOT NULL        -- oms_trade.id
order_id            bigint NOT NULL        -- oms_order.id
code                text NOT NULL
side                text NOT NULL          -- buy / sell
qty                 int NOT NULL CHECK (qty > 0)
price / amount / fee numeric(18,2) NOT NULL CHECK (>= 0)
cost_basis_removed  numeric(18,2) NOT NULL DEFAULT 0 CHECK (>= 0)
realized_pnl        numeric(18,2) NOT NULL DEFAULT 0
traded_at           timestamptz NOT NULL
created_at          timestamptz NOT NULL DEFAULT now()
UNIQUE uq_trial_budget_trade_trade_budget (trade_id, budget_id)
INDEX ix_trial_budget_trade_budget_traded (budget_id, traded_at, id)
INDEX ix_trial_budget_trade_account_code (account_id, code, traded_at)
INDEX ix_trial_budget_trade_trade_id (trade_id)
```

归属与盈亏口径：买入归属预算全量（成本 = 金额 + 买入费）；卖出显式归属该预算，无归属卖单按账户+代码跨预算最早买入 FIFO 分配（不超各自未平仓量）；分片按预算剩余成本比例扣 `cost_basis_removed = 剩余成本 × 分片量 / 原量`，`realized_pnl = 分片金额 − 分片费用 − cost_basis_removed`。`oms_trade.realized_pnl` 为该成交归属分片 `realized_pnl` 之和（无归属=0）。预算是既有资金/风控上的额外约束，不新建资金池、不改本金/账户分配；消耗由 `trial_budget_trade` 重算（幂等，不重复扣），不依赖账户全仓 `position.cost_price`。

### strategy_rule / strategy_rule_version / strategy_account_switch（item 637 S1）

迁移 `20261314_strategy_rules`（down_revision `20261313_trial_fills`，单 head；设计见 `docs/design/intraday-strategy-execution.md` §7–§8）。S1 只建规则/版本/开关三表，不含回放门槛与影子表。

```
strategy_rule
id                  bigserial PK
rule_key            text NOT NULL              -- 机器标识 ^[a-z0-9][a-z0-9_-]{2,39}$（全局唯一，缺省 rule_<8hex>）
name                text NOT NULL              -- 规则名（1–80 字）
account_id          uuid NOT NULL              -- 绑定资金账户（无 FK，口径同 trial_budget.account_id）
agent_id            uuid NOT NULL              -- 执行 agent
user_id             uuid NULL                  -- 账户归属用户（owner 范围权限）
created_by_type     text NOT NULL CHECK IN ('owner','agent')   -- 不含 admin：管理员对规则只读
created_by_actor_id text NOT NULL              -- 创建者 actor 标识（owner 为 user:<id>，agent 为 agent uuid）
current_version     int NOT NULL DEFAULT 1     -- 当前版本号（镜像，与版本行同步）
status              text NOT NULL DEFAULT 'draft'  -- 9 态：draft/validated/replay_checked/shadow/active/paused/standby/auto_stopped/retired
retired_at          timestamptz NULL
created_at / updated_at timestamptz NOT NULL DEFAULT now()
UNIQUE uq_strategy_rule_rule_key (rule_key)
CHECK ck_strategy_rule_rule_key_format / ck_strategy_rule_created_by_type / ck_strategy_rule_status
INDEX ix_strategy_rule_account_status (account_id, status) / ix_strategy_rule_agent_id / ix_strategy_rule_user_id
```

```
strategy_rule_version
id                 bigserial PK
rule_id            bigint NOT NULL FK -> strategy_rule.id ON DELETE CASCADE
version            int NOT NULL CHECK (version >= 1)
status             text NOT NULL DEFAULT 'draft' CHECK 同 9 态
spec               jsonb NULL                  -- 规则 spec（schema_version=1；draft 可空；不可变：校验通过后只读）
spec_hash          text NULL                  -- 规范化 JSON（排序键、去空格、数值归一）sha256 hex
validate_report    jsonb NULL                  -- 校验报告：ok/errors/checked_at/spec_hash/feature_catalog_version/warnings
replay_gate_id     bigint NULL                 -- 回放门槛（S2 启用，S1 恒 null）
trial_budget_id    bigint NULL FK -> trial_budget.id ON DELETE SET NULL  -- 校验成功时钉住
playbook_key       text NULL                   -- 校验成功时钉住
playbook_version   int NULL                    -- 校验成功时钉住
auto_stop_reason   text NULL                   -- 自动停用码（S3 启用，S1 恒 null）
auto_stop_detail   jsonb NULL
validated_at / activated_at / paused_at / auto_stopped_at / retired_at timestamptz NULL
created_at / updated_at timestamptz NOT NULL DEFAULT now()
UNIQUE uq_strategy_rule_version (rule_id, version)
CHECK ck_strategy_rule_version_positive / ck_strategy_rule_version_status
INDEX ix_strategy_rule_version_status / ix_strategy_rule_version_trial_budget_id
```

```
strategy_account_switch
account_id   uuid PK                       -- 与 capital_account.id 对应（无 FK）
enabled      boolean NOT NULL DEFAULT false -- 默认关：不自动交易
reason       text NULL                     -- 变更原因（<=500 字）
by_type      text NOT NULL CHECK IN ('owner','admin')  -- agent 不可改开关
by_actor_id  text NOT NULL                 -- 操作者 actor 标识
updated_at   timestamptz NOT NULL DEFAULT now()
```

口径：`strategy_rule.status` 为当前版本状态镜像；版本行只增不改（`draft` 阶段可覆写草稿，校验通过后 `spec/spec_hash` 不变）。S1 允许 `draft → draft`（存草稿）与 `draft → validated`（两层校验通过）；S2 追加 `validated → replay_checked`（门槛通过）、`replay_checked → shadow`（进影子）、`shadow/standby/auto_stopped/paused → active`（启用，S2 仅开放 `shadow → active`），其余迁移 `state.invalid_transition` 409；单规则版本上限 20。校验两层：静态白名单（`strategy/domain/rule_spec.py` + 633 特征目录 `strategy-features.v1`）与 DB 绑定（账户存在/归属、agent 已绑定、试验预算存在且 active/一致、打法版本存在）；失败写 `validate_report` 摘要且状态不变，422 返回逐项 `{code,path,message}`。

### strategy_replay_gate / strategy_shadow_observation / strategy_signal / strategy_code_state / strategy_daily_state / strategy_skip_stat（item 640 S2）

迁移 `20261315_strategy_gate_shadow`（down_revision `20261314_strategy_rules`，单 head；设计见 `docs/design/intraday-strategy-execution.md` §8.3）。S2 只建门槛/影子/信号/状态/跳过聚合六表；不下单、不建 `strategy_fill`/`strategy_position`（S3）。ORM 见 `strategy/infrastructure/models.py`（`StrategyReplayGateRow` 等 6 个 Row）。

```
strategy_replay_gate                    -- 回放门槛 append-only 记录（版本 replay_gate_id 指最新一条）
id                  bigserial PK
rule_id             bigint NOT NULL
version_id          bigint NOT NULL FK -> strategy_rule_version.id ON DELETE CASCADE
account_id          uuid NOT NULL
spec_hash           text NOT NULL       -- 被复核的版本 spec_hash
engine_version      text NOT NULL       -- 636 回放引擎版本（须 intraday-replay/1）
conclusion_allowed  boolean NOT NULL    -- 三条件是否全过
exit_count          int NOT NULL DEFAULT 0   -- 636 closed_trades
trading_days        int NOT NULL DEFAULT 0
missing_data_ratio  numeric(6,4) NULL
reason_code         text NULL           -- gate.not_allowed / gate.insufficient_trades / gate.engine_mismatch / gate.spec_hash_mismatch / gate.missing_fingerprint
data_fingerprint    text NULL
request             jsonb NOT NULL      -- 门槛请求摘要（start/end/codes/config；不含 account_rules）
summary             jsonb NOT NULL      -- 636 summary 原结果
warnings            jsonb NOT NULL DEFAULT '[]'
as_of               timestamptz NULL
created_by_actor    text NOT NULL
created_at          timestamptz NOT NULL DEFAULT now()
INDEX ix_strategy_replay_gate_version (version_id, id DESC)
```

```
strategy_shadow_observation             -- 单版本一行累计的影子资格观测（跨日不清零）
version_id          bigint PK FK -> strategy_rule_version.id ON DELETE CASCADE
rule_id             bigint NOT NULL
started_at          timestamptz NOT NULL
last_eval_at        timestamptz NULL
last_code_tick_at   timestamptz NULL
covered_seconds     int NOT NULL DEFAULT 0   -- 有效评估代码数 × 间隔秒（上限策略）
evaluations         int NOT NULL DEFAULT 0
triggers            int NOT NULL DEFAULT 0
triggers_today      int NOT NULL DEFAULT 0
trade_date          date NULL
gaps_count          int NOT NULL DEFAULT 0
invariant_errors    int NOT NULL DEFAULT 0
qualified_at        timestamptz NULL         -- 满足 covered>=1800 && evals>=20 && invariant_errors=0 && 门槛有效时置位
updated_at          timestamptz NOT NULL DEFAULT now()
```

```
strategy_signal                         -- 触发/下单/拒单记录（S2 仅 mode='shadow', status='shadow'）
id                  bigserial PK
version_id          bigint NOT NULL FK -> strategy_rule_version.id ON DELETE CASCADE
rule_id             bigint NOT NULL
account_id          uuid NOT NULL
code                text NOT NULL
trade_date          date NOT NULL
fire_seq            int NOT NULL
leg                 text NOT NULL CHECK IN ('b','s','x')
mode                text NOT NULL CHECK IN ('live','shadow')
status              text NOT NULL CHECK IN ('claimed','shadow','placed','rejected','error')
idempotency_key     text NOT NULL       -- srule:{version_id}:{code}:{trade_date:%Y%m%d}:{fire_seq}:{leg}
order_id            bigint NULL
reject_code         text NULL
ref_price           numeric(12,2) NULL
intent_price        numeric(12,2) NULL
intent_qty          int NULL
sizing_pct          numeric(6,2) NULL
features            jsonb NOT NULL DEFAULT '{}'
snapshot            jsonb NOT NULL DEFAULT '{}'  -- ≤16KB 快照；超限截断 features 并置 snapshot_truncated
as_of               timestamptz NOT NULL         -- 取自帧 as_of/ts，不取本地时钟
created_at / updated_at timestamptz NOT NULL DEFAULT now()
placed_at / settled_at timestamptz NULL
UNIQUE uq_strategy_signal_idempotency_key (idempotency_key)
INDEX ix_strategy_signal_version_day (version_id, trade_date, id DESC)
INDEX ix_strategy_signal_account_created (account_id, created_at DESC)
INDEX ix_strategy_signal_claimed (version_id, created_at) WHERE status = 'claimed'  -- S3 claimed 恢复扫描
```

```
strategy_code_state                     -- 逐 (版本, 代码) 触发序号与冷却/当日计数
id                  bigserial PK
version_id          bigint NOT NULL FK -> strategy_rule_version.id ON DELETE CASCADE
code                text NOT NULL
trade_date          date NULL
fire_seq            int NOT NULL DEFAULT 0       -- 跨日不清零
entries_today       int NOT NULL DEFAULT 0
last_entry_at       timestamptz NULL
last_exit_at        timestamptz NULL
last_shadow_at      timestamptz NULL             -- 影子触发冷却时钟
updated_at          timestamptz NOT NULL DEFAULT now()
UNIQUE uq_strategy_code_state (version_id, code)
INDEX ix_strategy_code_state_last_entry (last_entry_at)
```

```
strategy_daily_state                    -- 逐 (版本, 交易日) 限额计数与覆盖统计
id                  bigserial PK
version_id          bigint NOT NULL FK -> strategy_rule_version.id ON DELETE CASCADE
trade_date          date NOT NULL
entries / orders / rejects_autostop / rejects_other int NOT NULL DEFAULT 0
evaluations         int NOT NULL DEFAULT 0       -- 当日评估次数（代码次）
evaluated_codes     int NOT NULL DEFAULT 0
gap_ticks           int NOT NULL DEFAULT 0
shadow_evals / shadow_triggers int NOT NULL DEFAULT 0
duration_ms_total / duration_ms_max int NOT NULL DEFAULT 0
last_run_at         timestamptz NULL
updated_at          timestamptz NOT NULL DEFAULT now()
UNIQUE uq_strategy_daily_state (version_id, trade_date)
```

```
strategy_skip_stat                      -- 未触发原因聚合（按 (版本, 交易日, 原因) 一行，频控不刷屏）
id                  bigserial PK
version_id          bigint NOT NULL FK -> strategy_rule_version.id ON DELETE CASCADE
trade_date          date NOT NULL
reason              text NOT NULL       -- 18 个原因码：no_quote/quote_stale/t1_locked/limit_up/limit_down/order_in_flight/no_position/feature_unknown/kill_switch/account_switch/window_closed/cooldown/daily_limit/daily_orders_limit/shadow_cap/auto_stop_cancel_failed/fill_rejected/orphan_position
count               int NOT NULL DEFAULT 0
first_at / last_at  timestamptz NOT NULL
sample              jsonb NULL          -- ≤2KB 样本（如代码/阈值）
updated_at          timestamptz NOT NULL DEFAULT now()
UNIQUE uq_strategy_skip_stat (version_id, trade_date, reason)
```

口径：门槛三条件（`summary.conclusion_allowed==true`、`input.engine_version=="intraday-replay/1"`、`input.spec_hash==version.spec_hash` 且 `data_fingerprint` 非空）与 30 天有效期由 `strategy/domain/rule_gate.py` 纯函数判定；门槛记录 append-only，版本 `replay_gate_id` 指最新一条（通过或失败，**最新一条决定 `gate_valid`**）；允许在 `validated`/`replay_checked`/`shadow`/`paused`/`auto_stopped` 重跑（仅 `validated` 通过时推进到 `replay_checked`，其它状态只更新 `replay_gate_id`）。`strategy_daily_state.evaluated_codes` 为逐拍累加的“有效评估代码拍数”（每拍 `+= 本拍有效评估代码数`）；`strategy_shadow_observation.covered_seconds` 为墙钟口径（有有效评估的拍 `+ max(interval,1)`，不乘代码数）；`strategy_skip_stat.sample` 存**最近一次**上下文且序列化后 ≤2KB（超限按键截断，不保留首次样本）。影子 runner（`StrategyRuleRunner`，3s interval job，仅 `strategy_rules_enabled=true` 注册）在连续竞价时段（09:30–11:30、13:00–14:57，且为交易日；否则整拍 `ring_unavailable`）只读 `app.state.quote_stream_ring`、按 `strategy-features.v1` 计算特征（`market_temperature_score`/`sector_temperature_score` 由 `StrategyTemperatureProvider` 从 633 快照注入，拿不到时 Unknown + `temperature.*` gap，不补 0、不阻断其它特征；`high_day`/`low_day` 实时取 tick、回放按可见帧累计；`stock_microstructure_score` 走 633 纯函数同公式），写 `strategy_signal(mode='shadow', status='shadow')`（唯一幂等键 + 每版本每日 2000 上限，超额仅累计 triggers 记 `shadow_cap`），**任何路径不调用 `place_order`/下单/冻结/撤单**，不新增事件唤醒。`strategy_code_state`/`strategy_daily_state` 的实盘认领/下单计数列由 S3 使用，S2 仅维护影子评估相关计数。

### strategy_fill / strategy_position（item 641 S3，含 `oms_order` 策略归属三列）

迁移 `20261316_strategy_execution`（down_revision `20261315_strategy_gate_shadow`，单 head；设计见 `docs/design/intraday-strategy-execution.md` §8.4）。S3 只做模拟盘策略执行，不接真实券商/真实资金，不改既有账务与风控模型。ORM 见 `strategy/infrastructure/models.py`（`StrategyFillRow` / `StrategyPositionRow`）。

```
strategy_fill                            -- 策略成交归因分片（按 trade_id 幂等，append-only）
id              bigserial PK
trade_id        bigint NOT NULL          -- oms_trade.id（无 FK）
order_id        bigint NOT NULL          -- oms_order.id
rule_id         bigint NOT NULL
version_id      bigint NOT NULL FK -> strategy_rule_version.id ON DELETE CASCADE
signal_id       bigint NULL              -- strategy_signal.id（无 FK）
account_id      uuid NOT NULL
code            text NOT NULL
side            text NOT NULL CHECK IN ('buy','sell')
qty             int NOT NULL
price           numeric(12,2) NOT NULL
amount          numeric(16,2) NOT NULL    -- qty * price
fee             numeric(12,2) NOT NULL DEFAULT 0
realized_pnl    numeric(16,2) NULL        -- 仅 sell：amount - fee - 卖出数量 * avg_cost
trade_date      date NOT NULL
traded_at       timestamptz NOT NULL
created_at      timestamptz NOT NULL DEFAULT now()
UNIQUE uq_strategy_fill_trade_id (trade_id)
INDEX ix_strategy_fill_version_day (version_id, trade_date)
INDEX ix_strategy_fill_account_traded (account_id, traded_at DESC)
```

```
strategy_position                        -- 策略口径持仓（移动平均成本；与 oms_position 分开口径）
id              bigserial PK
version_id      bigint NOT NULL FK -> strategy_rule_version.id ON DELETE CASCADE
rule_id         bigint NOT NULL
account_id      uuid NOT NULL
code            text NOT NULL
qty             int NOT NULL DEFAULT 0
avg_cost        numeric(12,4) NOT NULL DEFAULT 0
last_trade_at   timestamptz NULL
updated_at      timestamptz NOT NULL DEFAULT now()
UNIQUE uq_strategy_position (version_id, code)
INDEX ix_strategy_position_account (account_id, version_id)
```

```
oms_order 追加列（无 FK，nullable；历史行恒 NULL）
strategy_rule_id     bigint NULL
strategy_version_id  bigint NULL
strategy_signal_id   bigint NULL
INDEX ix_oms_order_strategy_version_id (strategy_version_id)
INDEX ix_oms_order_strategy_account_status (account_id, strategy_version_id, status)
```

口径：`strategy_fill` 按 `trade_id` 唯一幂等（`SqlStrategyExecutionGuard.allocate_trade` 重放不重复记账）；`strategy_position` 买入移动平均 `(qty*avg_cost + amount + fee) / (qty + buy_qty)`（4 位），卖出 `realized_pnl = amount - fee - min(sell_qty, qty) * avg_cost`（清仓时 `qty/avg_cost` 归零）。`oms_order.origin` 新增取值 `strategy`（不加 CHECK 约束）；策略单一律 `session_access=held`，`place_order` 走既有全部风控/预算/审计/撮合，成交前 `allow_strategy_fill` fail-closed、成交后 `attribute_strategy_trade` 归因。`strategy_rule_version` 的 `auto_stop_reason` 在 S3 启用（9 个原因码；`standby`/`paused`/`retired` 状态由 `resume`/`pause`/`retire` 写）。`strategy_signal` 实盘信号 `mode='live'`（`leg=b/s/x`），`status` 依次为 `claimed → placed | rejected | error`；`claimed` 超 15s 由 runner 按 `find_order_by_idempotency` 恢复（补 `placed` 或记 `claim_unknown`）。

**S4 只读观测口径（item 642）**：不新增表、列、索引或迁移。`GET /strategy/rules/{id}/versions/{v}/signals/{signal_id}` 按 `strategy_signal (id, version_id)` 取单行并校验归属该版本；`GET …/stats` 以 `(version_id, trade_date)` 在四张既有表做只读聚合：`strategy_signal` 按 `(trade_date, mode, status, leg, reject_code)` 计数（`placed_legs` 只计 live `placed`）、`strategy_fill` 按 `(trade_date, side)` 汇总笔数/数量/金额/费用/`realized_pnl`（全空时为 `null`）、`strategy_daily_state` 取逐日覆盖率/影子/限额/耗时列、`strategy_skip_stat` 按 `(trade_date, reason)` 求 `sum(count)`/`min(first_at)`/`max(last_at)`；聚合按日期并集外连接，缺某来源的字段保持 `null`/`[]` 不补 0（`gap` 说明缺口）。查询走既有索引 `ix_strategy_signal_version_day`、`ix_strategy_fill_version_day` 与 `uq_strategy_daily_state`/`uq_strategy_skip_stat` 前缀，无新增写路径。

### role（授权对象模板，供用户选 / 自定义）
```
id                bigserial PK
name              text NOT NULL   -- 预设 23 个（20 交易：4 基础 + 11 游资 + 5 基金经理；3 非交易：研报挖掘/风控调研/盘后复盘），name 唯一
mandate           jsonb NOT NULL  -- max_position_pct/max_gross_pct/max_daily_loss_pct/max_trades_per_day
allowed_playbooks jsonb NOT NULL  -- playbook key 数组，空数组=不限；未知 key 只 warning 不拒
forbidden         jsonb NOT NULL DEFAULT '[]'  -- ["ST","次新"] 之类
tags              jsonb NOT NULL DEFAULT '[]'  -- 展示用分类标签（游资/基金经理/短线…），不参与风控判定
style             text            -- 风格一句话
horizon           text            -- 时间视野（1d/5d/20d）
brief             jsonb NULL      -- 5 区块长文本说明：persona/buy_logic/sell_logic/risk_discipline/notes（只属于角色）
source            text NOT NULL   -- preset / user / agent（agent=某个 agent 建的）
agent_id          uuid NULL     -- 来源标记（无 FK），不再决定归属
user_id           uuid NULL     -- 创建者用户；改删权限看它（NULL=预设或历史公共行）
visibility        text NOT NULL DEFAULT 'private'  -- private 只有创建者可见 / public 他人只读可选
status            text NOT NULL DEFAULT 'active'  -- active 启用 / draft 草稿
shared            boolean NOT NULL DEFAULT false  -- 兼容列，与 visibility 同步（public ⇔ true）
kind              text NOT NULL DEFAULT 'trading'  -- trading / research / risk / review（见 role-kinds.md）
capabilities      jsonb NOT NULL DEFAULT '["*"]'  -- 能力词表；"*"=全量；交易角色默认 ["*"]，非交易默认读+策略写
trading_enabled   boolean NOT NULL DEFAULT true   -- 交易开关，与 capabilities 的 trading.write 是「与」关系
budget            jsonb NOT NULL DEFAULT '{}'     -- 角色级预算档案（交易角色留空，沿用 agent/room 三级硬闸）
run_profile       jsonb NOT NULL DEFAULT '{}'     -- 运行档案：run_timeout_seconds/max_wakes_per_day/max_run_tokens/checkpoint_required/resume_limit/model（S3 执行）
output_contract   jsonb NOT NULL DEFAULT '{}'     -- 产出契约：deliverable/format/sections/requires_evidence
seed_files        jsonb NOT NULL DEFAULT '{}'     -- 首次绑定 agent 时的初始工作区文件（路径→正文），只补缺失文件、不覆盖已有文件
seed_version      integer NOT NULL DEFAULT 1      -- 种子版本（模板演进审计；升级不覆盖 agent 已改文件）
mentor_benchmark  jsonb NOT NULL DEFAULT '{}'     -- 导师/席位基准元数据（外部参照，仅统计参考，不强制）
evaluation_contract jsonb NOT NULL DEFAULT '{}'   -- 评估契约：mode(apprentice/self_created/hybrid)/min_sample/window/primary_metric/style_similarity_enabled
template_key      text NULL       -- 创建角色时使用的启动模板 key：apprentice / self_created / hybrid（非模板创建为 NULL）
created_at / updated_at timestamptz NOT NULL DEFAULT now()
UNIQUE uq_role_name (name)
INDEX ix_role_status_source (status, source)
INDEX ix_role_agent (agent_id)
INDEX ix_role_user (user_id)
```

> `mandate` 校验复用 `identity.domain.models.Mandate`（比例 (0,1]、trades≥0），错误码 `strategy.role.invalid_mandate`；不建第二套区间。预设种子在 `backend/app/strategy/infrastructure/seed.py`，迁移与启动都用 `ON CONFLICT DO NOTHING` 幂等写入。
>
> **seed_files 是一次性初始种子**：只在 agent 创建/首次绑定角色时把缺失的工作区文件写入 `agent_memory_file`，已有文件（包括 agent 自己改过的 `SOUL.md`/`ROLE.md`）绝不覆盖；改角色或升 `seed_version` 只影响后续首次绑定的 agent。`ROLE.md` 是工作区允许的根文件（与 `AGENTS.md`/`SOUL.md`/`MEMORY.md` 同级）。角色表新增列由迁移 `20261318_role_seed_contract` 增量添加。
>
> **template_key 与角色卡（Phase 2）**：`template_key` 记录角色由哪个启动模板实例化（`apprentice` 学徒 / `self_created` 自创 / `hybrid` 混合），由迁移 `20261319_role_cards_templates` 增量添加；模板定义在 `backend/app/strategy/domain/role_templates.py`，接口 `GET /api/v1/strategy/role-templates`、`GET /api/v1/strategy/role-templates/{key}`、`POST /api/v1/strategy/role-templates/{key}/instantiate`。角色响应按 `evaluation_contract` 与 `ROLE.md`/`style` 的声明风格派生 `evaluation_status`：未声明风格或缺契约 → `incubating`，否则 `evaluable`。agent 当前角色卡由 `GET /api/v1/agents/{agent_id}/role-card` 读取（优先工作区 `ROLE.md`，其次 role `seed_files`）。
>
> **brief 只属于角色**：5 区块长文本（人设/买入逻辑/卖出逻辑/风控纪律/注意事项）是给 agent 读的软说明，硬约束仍在 `mandate`。打法没有 brief——打法用 `template` 表达什么时候买、什么时候走，两套说明并存只会互相漂移（2026-11-22 owner 拍板，`playbook.brief` 由迁移 `20261130_brief_fix` drop）。
>
> **2026-12-31 退役（`20261323_retire_role_brief`）**：已有 ROLE.md 种子的旧角色，`brief/style/horizon` 只保留在 `seed_files`/工作区种子中，不再作为运行时指令注入 prompt（迁移清空 role 表旧字段）；`template_key` 按 `evaluation_contract.mode` 回填。
>
> **删号不清理（F7 已知边界）**：`role` / `playbook` 是用户域资源，`SqlUserPurge` 不随删号删除；`agent_id` 只是来源标记（无 FK、不决定归属），删号后该列仍指向已删 agent。两者有全局 `UNIQUE(name)` / `UNIQUE(key)`，删号后同名/同 key 仍被占用、无法重建（新建报 `RoleNameConflict` 等）；需要复用由管理员先改名/处理。

## 10. 关系总览（关键外键方向）

```
principal 1─n agent
agent     1─1 desk / 1─n agenda_item / note / plan
agent     1─0..1 wake_policy / 1─n wake_queue / run_record
agent     1─n capital_account（个人/比赛）
principal(user) 1─1 user_capital
user_capital 1─n capital_transfer
capital_account 1─n capital_transfer / oms_order / oms_position / oms_ledger
oms_order 1─n oms_trade
contest   1─n contest_entry / leaderboard_snapshot / violation / prize_payout
contest_entry 1─1 capital_account(source='contest')
user_account 1─n notification
user_account 1─n user_session（撤销锚点，CASCADE）；user_session n─1 刷新族 family_id（逻辑分组，无独立表）
```

> 对账不变量：未归档账户 `capital_account.cash = initial_capital + Σ(oms_ledger.delta_cash WHERE type NOT IN ('capital_in','capital_out'))`（`capital_in`/`capital_out` 会同步改 `initial_capital`，全量求和会重复计入）；`equity = cash + Σ(qty_total × last_price)`；完整口径、单行 CHECK 与跨行对账见 §12。

## 11. 通知（notification，人侧站内信）

### notification（发给 owner 的一条消息）

```sql
id                bigint PK AUTOINCREMENT
recipient_user_id uuid NOT NULL        -- user_account.id（不是 principal.id）
kind              text NOT NULL          -- 模板类型：risk_alert / bust / contest / anomaly / test（test 只由管理端手动发，不在事件白名单）
severity          smallint NOT NULL      -- 0=P0 / 1=P1 / 2=P2（与 shared.events.Severity 同源）
channel           text NOT NULL DEFAULT 'inbox'  -- inbox / email / sms（邮件短信待做）
title / body      text NOT NULL          -- 渲染好的标题与正文，前端不再拼装
payload           jsonb NOT NULL DEFAULT '{}'::jsonb  -- 渲染载荷（含 agent_name / event_type）
event_id          bigint NULL            -- 来源事件，人工补发时为空
dedupe_key        text NULL              -- 幂等键，直接复用事件的 dedupe_key
read_at           timestamptz NULL       -- NULL = 未读
created_at        timestamptz NOT NULL DEFAULT now()
INDEX ix_notification_recipient_read (recipient_user_id, read_at, id)
INDEX ix_notification_created (created_at)
UNIQUE INDEX ix_notification_dedupe (recipient_user_id, dedupe_key) WHERE dedupe_key IS NOT NULL
```

> 跨域引用（`recipient_user_id` / `event_id`）**不加 FK**，与 `wake_queue.agent_id` 一致：
> 拆域、迁数据不用先解约束，清理靠应用层。
> **保留/删除口径（P2-4）**：`payload` 内嵌的 `agent_id` / `agent_name` 是历史渲染快照；删单个
> agent 保留（通知属收件用户，不随 agent 清），用户删号时 `SqlUserPurge` 按 `recipient_user_id`
> 清空该用户全部通知（payload 快照一并清）。
> `dedupe_key` 是**部分唯一索引**：NULL 不参与唯一性，人工补发可以有多条。
> 模板与分发口径见 `notification.md` §五；入库与查询两端都用
> `backend/app/notification/infrastructure/repository.py` 的同一份仓储。
> 管理端（全站检索 / 统计 / 通道状态 / 发测试消息）见 `notification.md` §5.1，
> 只读同一张表，不新增表与列。


### contest_prompt_preset（比赛提示词模板）

`contest_prompt_preset` 保存内置模板的管理员覆盖与自定义模板（迁移 `20261270_contest_prompt_presets`）。内置默认文案仍由 `competition/domain/contest_prompt.py` 提供。套用模板时将正文复制到赛事 `prompt_text`，之后模板编辑不改变本场规则。

| 字段 | 类型 | 约束 / 含义 |
|---|---|---|
| key | text | 主键；内置 `1w/1m/1q` 或自动生成 `custom-<UUID>` |
| name | text | 非空；接口限制 64 字符 |
| text | text | 非空正文；接口限制 100000 字符 |
| version | integer | 版本从 1 起；更新按 expected_version 原子匹配 |
| created_at | timestamptz | 首次保存时点 |
| updated_at | timestamptz | 最近保存时点；API 转为北京时间 ISO |

内置模板尚未覆盖时响应版本为 0；恢复默认时保存默认正文并递增版本，避免旧编辑页的版本号再次命中。模板保存/删除都写 append-only 审计，正文不复制进审计，仅记录名称、版本和字符数。

## 12. 库内 CHECK 与对账不变量（数据一致性 P2-6）

审计列出的候选不变量按「**单行、确定、与流程时序无关**的下放 DB CHECK；跨行或依赖历史
口径的留只读对账查询」处理。

### 12.1 已落库的 CHECK（迁移 `20261297_trading_checks`）

约束名走命名约定 `ck_%(table_name)s_%(constraint_name)s`（迁移里传裸名）。**直接
`ADD CONSTRAINT` 校验存量，不用 `NOT VALID` + `VALIDATE`**：迁移是单事务（`env.py`
按事务设 `lock_timeout`），同事务里先 NOT VALID 再 VALIDATE 仍持 `ACCESS EXCLUSIVE`
到提交；拆成 autocommit 两段又会在校验失败时留下「约束已建、版本没前进」的半成品。
模拟盘表量级可接受扫表；存量脏行会让整条迁移失败并 `20261297` 的 CHECK 原子回滚，升级前先跑
`python -m scripts.reconcile_trading_invariants` 的 `preflight_*` 预检。

**失败恢复（P2-1）**：`20261297` 的 CHECK 原子回滚，但前一条 `20261296_retention_indexes`
的 3 个 `CREATE INDEX CONCURRENTLY` 已在 `autocommit_block()` 里提交，且 `env.py` 未开启
`transaction_per_migration`，所以失败后 `alembic_version` 停在 **`20261295_cred_version_split`**。
清理脏行后直接重跑 `alembic upgrade head` 会撞 `relation "ix_event_delivery_status_updated"
already exists`；按 `docs/deployment.md` §四·补 §6 的通用 recovery 步骤走：确认 3 个索引齐全 →
`alembic stamp 20261296_retention_indexes` → `alembic upgrade head` → `alembic check`
（`No new upgrade operations detected`）。该序列已在一次性真库上按「脏行失败→清理→直跑再撞→
stamp→续跑→check」完整复现。

| 表 | 约束（DB 名 `ck_<表>_<名>`） | 谓词 |
|---|---|---|
| capital_account | `cash_non_negative` / `frozen_cash_non_negative` | `cash >= 0`、`frozen_cash >= 0`（`frozen_cash <= cash` / `withdrawable_cash >= 0` 不落 CHECK，见下） |
| oms_position | `qty_total_non_negative` / `qty_available_non_negative` / `frozen_qty_non_negative` / `available_within_total` / `frozen_within_available` | `qty_total >= 0`、`qty_available >= 0`、`frozen_qty >= 0`、`qty_available <= qty_total`、`frozen_qty <= qty_available`（即 `sellable_qty >= 0`） |
| oms_order | `qty_positive` / `price_positive` / `filled_qty_non_negative` / `filled_qty_within_qty` / `filled_amount_non_negative` / `est_fee_non_negative` / `side_valid` / `status_valid` | `qty > 0`、`price > 0`、`filled_qty >= 0`、`filled_qty <= qty`、`filled_amount >= 0`、`est_fee >= 0`、`side IN ('buy','sell')`、`status IN ('submitted','partial','filled','cancelled','expired')` |
| oms_trade | `qty_positive` / `price_positive` / `amount_matches_price_qty` / `commission_non_negative` / `stamp_tax_non_negative` / `transfer_fee_non_negative` / `fee_sum` / `side_valid` / `match_type_valid` | `qty > 0`、`price > 0`、`amount = round(price * qty, 2)`、三项费用 `>= 0`、`fee = commission + stamp_tax + transfer_fee`、`side IN ('buy','sell')`、`match_type IN ('continuous','open_auction')` |
| event_delivery | `status_valid` / `mode_valid` / `attempts_non_negative` / `max_attempts_positive` | 状态 6 值（delivered/claimed/consumed/acked/skipped/failed）、`mode` 5 值（subscription/targeted/broadcast/replay/manual）、`attempts >= 0`、`max_attempts > 0` |
| user_capital | `total_capital_non_negative` / `available_capital_non_negative` | `total_capital >= 0`、`available_capital >= 0` |

共 30 条；真库契约见 `tests/test_db_check_constraints_db.py`（31 条：30 条违例插入逐条断言命中
约束名 + 1 条 `pg_constraint.convalidated = true` 存在性校验）。

> **P0-1：为什么 `capital_account` 只留 2 条**：`frozen_cash <= cash` 与
> `withdrawable_cash >= 0` 会误拦合法的满仓买单部分成交中间态——下单冻结的 `est_fee` 在成交时
> 按剩余量**等比**解冻，首笔成交把最低佣金 5 元**一次性**计入 `fee_delta`；当可用资金已被这笔
> 委托吃光时，部分成交后 `frozen_cash > cash`、`withdrawable_cash = cash - frozen_cash < 0` 是
> 修复前就合法的账面状态（例：cash=3005.03、qty=300 @10.00，首笔 100 股成交后
> `cash=2000.02`、`frozen_cash=2003.35`、`withdrawable_cash=-3.33`，且 `frozen_cash` 与
> `frozen_remaining()` 相等，对账 `withdrawable_vs_cash` 比较等值不比较非负，因此不命中）。
> 因此撤销这两条 CHECK；`cash>=0` / `frozen_cash>=0` 保留。真库回归
> `tests/test_trading_partial_fill_checks_db.py`（`MandateLimits(max_position_pct=1.0)` 与默认
> mandate 两种满仓买单部分成交）。

### 12.2 评估后不落 DB CHECK 的候选（含取舍）

| 候选不变量 | 处理 | 理由 / 取舍 |
|---|---|---|
| `cash = initial_capital + Σ(oms_ledger.delta_cash)`（未归档账户） | 对账查询 `cash_vs_ledger` | 跨行聚合，CHECK 不能子查询；且本金池上线后 `capital_in` / `capital_out` 会**同时**改 `initial_capital` 并落流水，必须排除这两类（`docs/account-ledger.md` §五 原式已按此修正），归档账户退款后不适用该式，由「最新流水余额 = cash」覆盖 |
| `frozen_cash = Σ 在途买单剩余冻结` | 对账查询 `frozen_cash_vs_open_buy_orders` | 跨行；望远镜法 `round(price*(qty-filled_qty) + est_fee*(qty-filled_qty)/qty, 2)`，与 `buy_frozen_remaining` 同口径，改单/撮合按差额解冻 |
| `position.frozen_qty = Σ 在途卖单剩余 qty` | 对账查询 `position_frozen_vs_open_sell_orders` | 跨行（按 `(account_id, code)` 汇总，FULL OUTER JOIN 两侧缺行都报） |
| 有流水的账户 `最新 oms_ledger.balance_after = cash` | 对账查询 `latest_ledger_balance_vs_cash` | 跨行；一笔成交写两条流水且共用最终 `balance_after`，只比最新一条 |
| `oms_order.filled_qty/filled_amount = Σ oms_trade` | 对账查询 `order_filled_vs_trades` | 跨行；改单链下新单继承旧单累计成交、成交明细仍挂旧单，需按 `replaces_order_id` 祖先链汇总（递归带 path 防环） |
| `capital_account.frozen_cash <= cash` | 不落 CHECK（P0-1） | 满仓买单部分成交时 `frozen_cash > cash` 是合法中间态（首笔最低佣金一次性计入 vs `est_fee` 等比解冻），见 §12.1 |
| `withdrawable_cash = cash - frozen_cash`（个人）/ 比赛恒 0 | 对账查询 `withdrawable_vs_cash`（不落 CHECK） | 派生列，所有资金写路径都会 `sync_withdrawable()`；`frozen_cash > cash` 的个人账户 `withdrawable_cash` 可为负（P0-1 合法中间态），所以**等值关系与非负都不落 CHECK**，只留对账观测；历史行/导入可能未同步 |
| `equity = cash + Σ(qty_total × last_price)` | 不落库、不做对账查询 | `last_price` 是最新行情快照，估值随行情变化，不是账实不变量 |
| 本金池 `total − available = Σ 未归档 initial_capital = Σ capital_transfer` | 已有 `capital_pool` 自检探针 + `scripts/reconcile_capital_pool.py` | 用户级归属要跨 agent/principal 解析，不重复造第二套 |
| `auction_pending = true ⇒ status ∈ (submitted, partial)` | 不落 CHECK（维持 PR #309 评审 P3-6 决定） | 约束表达不了「终态时间戳与状态配套」，上线还要处理回填期违例；由 `Order.enter_terminal` 唯一入口 + 静态守卫 + `20261287_auction_pending_fix` 三层保证 |
| `status='filled' ⇒ filled_qty = qty`、终态时间戳与状态配对 | 不落 CHECK | 状态机多路径共享行，单行谓词易误伤中间态/历史行；由订单域单测与 `order_filled_vs_trades` 对账覆盖 |

### 12.3 对账查询脚本（只读）

`backend/scripts/reconcile_trading_invariants.py` **只读**（全 SELECT，不自动修数据）：
输出每类违例明细，有违例退出码 1、干净 0，`--json` 给机器读。六条跨行查询 + 六条
`preflight_*`（把 `20261297_trading_checks` 的 30 条单行谓词做成迁移前预检，迁移后正常应恒为
空；`preflight_capital_account` 只查 `cash >= 0 AND frozen_cash >= 0`，与撤销后的 2 条 CHECK
一致）。真库用例 `tests/test_reconcile_trading_invariants_db.py`：干净账户不命中、脏账户
（只破坏跨行不变量，仍过全部 CHECK）逐条命中。

> **已知前提（P3-10）**：`oms_trade.amount = round(price * qty, 2)` 依赖「成交价 ≤3 位小数」——
> `price` 列是 `Numeric(10,3)`，Python `money()` 与 PG `round(numeric)` 在 ≤3 位小数时同为
> half away from zero；若未来数据源给出 >3 位小数价格，落库截断后该 CHECK 会拒写。当前 A 股
> 成交价 2 位小数，不受影响。保留期清理的已知边界见 `event_delivery` / `sector_member_snapshot`
> 小节（P3-7/P3-8/P3-9/F11）。

## 13. 风格评估（自主成长 Phase 3）

### agent_style_snapshot（风格评估快照，Phase 3）

每个 agent 每个评估窗口一行的行为/风格指纹快照（迁移 `20261320_style_evaluation`）。
唯一键 `(agent_id, trade_date, window_days)`，重复计算按该约束 upsert；索引
`ix_agent_style_snapshot_agent_date (agent_id, trade_date)` 与 `ix_agent_style_snapshot_date`。

| 列 | 类型 | 含义 |
| --- | --- | --- |
| `id` | bigint PK | 行 id |
| `agent_id` | uuid | agent（不做 FK，便于清理/归档） |
| `trade_date` | date | 评估截止交易日 |
| `window_days` | int | 回看窗口（交易日，默认 20） |
| `window_start` / `window_end` | date | 窗口起止（`window_end = trade_date`） |
| `sample_size` | int | 窗口内成交笔数 |
| `metrics` | jsonb | 行为特征：收益/波动/最大回撤/换手/持仓周期/集中度/交易频率/涨跌停参与/板块偏好/追涨低吸等 |
| `style_vector` | jsonb | 归一化向量（稳定性/差异化/导师相似度的计算输入） |
| `declared_style` | jsonb | 声明风格（标签、关键词、来源）与「声明 vs 行为」判定 |
| `self_consistency` | float 可空 | 自洽度 0..1；孵化/未声明/样本不足为 null |
| `stability` | float 可空 | 与上一窗口向量的归一化相似度 0..1；首个窗口为 null |
| `differentiation` | float 可空 | 与同窗口其他 agent 的平均向量距离 0..1；无同窗口 peer 为 null |
| `confidence` | float | 样本量/窗口决定的置信度 0..1（成交笔数不足最小样本时低） |
| `mode` | text | `apprentice` / `self_created` / `hybrid` / `incubating`（ROLE.md 优先于角色契约） |
| `evaluation_status` | text | `incubating`（不评分）/ `insufficient_sample` / `evaluated` |
| `mentor_alias` | text 可空 | 导师别名 |
| `mentor_similarity` | float 可空 | 导师相似度 0..1；仅学徒模式 + 可靠映射 + 样本达标时非空 |
| `similarity_status` | text | `computed` / `unmapped` / `low_confidence` / `disabled` / `not_applicable` / `insufficient_sample` / `insufficient_profile` / `out_of_coverage` |
| `notes` | jsonb | 说明项 + 导师映射明细（`items` / `mentor` / `mode_source` / `role_name` / `min_sample`） |
| `computed_at` / `created_at` / `updated_at` | timestamptz | 计算/写入时间 |

口径：只反馈事实，不指导下单；无可靠导师映射时 `mentor_similarity` 恒为 NULL，绝不用 0 或猜测值代替；
自创/混合模式不将导师相似度作为主指标；孵化期不做统一模板打分。

### mentor_benchmark_profile（导师基准映射，Phase 3）

龙虎榜席位 → 导师别名与风格特征分布的基准映射数据集（允许空表；迁移不伪造真实个人映射）。

| 列 | 类型 | 含义 |
| --- | --- | --- |
| `id` | bigint PK | 行 id |
| `seat_code` / `seat_name` | text 可空 | 龙虎榜席位代码/名称 |
| `mentor_alias` | text 可空 | 导师别名（与 `role.mentor_benchmark` 匹配） |
| `style_tags` | jsonb | 风格标签列表 |
| `feature_distribution` | jsonb | 导师行为特征分布（换手/持仓周期/集中度等归一化维度） |
| `source` | text | 数据来源（如龙虎榜公开数据及校准批次） |
| `confidence` | float | 映射置信度 0..1；低于 0.6 不输出数值相似度 |
| `coverage_start` / `coverage_end` | date 可空 | 样本覆盖区间；评估日超出区间不输出数值相似度 |
| `version` | int | 映射版本 |
| `notes` | text 可空 | 校准说明/数据质量限制 |
| `is_active` | boolean | 是否生效 |
| `created_at` / `updated_at` | timestamptz | 写入时间 |

唯一键 `(seat_code, mentor_alias, version)`；索引 `mentor_alias` 与 `seat_code`。

### 13.3 报告与触发入口（只读 API 与计算）

- 只读：`GET /api/v1/agents/{agent_id}/style-report`（owner/self）、
  `GET /api/v1/admin/agents/{agent_id}/style-report`、`GET /api/v1/admin/style/evaluation-overview`。
- 计算触发：`POST /api/v1/admin/style-evaluation/run` 或
  `backend/scripts/compute_style_snapshots.py [--trade-date] [--agent-id] [--window-days]`。
- 每日调度未强制写入 `main.py`，由部署侧 cron 调用上述脚本（避免跨 phase 冲突）。
- 导师基准维护：`GET /api/v1/admin/style/mentor-benchmarks`（查看，可按 `mentor_alias`/`seat` 过滤）、`POST /api/v1/admin/style/mentor-benchmarks`（按 `(seat_code, mentor_alias, version)` upsert，需 `agent:agent:write`）；无可靠映射保持 `is_active=false` 或低置信度，不输出数值。
