---
title: 数据源清单
aliases: [Data Source Inventory, 数据源]
status: stable
updated: 2026-12-24
tags: [doc/reference, domain/marketdata]
code_anchor: [backend/app/marketdata]
---

# 数据对接清单

> 目标：把已验证可用的数据对接能力，作为 `ashare-arena` 的数据层基座输入。
> 结论先行：**全部外部数据源零密钥、零账号**，主力是东方财富公开接口。
> 早期实现用 `requests`（同步）；**本项目全部用 `httpx.AsyncClient`**，全异步栈：
> 抓取 `httpx` / 数据库 `asyncpg` / ORM `SQLAlchemy asyncio` / 队列 `arq` / 定时 `APScheduler(AsyncIOScheduler)`。
> 唯一同步点是 `pandas`（CPU 密集解析/指标计算），用 `anyio.to_thread.run_sync` 丢线程池，不阻塞事件循环。
> 本项目共梳理 **240+ 个 REST 端点**，覆盖行情 / K 线 / 板块 / 资讯 / 情绪 / 账户 / 任务调度（回测/策略端点不接入）。

---

## 1. 外部数据源清单（可直接复用）

### 1.1 东方财富公开接口（主力，零密钥）

| 用途 | 接口 | 备注 |
|---|---|---|
| 涨停 / 炸板 / 跌停池 | `push2ex.eastmoney.com/getTopicZTPool` / `getTopicZBPool` / `getTopicDTPool` | `date=YYYYMMDD` 可回溯，但**只能回约 15 个交易日**；跌停池必须 `sort=zdp:asc`，否则返回空池 |
| 强势股池 | `push2ex.eastmoney.com/getTopicQSPool` | `sort=zdp:desc`，date 必传但**不认历史**，只能实时抓 |
| 龙虎榜榜单 | `datacenter-web.eastmoney.com/api/data/v1/get` `RPT_DAILYBILLBOARD_DETAILSNEW` | `filter=(TRADE_DATE='YYYY-MM-DD')`，pageSize 上限 500 |
| 龙虎榜买卖席位 | 同上报 `RPT_BILLBOARD_DAILYDETAILSBUY` / `...SELL` | 每只各 5 席，含机构专用/沪深股通分类依据 |
| 板块主力净流入历史 | `push2his.eastmoney.com/api/qt/stock/fflow/daykline/get` | **板块 `kline/get` 的 f62 恒 0**，历史资金流必须走 fflow |
| 行业板块兜底 | `vip.stock.finance.sina.com.cn/q/view/newSinaHy.php?param=block` | GBK；有涨跌幅/成交额/领涨股，**无主力净流入、无概念板块** |
| 个股行情兜底 | `qt.gtimg.cn/q=sh600000,sz000001` | GBK；单请求 ≤50 只；**科创板 f6 单位是股，其余是手** |
| 个股日/周/月/分钟 K 线 | `push2his.eastmoney.com/api/qt/stock/kline/get` | `klt` 1/5/15/30/60/101/102/103，`fqt=1` 前复权 |
| 个股分时 | `push2his.eastmoney.com/api/qt/stock/trends2/get` | `ndays=1` 121 点、`ndays=5` 五日，含均价线 |
| 实时行情 / 板块排行 | `push2.eastmoney.com/api/qt/clist/get` / `ulist.np/get` | 行业 `m:90+t:2`、概念 `m:90+t:3`、地域 `m:90+t:1` |
| 板块历史 K 线 | 同个股 K 线，`secid=90.BK1201` | 每根 K 线第 7 字段 = 当天成交额 |
| 全市场股票名单 | `clist` + `fs=m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048` | 已灌 5927 只 |
| 指数 K 线 | 同上 `kline/get` | 上证/深成/创业板/科创50/北证50/沪深300，内码 `sh/sz/cyb/kc50/bj50/hs300` |
| 外盘 | `realtime.py` GLOBALS | 韩国 KOSPI secid = `100.KS11` |
| 集合竞价快照 | `clist/get`（`pn` 翻页、`pz` 上限 100） | 09:25:05 抓，5927 只约 15–25 秒 |

### 1.2 资讯源

| 源 | 接口 | 状态 | 作用 |
|---|---|---|---|
| 财联社电报 | `cls.cn/v1/roll/get_roll_list` | 已接入（主源） | A 股最快，**唯一带题材标签**（`subjects`，栏目名需过滤），`sign=md5(sha1(...))` 公开算法，`rn` 上限 50 不翻页 |
| 华尔街见闻全球 | `api-one-wscn.awtmt.com/apiv1/content/lives`（旧域 `api-one.wallstcn.com` 已退役，保留作兜底） | 已接入 | 海外/宏观，`score>=2` 标重要；无 A 股题材（sectors 常空） |
| 同花顺 7×24 | `news.10jqka.com.cn/tapp/news/push/stock` | 已接入 | 国内公司新闻，`tags` 当题材、`stock` 当股票 |
| 东财快讯 102/103 | `newsapi.eastmoney.com/kuaixun/v1/getlist_102_ajaxResult_50_{page}_.html` | 兜底 | 无题材/级别字段，响应前缀 `var ajaxResult=` |
| 金十 | `flash-api.jin10.com/get_flash_list` | **502 不可用** | 别接 |

### 1.3 申万行业（互斥口径，补东财板块重叠的缺口）

| 用途 | 接口 | 备注 |
|---|---|---|
| 当日行情 | `swsresearch.com/institute-sw/api/index_publish/current/` | 一级 31 个、二级 124 个，`l5`=成交额（百万元） |
| 历史日线 | `.../trend/?swindexcode=801010&period=DAY` | `bargainsum`=成交额（亿元） |

⚠️ 站点证书链不完整，requests 必须 `verify=False`。

---

## 2. API 端点领域分组（240+ 个）

| 领域 | 端点（前缀 `/api/v1/`） | 说明 |
|---|---|---|
| **行情/分时/K线** | `quotes` `market` `market/intraday` `kline/{code}` `minute/{code}` `trend/{code}` `stockdetail/{code}` `stocks?q=` | 实时价、K线、分时、个股画像 |
| **涨停/炸板/跌停** | `zt/{day}` `zt-reason` `ztflow` `limitlive` `livedash` `seal/{code}` `seal/tick/{code}` `seal/day/{day}` `broken/{day}` `auction*` | 涨停池、封单、炸板、集合竞价 |
| **板块/水位** | `sectorwater` `sectorhist/{board}` `sectorkinds` `sectormembers/{board}` `sectors/{day}` `sector/pool` `newconcepts` | 行业/概念/申万四口径水位、成分股 |
| **指数** | `indexlist` `indexkline/{code}` `indexdetail/{code}` `indextrend/{code}` | 大盘指数 K 线 |
| **资讯** | `news` `news/topics` `news/sync` `briefing` `advice` | 财联社电报 + 题材热度 |
| **情绪/事件日历** | `emotion` `emotion/{day}` `calendar*` `candidates/{day}` `leaders/{day}` `themes/{day}` `themes/stock/{code}` | 市场情绪、事件日历、龙头/题材 |
| **龙虎榜** | `lhb/{day}` `lhb/stock/{code}` `lhb/aliases` `lhb/dates` `lhb/market` `lhb/inst` `lhb/active` | 龙虎榜、游资别名 |
| **账户/持仓/成交** | `accounts*` `positions` `positions/live` `trades` `trades/import` `trades/imports` `pnl/daily` `pnl/record` `assets` `gates/accounts` | 模拟账户、仓位、交割单导入、盈亏 |
| **观察池** | `watchlist*` | 自选池（观察池，区别于持仓） |
| **Agent/编排** | `agent/runs` `agent/actions` `agent/decisions` `agent/slots` `agent/checks` `council*` `tools*` `signals*` | agent 运行、决策、工具、信号 |
| **调度/守护** | `tasks*` `auto/rules` `auto/status` `auto/tick` `daily/close` `watchdog*` `coverage*` `selfcheck*` `health*` | 定时任务、自动买入、收盘例行、自检 |
| **元信息/系统** | `meta/routes` `meta/schema` `system/status` `system/tables` `system/data` `system/doctor` `config*` `dates` `market-days` | 路由清单、配置、交易日 |

---

## 3. 数据库表（PostgreSQL，schema 目录）

| 类别 | 表 | 说明 |
|---|---|---|
| 证券主数据 | `securities` | 全市场 5927 只代码/名称 |
| K 线 | `kline_daily`（656 万根，前复权）`index_kline` | 指数与个股分表（000001 撞号） |
| 板块 | `sector_daily`（含 `kind`）`sector_member` | 行业/概念/申万四口径水位 |
| 涨停池 | `zt_pool` `zb_pool` `dt_pool` | 涨停/炸板/跌停池（东财约 15 日回溯；更早空档可 `scripts.backfill_pools` 用同花顺历史池补，source=ths 部分等价，见 `docs/data-bootstrap.md` §6.1） |
| 竞价 | `auction_daily` `auction_runs` | 集合竞价快照 + 流水 |
| 资讯 | `news` | `id` 前缀 `cls-/wscn-/ths-/em-` |
| 情绪/日历 | `emotion_daily` `calendar_events` | 情绪 + 事件日历 |
| 账户/交易 | `accounts` `trades` `trade_imports` `positions` | 模拟账户、成交、交割单 |
| 观察池 | `watchlist` | `expire_at` 过期自动清 |
| 调度 | `tasks` `task_runs` `auto_state` | 定时任务、自动买入规则 |

---

## 4. 核心算法（可直接搬）

- **板块水位**：`share = 板块成交额 ÷ 同 kind 板块成交额之和`；`rankPct = 当日 share 在同 kind 板块中的横截面名次`（1=最高，不是近 60 日分位）；`crowd = share ÷ 前 5 个已收盘交易日 share 均值`；`shareDelta = share − 上一已收盘交易日 share`。读法：高水位+涨=主线，高水位+跌=放量出货。
- **涨停判定**（无涨停字段，按板块阈值反推）：主板 `change_pct >= 9.7`、创业/科创 `>= 19.5`、北交 `>= 29.5`。
- **连板数**：窗口函数推连续涨停天数，`grp` 分组 + `row_number() - 1`（那个 `-1` 不能省，否则首板显示成 2 板）。
- **集合竞价强弱**：竞价额 ÷ 昨日成交额 > 5% 且高开 3%+ = 9:25 被抢。

---

## 5. 复用要点与坑（防踩）

1. **字符集**：东财接口是 UTF-8（不是 gbk），早期按 gbk 解出乱码。
2. **无 SLA**：东财公开接口随时可能改字段，所有解析要做 `len(parts)` 与 `_num()` 容错，失败返回结构化错误而非抛异常。
3. **软限流**：个股 K 线/分时 20s 缓存、板块水位 60s 缓存、板块回填 8 路线程池（496 板块 130 天 38s）。
4. **涨停池 15 日限制**：东财 `push2ex` 只能回约 15 个交易日（更早 date 返回 `tc=0`），历史只能从现在开始攒（本库 10/16 起）；15:05 后采集，早了拿的是上一交易日快照。**同花顺历史三池接口**（`limit_up_pool` / `open_limit_pool` / `lower_limit_pool`，见文末附录）可返回更早历史日期，但仅部分等价（`filter=HS,GEM2STAR` 不含北交 `920xxx`、偶漏沪深、无 amount/sector、`open_num`/部分 `order_amount` 与东财有差、`high_days_value>>16` 是区间内板数不是连续连板），历史空档补数用 `python -m scripts.backfill_pools`（默认 dry-run、只补库内 0 行空档、不写 task_run、需 owner 批准才 apply）。
5. **财联社不能翻页**：`rn` 上限 50，必须定时落库（停机超 1h 永久丢数据）。
6. **题材榜只从财联社重算**（`source='cls'`），否则同一件事被算多次。
7. **概念板块是重叠标签**，占比只在同 `kind` 内归一；申万 `sw1/sw2` 才互斥。
8. **集合竞价硬窗口** 09:25–09:30，起来晚于 09:31 当天不补（宁缺毋滥）。
9. **DB timestamptz 带时区**，与本地 naive 时间相减会 `TypeError`，统一 `_naive_local()`。
10. **`push2` 与 `push2ex`/`push2his` 是不同网关**：2026-11-19 实测 `push2`（clist/stock/ulist）会整体返回空响应（本机 IP 被限流，curl 同样失败），而 `push2ex`（池子）与 `push2his`（K 线/资金流）正常。因此行情与行业板块都做了兜底：东财 → 腾讯行情 / 新浪行业。
11. **ulist 与 stock/get 字段编号不同**：批量行情 `ulist.np/get` 用 `f2,f3,f5,f6,f8,f12,f14,f15,f16,f17,f18,f124`，直接套 `stock/get` 的 `f43,f44...` 会全空。
12. **板块成分股每页硬上限 100**：`clist?fs=b:BK0475&pz=200` 实际返回 100 条，必须按 `total` 翻页（否则只存到前 100 只）。
13. **请求头**：东财对裸 `python-httpx` 客户端会直接断连，必须带浏览器 `User-Agent` + `Referer`。
14. **腾讯 f6 单位不一致**：主板/创业/北交的成交量字段是「手」，科创板（68 开头）直接是「股」；统一乘 100 会让科创量放大百倍。判断 `code.startswith("68")`。**但五档量（parts[9..]）对所有代码都是手，统一 ×100 为股**：2026-12-24 收盘后小样本对拍，`sh688002` 腾讯 ask1 raw 29 ↔ 新浪 2905 股、`sh688012` 腾讯 bid1 raw 24 ↔ 新浪 2414 股，`sh688981` f6 已按股、总量与成交额一致；不要对 68 开头五档量另按 200 股/手。该对拍只覆盖收盘后一时点，连续竞价长窗口尚未复验。另：腾讯 0.00/0 占位档不能当有效档（价+量一起判空，单边空不补 0）。
15. **腾讯不覆盖北证 50 历史**：`param=bj899050,day,,,640,` 只回 1 根且 HTTP 200，不能靠异常发现；全历史兜底链按「返回根数 < 100 视为该源不可用」换源，最终新浪 `CN_MarketDataService.getKLineData`（`datalen` 上限 1023）补齐。
16. **池子字段刷新必须用 `excluded`**：`insert ... on conflict do update set_={col: table.c[col]}` 是「保持旧值」的空操作，只有 `stmt.excluded[col]` 才会用本次抓到的值（曾导致涨停池的 `name/封单` 一直是 NULL）。
17. **asyncpg 单语句参数上限 32767**：批量入库按 1000 行分批，否则 `InterfaceError: the number of query arguments cannot exceed 32767`。
18. **同一个 `f84`/`f85` 在不同端点上是两个东西**：`stock/get`（单只）里 `f84`=总股本、`f85`=流通股本；而 `clist/get`（列表）里 `f84`=小单净流入、`f85`=小单净占比——**列表里根本没有股本字段**。全市场流通股本只能用 `clist` 的 `f21`（流通市值）÷ `f2`（最新价）推：实测 `000001` 238,689,925,389.3 / 12.3 = 19,405,684,991，与 `stock/get` 的 `f85` 逐位一致；`688981` 得到的 2,000,593,909 是**科创板 A 股流通股本**（不是总股本）。停牌/无价时 `f2` 返回 `"-"`，此时整条丢弃、库里保持 NULL（不填 0）。
19. **三池（`getTopic{ZT,ZB,DT}Pool`）按 `pagesize` 截断、不报错**：上游返回体里的 `tc` 是当日总条数，`pool` 只是本页。2026-11-27 实测 `pagesize=300` 时 `tc=419` 只回 300 条，采集原样落库，页面就显示「涨停 300 家」（实际 400+）。必须按 `Pageindex`（**0 起**）翻页取到 `len >= tc` 或空页为止（`eastmoney.py` 的 `_fetch_pool_items`，`POOL_PAGE_SIZE=500`）；盘中列表会整体后移，跨页要按代码去重。

20. **华尔街见闻换了 API 域**：2026-11-27 实测旧域 `api-one.wallstcn.com` 已从公共 DNS 摘除（阿里 DNS 返回 NXDOMAIN、TLS 握手直接断、HTTP 明文返回空），官方站点现用 `*-wscn.awtmt.com` 一族（`api-ddc-wscn` 行情 / `wpimg-wscn` 图片 / `api-one-wscn` 快讯）。现用 `api-one-wscn.awtmt.com/apiv1/content/lives` 实测 HTTP 200，`data.items` 字段与旧解析器逐一对应（`id/title/content_text/display_time/highlight_title/score/related_themes/tags/symbols`）。`WscnNewsAdapter` 按 `WSCN_NEWS_URLS` 顺序各试一次（多域时不重试，换域不是瞬时抖动），全失败才记 `news:fetch_failed:wscn`。

21. **`ulist.np` 的市场号 `f13` 会返回整数 `0`**：深市/北交/中证系列指数（`0.399001`、`0.899050`、`2.930050`）的 `f13` 是整数 `0`，沪市是 `1`、中证A50 是 `2`。解析时用 `data.get("f13") or ""` 判空会把 `0` 当缺失（整数 `0` 是 falsy），整行被跳过——2026-11-30 现场表现是「同一批请求只有沪市指数拿到盘中价，深市 6 个停在上一交易日」。判空要用 `is None`，并校验市场号是数字（停牌行会给 `"-"`）。`parse_index_quote` 已按此修，`tests/test_index_live.py` 锁住。

22. **`ulist.np` 估值字段（S2 第 0 步 2026-12-09 实测，60 批全市场）**：字段 `f9`=PE(TTM) / `f23`=PB / `f10`=量比（multiple，2.0=2 倍）/ `f20`=总市值（元）/ `f21`=流通市值（元），`f12` 代码、`f13` 市场、`f124` 快照时点。单批 100/120/150/200/300/500 只都返回 200（500 只里 6 只退市无返回，`data.total=494`），800 只 `414 Request-URI Too Large`——**取 100 只/批**（56–60 批/日）。全市场 60 批、2.60s（中位 41ms，max 157ms），紧接着再跑一轮 60 批 2.62s，无 429/频控。空值形态是字符串 `"-"`（不是 null）：全市场 5935 只里 PE 缺 350、PB 缺 350、量比缺 354、总市值缺 349、流通市值缺 347；PE 可为负（1495 只，亏损），PB 也可为负（57 只），市值/量比不会为负。`stock/get` 即使请求 `f9/f23/f10/f20/f21` 也不返回这些字段（只回 `f2/f12/f14` 等），**估值只能走 ulist**。最新 `kline_daily` universe 5579 只实测 100% 覆盖（5 字段全非空），故 `fact_valuation` 单日覆盖率门槛取 95%。

### 采集入库（Sync）

- CLI：`cd backend && .venv/Scripts/python -m scripts.sync_marketdata --what pools,lhb,sector,sector-flow,members,index [--date YYYY-MM-DD] [--board BK0475] [--index sh,sz,cyb,kc50,bj50,hs300]`
- 板块资金流回填：`--what sector-flow` 走 `fflow/daykline`（每板 90 天），板块清单默认取本地 `sector_daily` 并只保留 `BKxxxx`（申万 801xxx 在 `sector_daily` 里但东财不认）。
- 用例：`marketdata/application/sync.py`（`SyncPools / SyncSectorDaily / SyncIndexKline / SyncLhb`），端口 `SyncRepository`，实现 `infrastructure/sync_repository.py`。
- 指数全历史：东财 `kline/get` 按 `end` 向前翻页（单次上限 2000）→ 腾讯 `fqkline/get`（约 640 根）→ 新浪（1023 根）。

## 附：同花顺涨停揭秘（涨停原因）

- 端点：`https://data.10jqka.com.cn/dataapi/limit_up/limit_up_pool`，参数 `filter=HS,GEM2STAR&order_field=330324&order_type=0&limit=200&field=…&date=YYYYMMDD`。
- 历史三池：同端点路径换 `open_limit_pool`（炸板）/ `lower_limit_pool`（跌停），同参数可查远早于 15 日的日期（2026-12-21 实测 20260917 zt total=47 / zb total=20；周六 20261128 total=0）。`filter` 只支持 `HS,GEM2STAR`，不含北交所 `920xxx`（加 BJ 返回 `status_code=-1`）。
- 必带 `Referer: https://data.10jqka.com.cn/market/ztgc/` 与浏览器 UA；偶尔直接断 TLS（SSLEOF），重试两次能过。
- `reason_type` 是「A+B+C」整串（拆成 `tags`），`first_limit_up_time` 是 unix 秒，`high_days` 是文本（如 `3天2板`）；`high_days_value` 低 16 位是统计天数、高 16 位是**区间内板数**（不是连续连板数）；`open_num` 炸板次数、`order_amount` 封单额、`currency_value` 流通市值，均无 `amount`/行业（缺失留 NULL，不用今日实时值补历史）。
- 纪律：原因原样存、tags 拆分存；**不拿同花顺涨停池的首封/连板数覆盖东财原生采集**（两边口径有差，连板数必须用 `kline_daily` 自证纠偏）；历史空档补数只写 `source='ths'` 并保留 provenance，不写 `task_run`。
