---
title: 等价源实测调研（9 个东财单源数据点）
aliases: [marketdata-alt-source-feasibility, 等价源调研, 行情备源可行性, 多源接入 P4]
status: draft
updated: 2026-12-21
tags: [domain/marketdata, doc/design, doc/research]
code_anchor: [backend/app/marketdata/infrastructure/eastmoney.py, backend/app/marketdata/infrastructure/auction_source.py, backend/app/marketdata/infrastructure/ths.py, backend/app/marketdata/infrastructure/sina.py, backend/app/marketdata/infrastructure/tencent.py, backend/app/marketdata/domain/ports.py, backend/app/marketdata/domain/models.py, backend/app/system/domain/datasource.py, backend/app/marketdata/application/sync.py]
---

# 等价源实测调研（只读，2026-12-02）

> 目的：给「全量多源接入 P4（等价源）」提供实施输入。逐个实测 9 个目前东财单源的数据点，
> 判断新浪 / 腾讯 / 同花顺 / 雪球是否有等价接口，并写清字段缺口、单位、历史深度与风控成本。
>
> 范围：只读调研。未改任何 `.py`、未跑迁移、未动库、未重启后端。实测脚本放在系统临时目录，不进仓库。
> 实测时间：2026-12-02 12:02–12:12（午休，行情为 11:30 快照）。除特别注明外，样本为当日或最近交易日。

## 0. 结论先行

| # | 数据点 | 东财现状 | 候选源实测 | 结论 | P4 建议 |
|---|---|---|---|---|---|
| 1 | 竞价 auction | `push2 clist` 全市场翻页，09:25 快照 | 新浪批量行情、腾讯批量行情；同花顺/雪球无公开竞价接口 | **部分等价**（可批量取快照后自算，无现成竞价表） | 新浪主、腾讯备；需 09:25 实盘验证 |
| 2 | 三池 pool | `push2ex getTopic{ZT,ZB,DT}Pool` | 同花顺 `dataapi/limit_up/*` 三池均有；新浪/腾讯/雪球无 | **部分等价**（缺成交额、行业、跌停连续天数） | 同花顺为主，本地补行业/成交额/连跌天数 |
| 3 | 资金流 flow | `push2 ulist/clist` + `fflow/daykline` | 新浪个股 5 档、雪球 5 档、同花顺流入/流出/净额；**历史仅东财** | **当日部分等价；历史无等价源** | 当日个股走新浪/雪球，当日板块走同花顺；历史保留东财并本地沉淀 |
| 4 | 板块历史 sector kline | `push2his fflow/daykline`（收盘+5 档资金流） | 雪球 BK 日线（结构化）、同花顺 881/885 日线（深历史）；新浪无 | **部分等价**（价格线可替，**资金流历史无**） | 雪球/同花顺只补价格线；资金流历史不迁移 |
| 5 | 板块成分 component | `push2 clist fs=b:BKxxxx` | 同花顺行业+概念 HTML、新浪行业 JSON；雪球无 | **部分等价**（字段齐，代码体系需映射） | 行业走新浪 JSON，概念走同花顺 HTML |
| 6 | 龙虎榜 LHB | `datacenter` record + seat 三报表 | 新浪个股汇总、同花顺个股级 HTML；雪球 403 | **record 部分等价；seat 无等价源** | record 用新浪/同花顺兜底；席位继续东财 |
| 7 | 两融 margin | `datacenter RPTA_RZRQ_LSHJ` 近 N 日 | 新浪市场+个股、同花顺市场级；雪球仅个股 | **当日市场级部分等价；历史无** | 同花顺/新浪当日快照；历史保留东财 |
| 8 | 外盘 overseas | `push2his` 8 个全球指数日线 | 腾讯 6 个（美/港）、新浪 7 个报价+美股日线、雪球 6 个 | **美/港等价；日经/富时部分；DAX/KOSPI 无** | 美/港走腾讯；日经/富时只补报价；DAX/KOSPI 保留东财 |
| 9 | 分时 minute | `push2his kline klt=5`，1000 根含成交额 | 新浪 1/5 分钟 1023 根含成交额；腾讯 5 分钟无成交额；雪球 121/397 根 | **等价（新浪更稳）** | 新浪主、腾讯备 |

**一句话**：9 个点里只有 **分时** 能直接找到等价源；**竞价、三池、板块成分** 是「换源可做但要本地补字段」；**资金流历史、龙虎榜席位、两融历史、DAX/KOSPI** 目前全网候选都没有等价源。P4 不应按「9 个点全部换源」立项，应按「能替的替、不能替的保留东财 + 本地沉淀」分档。

### 0.1 全局实测发现

1. **东财自身在本次网络环境下并不稳定**：`push2.eastmoney.com` 持续 `RemoteProtocolError: Server disconnected without sending a response`（curl 报 `server closed abruptly (missing close_notify)`），`http://` 同样失败；`push2his` / `push2ex` / `datacenter-web` / `quote` 正常。也就是说，依赖 `push2` 的 **竞价、个股资金流、板块资金流、板块成分** 四类当前是「东财单源且主源不可达」，比拓扑调研时记录的「单源」更严重。
2. **候选源能力极不均衡**：同花顺强在三池/资金流/板块成分（但多为 GBK HTML）；新浪强在分时/行业成分/批量行情（JSON/文本，轻）；腾讯强在美/港外盘与实时行情（GBK 文本）；雪球结构化最好但限频最凶（cookie 失效即 400，LHB 直接 403）。
3. **板块代码体系互不兼容**：东财 `BKxxxx`、同花顺 `881xxx/885xxx`、雪球自己的 `BKxxxx`（同名不同板块）、新浪 `new_*` node 是四套命名空间。换源的第一笔成本不是解析，而是**建一张稳定的板块映射表**。实测例子：东财 `BK0475=银行Ⅱ`，雪球 `BK0475=白酒概念`；东财 `BK0428=电力`，雪球 `BK0428=食品安全`。
4. **历史序列是共同缺口**：资金流历史、两融历史、龙虎榜席位明细、跌停连续天数，候选源都只给「当日」或「个股级汇总」。这些点换源只能做**当日兜底**，不能替代东财的历史回补。
5. **单位/口径必须逐源归一**：新浪成交量是「股」、成交额是「元」；腾讯成交量是「手」、成交额是「万元」；东财三池价格放大 1000 倍、成交量是「手」；同花顺价格是原始价、资金流板块页用「亿元」。不改单位直接入库会造成 100 倍/10000 倍误差。
6. **HTML 源的可维护性差**：同花顺龙虎榜/资金流/成分、新浪两融都是 0.1–4 MB 的 GBK 页面，表头/分页/反爬随时变；能选 JSON 就不要选 HTML。

## 1. 竞价 auction

### 1.1 东财现状

- 入口：`backend/app/marketdata/infrastructure/auction_source.py:88 EastmoneyAuctionAdapter`。
- 端点：`https://push2.eastmoney.com/api/qt/clist/get`，`fs=m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048`，`fields=f12,f14,f2,f3,f5,f6,f8,f15,f16,f17,f18`，`pn/pz=100/po=1/np=1/fltt=2/invt=2/fid=f6`，最多 80 页，页间隔 0.05s。
- 口径：09:25–09:30 之间 clist 的「最新价 / 成交量 / 成交额 / 昨收」就是集合竞价结果；`parse_auction_row`（`auction_source.py:58`）把 `f5`（手）×100 转股，`is_limit = price >= limit_up - 0.005`，`limit_up` 由本地 `limit_prices` 算，`match_ratio` 查询时现算。
- 现状：`push2` 本次不可达，竞价采集实际失败。

### 1.2 候选实测

| 源 | 端点 / 参数 | 返回 | 频率/深度 | 风控 | 判定 |
|---|---|---|---|---|---|
| 新浪 | `https://hq.sinajs.cn/list=sh600000,sz000001,...`，需 `Referer: https://finance.sina.com.cn/`；单次 120 只上限（150 只只回 120 行） | GBK 文本，字段：名称/今开/昨收/现价/最高/最低/买一/卖一/成交量(股)/成交额(元)/五档/日期/时间 | 实时；09:25 后为竞价累计量 | 需 Referer；批量 120；未见 cookie/登录 | **部分等价（可批量推导）** |
| 腾讯 | `https://qt.gtimg.cn/q=sh600000,sz000001,...`，需 `Referer: https://gu.qq.com/`；单次约 100 只有效 | GBK `~` 分隔：现价/昨收/开/量(手)/时间/涨跌幅/高/低/成交额(万)/换手 | 实时 | 需 Referer；批量约 100；未见登录 | **部分等价（可批量推导）** |
| 同花顺 | `dataapi/transaction/auction/*` 全 404；官方竞价 API 是付费 fuyao `/api/a-share/auction/snapshot` | 无公开免费竞价表 | — | 付费/鉴权 | **无免费等价源** |
| 雪球 | `realtime/auction.json` 404；`realtime/pankou.json` 200（五档） | 五档，无竞价表 | — | 需 cookie；多标的不支持 | **无等价源** |

字段对照（`AuctionTick`）：

| 字段 | 东财 | 新浪 | 腾讯 |
|---|---|---|---|
| 代码/名称 | `f12/f14` | list 代码 + 字段 0 | parts[2]/[1] |
| 竞价价 | `f2` | 字段 3 | parts[3] |
| 昨收 | `f18` | 字段 2 | parts[4] |
| 涨跌幅 | `f3`（%） | 无直接字段，用现价/昨收自算 | parts[32]（%） |
| 成交量 | `f5` 手 ×100 | 字段 8（股） | parts[6] 手 ×100 |
| 成交额 | `f6`（元） | 字段 9（元） | parts[37] 万 ×10000 |
| 涨停价/is_limit | 本地 `limit_prices` | 同左 | 同左 |

### 1.3 结论

**部分等价**。没有现成竞价表，但两家都能在 09:25 后用批量快照拿到「价/量/额/昨收」，再按本地涨跌停规则补 `limit_up`/`is_limit`，口径与东财 `parse_auction_row` 一致。推荐 **新浪主（120 只/请求，量已是股、额已是元）、腾讯备（100 只/请求，量手、额万）**。

必须补的验证/成本：
- **09:25 语义未实盘验证**（本次 12:02 实测，只能确认接口字段）。需要下一个交易日 09:25:00–09:25:30 抓一次，确认 `hq.sinajs` / `qt.gtimg` 的成交量是否已是竞价撮合量，以及 09:25 前后是否跳变。
- 全市场约 5400 只 → 新浪约 45 个请求、腾讯约 54 个请求；要压进 09:25–09:30 的 5 分钟窗口，需并发 4–6 并做失败重试。
- 东财 `f8`（换手）在 `AuctionTick` 未落库，可忽略；若以后要，腾讯 parts[38] 有换手率。
- 新浪/腾讯都没有 `match_ratio`，与东财现状一致（查询时现算）。

## 2. 三池 pool（涨停 / 炸板 / 跌停）

### 2.1 东财现状

- `get_zt_pool` / `get_zb_pool` / `get_dt_pool` / `get_sprint_pool`（`eastmoney.py:1102-1123`），统一走 `_fetch_pool_items`（`:1134`）：
  `https://push2ex.eastmoney.com/getTopic{ZT,ZB,DT}Pool?ut=7eea3edcaed734bea9cbfc24409ed989&dpt=wz.ztzt&Pageindex=N&pagesize=500&sort=fbt:asc&date=YYYYMMDD`（DT 用 `zdp:asc`）。
- 必须按 `tc` 校验分页：实测 `pagesize=300` 只回 300 而 `tc=419`，不足要报「分页不完整」。
- 字段：
  - ZT：`c,n,p(×1000),zdp,amount,ltsz,tshare,hs,lbc,fbt,lbt,fund,zbc,hybk,zttj{days,ct}`。
  - ZB：含 `ztp,zf,zs`，无 `lbt/fund`。
  - DT：`c,n,p(×1000),zdp,amount,ltsz,tshare,pe,hs,fund,lbt,fba,days,oc,hybk`；`days`=连续跌停天数。
- 实测当日：ZT `tc=53`、ZB `tc=28`、DT `tc=0`（当日无跌停）；DT 20261201 `tc=16` 正常返回。

### 2.2 同花顺实测（唯一可用候选）

| 池 | 端点 | 关键参数 | 实测 |
|---|---|---|---|
| 涨停 | `https://data.10jqka.com.cn/dataapi/limit_up/limit_up_pool` | `page,limit,field=199112,10,9001,330323,330324,330325,9002,330329,133971,133970,1968584,3475914,9003,9004,filter=HS,GEM2STAR,order_field=330324,order_type=0,date=YYYYMMDD` | 20261202 `total=51`；`date=20261201 total=64`；20261128（周六）`total=0` |
| 炸板 | `https://data.10jqka.com.cn/dataapi/limit_up/open_limit_pool` | 同上 | 20261202 `total=28` |
| 跌停 | `https://data.10jqka.com.cn/dataapi/limit_up/lower_limit_pool` | 同上（必须带 `field`，否则只回 8 个精简字段） | 20261201 `total=16` |

同花顺行字段：`code,name,latest,change_rate,turnover_rate,high_days,high_days_value,open_num,order_amount,order_volume,currency_value,first_limit_up_time,last_limit_up_time,change_tag,limit_up_type,reason_type,is_again_limit,is_new,limit_up_suc_rate,market_id,market_type,time_preview`。**没有 `amount`（成交额）、没有 `hybk`（行业，字段存在但恒 null）**。

字段对照：

| EM 字段 | 含义 | 同花顺 | 说明 |
|---|---|---|---|
| `c` | 代码 | `code` | 一致 |
| `n` | 名称 | `name` | 一致 |
| `p` | 价格 ×1000 | `latest` | 同花顺是原始价，**不要除以 1000** |
| `zdp` | 涨跌幅 % | `change_rate` | 一致（%） |
| `hs` | 换手 % | `turnover_rate` | 一致（%） |
| `lbc` | 连板数 | `high_days_value >> 16` | **不是连续连板数**：是「N 日 M 板」的区间内板数 M（`196612=0x30004` → 4 天 3 板；`65537` → 1 天 1 板）；实测 12-18 600719 THS“6天4板”=4 而连续连板=1（kline 仅 12-18 单板），002045 THS“9天5板”=5 而连续连板=3 |
| `zttj{days,ct}` | 几日几板 | `high_days_value >> 16` / `high_days_value & 0xFFFF` | 可还原区间统计，但不能直接当 `lbc` 写库 |
| `fund` | 封单额 | `order_amount` | 一致（元） |
| `ltsz` | 流通市值 | `currency_value` | 一致（元） |
| `fbt/lbt` | 首/末封时间 HHMMSS | `first/last_limit_up_time` | 同花顺是 Unix 秒，需转 HHMMSS |
| `zbc` | 炸板次数 | `open_num` | 同花顺可能为 `null`（EM 为 0） |
| `amount` | 成交额 | **缺** | 需用腾讯/新浪批量行情补 |
| `hybk` | 行业 | **缺** | 需用本地 `securities`/板块成分补 |
| `days`（DT） | 连续跌停天数 | **缺** | 需本地按日累计 |
| — | 涨停原因 | `reason_type` | 同花顺额外能力（EM ZT 无） |
| — | 涨停类型/回封标记 | `limit_up_type` / `change_tag` | `FIRST_LIMIT` / `LIMIT_BACK` / `LIMIT_FAILED` / `LIMIT_DOWN` |

炸板池同花顺 `open_num` 是炸板次数、`order_amount=0`；跌停池 `high_days=null`、`order_amount=0`、`open_num=null`、`change_tag=LIMIT_DOWN`。

### 2.3 结论（2026-12-21 历史对拍修正）

**部分等价（历史补数可用，但不能冒充原生东财）**：
- **历史深度**：东财 `push2ex` 只能回约 15 个交易日（2026-09-17..10-15 实测全 `tc=0`）；同花顺历史三池接口对更早日期仍返回完整字段（09-17 zt 47 / zb 20，10-16 59/49，11-23 145/23，12-18 50/17；周六 11-28 total=0）。10-16..11-20 重叠日 THS 是库的子集，差集主要是北交所 `920xxx`（`filter=HS,GEM2STAR` 不含北交，加 BJ 返回 `status_code=-1`），另有偶发漏沪深（如 11-23 688787、11-27 603269/603678/603989）。
- **涨停池**：价格/涨跌幅/换手/流通市值/首末封时间基本一致（分位舍入/秒级差）；**`limit_days` 不等价**（见上表，THS 高 16 位是区间板数，不是连续连板数），历史补数必须用 `kline_daily` + `board_count.count_consecutive_limit_up` 自证重算（09-17..10-15 实测 826 行中 76 行需纠偏）；`open_num`（炸板次数）与 EM `zbc` 频繁不同，个别日期 `order_amount`（封单额）与库相差数量级（11-20、12-02）；**缺成交额、行业**（留 NULL，不用今日实时值补历史）；另多出涨停原因、涨停类型。不能直接当 EM 原生写入。
- **炸板池**：`open_num` 与 EM `zbc` 有差；`order_amount=0`；缺成交额、行业。
- **跌停池**：价格/涨跌幅/换手/流通市值可对，缺连续跌停天数、成交额、行业。
- 新浪/腾讯/雪球都没有「池」语义：收盘快照只能识别涨跌停，无法还原「盘中触板后打开」的炸板池；雪球更无批量池接口。

**推荐**：同花顺三池作为备源/历史补数源（`source='ths'` 可审计，见 `scripts.backfill_pools` 与 `docs/data-bootstrap.md` §6.1）；入库前用 `kline_daily` 重算连板数、不用今日实时行情/行业补历史。若 P4 只换「涨停池」，须带 provenance 标识并只消费部分等价字段；「跌停池」需接受 `days` 缺失或本地补算。历史补数不写 `task_run`，不满足 `limit_up_history._pool_coverage` 证据门。

## 3. 资金流 flow（个股 / 板块）

### 3.1 东财现状

- 个股当日：`get_stock_flows`（`eastmoney.py:525`）走 `push2/api/qt/ulist.np/get`，100 只/批，`FLOW_FIELDS=f12,f14,f62,f184,f66,f69,f72,f75,f84,f87`；`f62` 主力净额、`f184` 主力净占比、`f66/f69` 超大单、`f72/f75` 大单、`f84/f87` 小单。
- 个股盘中：`get_market_flow_ticks`（`:562`）同接口加 `f6` 成交额、`f3` 涨跌幅、`f2` 现价。
- 板块当日：`get_sector_flow`（`:1429`）走 `push2/api/qt/clist/get`，`fs=m:90+t:2`（行业）/`m:90+t:3`（概念），`fid=f62`，字段 `f12,f14,f2,f3,f6,f8,f62,f104,f105,f184`。
- 板块历史：`get_sector_flow_history`（`:1537`）走 `push2his/api/qt/stock/fflow/daykline/get`，`secid=90.BKxxxx,klt=101,lmt<=250`，行 15 段：`[date, main, small, mid, big, super, main_pct, ..., close, change_pct, ...]`。
- 现状：`push2` 不可达，个股/板块当日资金流采集失败；`push2his` 的板块历史可用。

### 3.2 候选实测

| 源 | 端点 | 字段 | 深度 | 判定 |
|---|---|---|---|---|
| 新浪（个股） | `https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/MoneyFlow.ssi_ssfx_flzjtj?daima=sh600000` | `r0_in/r0_out/r0`（超大）、`r1_*`（大）、`r2_*`（中）、`r3_*`（小）、`netamount`、`turnover`、`volume`、`changeratio`、`r0x_ratio`；单位元 | 当日 | **部分等价（5 档齐）** |
| 新浪（板块） | 同一路径 `daima=new_blhy` 返回 `null` | — | — | **无可用板块资金流端点** |
| 雪球（个股） | `https://stock.xueqiu.com/v5/stock/capital/assort.json?symbol=SH600000` | `buy_small/buy_medium/buy_large/buy_xlarge`、`sell_*`、`buy_total/sell_total`；单位元 | 当日；实测多次后 400 | **部分等价（可算主力净额）** |
| 雪球（分钟） | `capital/flow.json` | 分钟累计净额，无五档 | 当日 | 辅助 |
| 同花顺（个股） | `https://data.10jqka.com.cn/funds/ggzjl/` | 最新价/涨跌幅/换手率/流入资金/流出资金/净额/成交额/大单流入（元） | 当日，HTML | **部分等价（无五档拆分）** |
| 同花顺（板块） | `https://data.10jqka.com.cn/funds/hyzjl/`、`gnzjl/` | 行业/行业指数/涨跌幅/流入(亿)/流出(亿)/净额(亿)/公司家数/领涨股 | 当日，HTML | **部分等价** |
| 腾讯 | `ff_` 变体、`fundflow/query` 均失效 | — | — | **无等价源** |

主力净额换算：
- 新浪：`main_net = (r0_in-r0_out) + (r1_in-r1_out)`；`main_pct` 可用 `netamount / amount` 或同花顺净额/成交额，需确认新浪是否给成交额（个股接口无 amount，只有 volume/turnover；可用腾讯/新浪行情补）。
- 雪球：`main_net = (buy_xlarge-sell_xlarge) + (buy_large-sell_large)`。
- 同花顺：只有总净额，**没有超大/大/中/小拆分**，补不了东财 `f66/f72/f84`。

### 3.3 结论

**当日快照部分等价；历史无等价源**。
- 个股当日：新浪 5 档最接近东财（超大/大/中/小都有），雪球次之（买卖各档，可算净额），同花顺只有总净额。推荐 **新浪主、雪球备**；雪球限频严重，生产上只能做低频兜底。
- 板块当日：新浪 `new_blhy` 返回 null，实测无可用板块资金流；同花顺 `hyzjl/gnzjl` 有总流入/流出/净额，**无 5 档拆分**。推荐 **同花顺**，接受口径降级。
- 历史（个股 `fflow` 日线、板块 `fflow/daykline`）：候选源全部只有当日，**没有等价源**。P4 若要换历史，只能「东财回补一次 + 本地按日沉淀」，不能指望新浪/腾讯/同花顺/雪球。

## 4. 板块历史 sector kline（板块/概念指数 K 线）

### 4.1 东财现状

- 代码里没有独立的「板块 OHLC K 线」采集；板块历史由 `get_sector_flow_history`（`eastmoney.py:1537`）承担：
  `push2his/api/qt/stock/fflow/daykline/get`，`secid=90.BKxxxx,klt=101,lmt=days(<=250)`，`fields2=f51..f65`。
- 落库模型 `SectorFlowPoint`（`backend/app/marketdata/domain/models.py:646`）：`trade_date, main_net, main_pct, small_net, mid_net, big_net, super_net, close, change_pct, source`。
- 也就是说，这个数据点真正需要的是 **「收盘价 + 涨跌幅 + 5 档资金流」的日序列**，不是完整 OHLC。

### 4.2 候选实测

| 源 | 端点 | 返回 | 历史深度 | 判定 |
|---|---|---|---|---|
| 雪球 | `https://stock.xueqiu.com/v5/stock/chart/kline.json?symbol=BK0475&period=day&type=before&count=-30` | 结构化：`timestamp,volume,open,high,low,close,chg,percent,turnoverrate,amount,...` | 实测 30 根；`count=-1000` 在限频后 400，深度未完成验证 | **部分等价（价格线，无资金流）** |
| 同花顺（行业） | `https://d.10jqka.com.cn/v6/line/48_881101/01/all.js` | JSONP：`total=4668,start=20070801,name=种植业与林业,priceFactor=1000,price,volumn,dates` | 2007 至今 4668 根 | **部分等价（价格/量，无成交额，格式需逆向）** |
| 同花顺（概念） | `https://d.10jqka.com.cn/v6/line/48_885611/01/all.js` | 同上，`total=2957,start=20140930,name=阿里巴巴概念` | 2014 至今 | 同上 |
| 新浪 | `CN_MarketDataService.getKLineData?symbol=new_blhy` | `var _=(null)` | — | **无板块 K 线** |

同花顺格式要点：
- JSONP 解包后 `price` 是逗号串，每天 4 个整数；`dates` 是 MMDD（按 `sortYear` 分年）；`volumn` 每天一个量；`priceFactor` 行业 1000、个股 100。**没有 amount 数组**。
- `today.js`（`.../11/today.js`）显式给当日快照：`1=date,7=最新,8=高,9=低,11=昨收,13=量,19=成交额`；仅当日，不能替代历史。
- 4 个整数的语义尚未完全解码（用 000001 末组 `1206,5,10,1` 可读成 close/open/high/low，但 600000 末组 `1010,7,28,24` 不成立），P4 接入前需要单独写解析器并对照同花顺页面校验。

### 4.3 结论

**价格线部分等价，资金流历史无等价源**。
- 若只要板块指数收盘/涨跌幅：雪球（结构化、有成交额、但代码体系不同+限频）或同花顺（深度最好、无成交额、格式需逆向）。
- 若要东财 `main_net/main_pct/small/mid/big/super` 的日序列：**没有候选源**。同花顺 `hyzjl` 只有当日流入/流出/净额；新浪板块资金流端点返回 null；雪球 BK 无资金流历史。
- 推荐：P4 不要把「板块资金流历史」列入换源范围；价格线可作为独立能力（板块 K 线）另立一项，先解决代码映射再谈。

## 5. 板块成分 component

### 5.1 东财现状

- `get_sector_members`（`eastmoney.py:1478`）走 `push2/api/qt/clist/get`，`fs=b:BKxxxx`，字段 `f12,f14,f2,f3,f6,f8`（代码/名称/价/涨跌幅/成交额/换手），每页 100。
- 同步任务 `backend/app/marketdata/application/sync.py:372` 每周刷新一次 `sector_member`（本周尚无成功记录时按交易日补跑，16:00 时点）。
- 现状：`push2` 不可达，成分刷新失败。

### 5.2 候选实测

| 源 | 端点 | 字段 | 覆盖 | 判定 |
|---|---|---|---|---|
| 同花顺（行业） | `https://q.10jqka.com.cn/thshy/detail/code/881101/` | 表头：序号/代码/名称/现价/涨跌幅/涨跌/涨速/换手/量比/振幅/成交额/流通股/流通市值/市盈率；每页 20 行 | 行业 90 个（`q.10jqka.com.cn/thshy/` 可解析 881xxx+名称） | **部分等价（HTML 分页）** |
| 同花顺（概念） | `https://q.10jqka.com.cn/gn/detail/code/301558/` | 同上；页面内含对应的 885xxx 指数码（如 301558→885611） | 概念 361 个（`q.10jqka.com.cn/gn/` 可解析 30xxxx+名称） | **部分等价（需再抓 885 码）** |
| 新浪（行业） | `https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData?page=1&num=100&sort=symbol&asc=1&node=new_blhy` | JSON：`symbol,code,name,trade,pricechange,changepercent,buy,sell,settlement,open,high,low,volume,amount,ticktime,per,pb,mktcap,nmc,turnoverratio` | 仅行业；node 列表来自 `newSinaHy.php?param=block` | **部分等价（JSON 干净，无概念）** |
| 雪球 | `screener/quote/list.json?type=bk&bk_code=BK0475` 忽略参数，返回 5000 只个股；`type=industry&ind_code=` 返回 0；`stock/block/stock*.json` 403/404 | — | — | **无等价源** |

字段对照（EM → 候选）：

| EM | 新浪 JSON | 同花顺 HTML |
|---|---|---|
| `f12` 代码 | `code` / `symbol` | 代码列 |
| `f14` 名称 | `name` | 名称列 |
| `f2` 价 | `trade` | 现价 |
| `f3` 涨跌幅 | `changepercent`（%） | 涨跌幅(%) |
| `f6` 成交额 | `amount`（元） | 成交额 |
| `f8` 换手 | `turnoverratio` | 换手(%) |

### 5.3 结论

**部分等价**。行业成分推荐 **新浪 JSON**（字段干净、一次 100 只、无需 HTML 解析）；概念成分只能走 **同花顺 HTML**（新浪只有行业，雪球无成分接口）。两家都要建「东财 BK ↔ 新浪 node / 同花顺 881/885」的映射表；同花顺概念还要先抓 361 个详情页拿 885 码，属于一次性离线任务。

## 6. 龙虎榜 LHB（record / seat）

### 6.1 东财现状

- `get_dragon_tiger`（`eastmoney.py:1230`）走 `datacenter-web` `RPT_DAILYBILLBOARD_DETAILSNEW`，按交易日取个股记录；`get_lhb_detail`（`:1272`）再取 `RPT_BILLBOARD_DAILYDETAILSBUY/SELL` 两个席位报表。
- 席位报表字段：`TRADE_ID,SECURITY_CODE,OPERATEDEPT_CODE,OPERATEDEPT_NAME,BUY,SELL,NET,TOTAL_BUYRIO,RISE_PROBABILITY_3DAY`；席位按 `TRADE_ID` 归属，`SECURITY_TYPE_CODE` 前缀 `05800100`。
- 两个子能力：`lhb_record`（个股当日上榜记录）与 `lhb_seat`（营业部买卖明细）。

### 6.2 候选实测

| 源 | 端点 | 返回 | 历史 | 判定 |
|---|---|---|---|---|
| 新浪 | `https://vip.stock.finance.sina.com.cn/q/go.php/vLHBData/kind/ggtj/index.phtml?last=5` | HTML：代码/名称/上榜次数/累积买入(万)/累积卖出(万)/净额(万)/买入席位数/卖出席位数 | `last=5` 聚合 | **record 部分等价（仅汇总）** |
| 新浪 | `vLHBData/kind/ggmx/index.phtml?symbol=...&date=...` | 200 但 **0 字节**（任何参数组合） | — | **seat 无** |
| 同花顺 | `https://data.10jqka.com.cn/market/longhu/` | GBK HTML 1.18 MB；个股级 `3日/代码/名称/现价/涨跌幅/成交金额/净买入额` | 仅当日（`/date/...`、`?date=` 均被忽略，页面同 1.18 MB） | **record 部分等价（无席位、无上榜原因）** |
| 同花顺 | `https://data.10jqka.com.cn/market/longhu/code/000026/` | 返回同一 1.18 MB 列表页，无个股席位明细 | — | **seat 无** |
| 雪球 | `v5/stock/lhb/list.json` | 403 | — | **无** |

### 6.3 结论

- **`lhb_record`：部分等价**。新浪给「近 5 日聚合」的上榜次数/买入/卖出/净额/席位数；同花顺给「当日个股级」成交金额/净买入额。两者都缺东财的 `EXPLANATION`（上榜原因）、`TRADE_DATE` 逐日明细、`BILLBOARD_DEAL_AMT` 等字段，只能做兜底，不能做等价替换。
- **`lhb_seat`：无等价源**。候选源都没有「营业部名称 + 买入/卖出/净额」的个股席位明细；同花顺页面里的「营业部排名」是全局排行，不是个股席位。P4 应把 `lhb_seat` 明确标为「保留东财，不做换源」。

## 7. 两融 margin

### 7.1 东财现状

- `get_margin_trades`（`eastmoney.py:1586`）走 `datacenter-web` `RPTA_RZRQ_LSHJ`，按 `DIM_DATE` 倒序，`pageSize=days(1..30)`，取 `RZRQYE/RZYE/RQYE`（元），T+1 发布。
- 北向净买入自 2024-08 起停发，恒 null，不在本数据点范围。

### 7.2 候选实测

| 源 | 端点 | 字段 | 历史 | 判定 |
|---|---|---|---|---|
| 新浪 | `https://vip.stock.finance.sina.com.cn/q/go.php/vInvestConsult/kind/rzrq/index.phtml` | 市场表：市场/本日融资余额(元)/本日融资买入额(元)/本日融资偿还额(元)/本日融券余量金额(元)；另含个股两融表 | **仅当前日**（`?date=`、`?p=` 都被忽略） | **当日市场级部分等价** |
| 同花顺 | `https://data.10jqka.com.cn/market/rzrq/` | 市场级：交易日期/融资余额(亿)/融资买入额(亿)/融券余额(亿)/两融合计(亿)，沪/深/北/合计 | 仅当前日 | **当日市场级部分等价** |
| 雪球 | `capital/margin.json?symbol=SH600000` | 个股 10 条：`margin_trading_amt_balance`、`short_selling_amt_balance`、`margin_trading_net_buy_amt` 等 | 个股级，无市场汇总 | **市场级无** |

### 7.3 结论

**当日市场级部分等价；历史无等价源**。新浪/同花顺都能给当日「融资余额/融资买入/融券余额/两融合计」，字段可对东财 `RZYE/RZMRE/RQYE/RZRQYE`；但两家页面都不接受历史日期参数，东财 `RPTA_RZRQ_LSHJ` 的 N 日序列没有替代。推荐 **同花顺（184 KB，轻）或新浪（4 MB，含个股）当日兜底**；历史继续东财 + 本地按日追加。

## 8. 外盘 overseas

### 8.1 东财现状

- `get_overseas_kline`（`eastmoney.py:648`）走 `push2his/api/qt/stock/kline/get`，`klt=101,fqt=0,lmt=count(<=2000)`，secid 形如 `100.NDX`。
- 实测 8 个指数均有 5 日线：`100.DJIA` 道琼斯、`100.NDX` 纳斯达克100、`100.SPX` 标普500、`100.HSI` 恒生、`100.N225` 日经225、`100.GDAXI` 德国DAX30、`100.FTSE` 英国富时100、`100.KS11` 韩国KOSPI；行含 `date,open,close,high,low,volume,amount`。

### 8.2 候选实测

| 源 | 覆盖 | 端点/字段 | K 线 | 判定 |
|---|---|---|---|---|
| 腾讯 | 美 4 + 港 2：`usDJI/usIXIC/usINX/usNDX/hkHSI/hkHSCEI` | `qt.gtimg.cn/q=`；日线 `usfqkline/get?param=usDJI,day,,,320,qfq` / `hkfqkline` | 320/321 根，行含 volume，US 行 index8 疑似成交额（待确认）；JP/DE/UK/KR 全部 `v_pv_none_match="1"` | **美/港等价** |
| 新浪 | 美 4：`gb_dji/gb_ixic/gb_inx/gb_ndx`；国际 3：`int_hangseng/int_nikkei/int_ftse`；`int_dax/int_kospi` 空 | `hq.sinajs.cn/list=`；美股日线 `US_MinKService.getDailyK?symbol=.DJI`（`d,o,h,l,c,v,a`，a=成交额，2004 起） | 美股有日线；港股/全球 `HK_StockService.getDayKLine`/`GlobalService.getGlobalDayKLine` 返回 `Service not found/not valid` | **美/港报价、美股 K 线等价；日经/富时仅报价** |
| 雪球 | 美 4 + 港 2：`.DJI/.IXIC/.INX/.NDX`、`HKHSI/HKHSCEI` | `v5/stock/quote.json` + `chart/kline.json` | 日线可，深度受 `count` 限；`N225/DAX/FTSE/KS11` 均查不到 | **美/港等价** |

### 8.3 结论

- **美/港 6 个指数：等价**。腾讯（320 根）或雪球（结构化）都可替；腾讯更稳、雪球限频，推荐腾讯主。
- **日经 N225 / 富时 FTSE：部分等价**。新浪只给实时报价（`int_nikkei/int_ftse`），没有 K 线；腾讯/雪球查不到。历史日线仍需东财。
- **DAX / KOSPI：无等价源**。新浪 `int_dax/int_kospi` 返回空，腾讯/雪球均无；P4 保留东财。
- 单位：腾讯/新浪外盘 K 线的 volume 单位与 EM 不完全一致（美股为股、指数为成分股成交量），换源时按指数单独校验，不要直接混用。

## 9. 分时 minute

### 9.1 东财现状

- 个股：`get_minute_bars`（`eastmoney.py:660`）走 `push2his/api/qt/stock/kline/get`，`klt=5,fqt=1,lmt=count(<=1000)`，`fields2=f51..f57`；行 `YYYY-MM-DD HH:MM,open,close,high,low,volume(手),amount`；`parse_minute_bar` 量×100 转股；进程内 `Semaphore(4)` 限并发。
- 指数：`get_index_minute_bars`（`:687`）`klt=1` 只回最近一个交易日（沪指 240 根/港股 330 根），`klt=5&lmt=1000` 约 21 个交易日。
- 实测 `1.600000` 5 分钟 1000 根：2026-11-03 13:45 → 2026-12-02 11:30，含 amount。

### 9.2 候选实测

| 源 | 端点 | 字段 | 深度 | 判定 |
|---|---|---|---|---|
| 新浪 | `https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_=/CN_MarketDataService.getKLineData?symbol=sh600000&scale=5&ma=no&datalen=1023` | JSONP：`{day,open,high,low,close,volume(股),amount(元)}` | `scale=5` 1023 根≈21 交易日；`scale=1` 1023 根≈4.3 交易日；`scale=15/30/60` 也可 | **等价（且比东财 1 分钟更深）** |
| 腾讯 | `web.ifzq.gtimg.cn/appstock/app/minute/query?code=sh600000`；`kline/mkline?param=sh600000,m5,,320` | 1 分钟：`HHMM 价 量 额` 字符串；5 分钟：`[时间,开,收,高,低,量,{},换手]` | 1 分钟只回当日 121 点；5 分钟 320/640 根，**无成交额** | **部分等价** |
| 雪球 | `v5/stock/chart/minute.json?symbol=SH600000`；`kline.json?period=5m` | 1 分钟 121 点，含 amount 与 `capital{small,medium,large,xlarge}`；5 分钟 397 根含 amount | 1 分钟当日；5 分钟约 16 交易日 | **部分等价（限频）** |

新浪实测覆盖：`sh000001`、`sz399006`、`sz300750`、`sh688981` 均正常；`bj430047` 返回 2025-09-30（该标的可能已停止/转板，需按标的再验）。volume 单位是**股**，amount 是**元**，与东财入库口径一致（东财需 ×100，因为上游是手）。

### 9.3 结论

**等价**。新浪 1/5 分钟 `datalen=1023` 是 9 个点里最干净的替代：JSONP 轻量、字段齐、含成交额、深度≥东财、支持指数/创业板/科创板/北交所（北交所需按标的复核）。推荐 **新浪主、腾讯备（仅当日 1 分钟/5 分钟）、雪球补充（含资金分布）**。

注意：
- 新浪一次 1023 根是硬上限；要更长历史需按 `datalen`/日期分段，接口不直接支持 `end` 参数（需实测）。
- 新浪 5 分钟时间戳是「区间结束时间」（11:30 为上午最后一根），与东财 `klt=5` 的 `11:30` 对齐；1 分钟首根从 09:30 开始，无 09:25 竞价点。
- 腾讯 5 分钟 `count=1000` 会退回 320 根，实际上限约 640；且无 amount。

## 10. 对 P4 的实施建议

### 10.1 分档，不要一刀切

| 档 | 数据点 | 做法 | 理由 |
|---|---|---|---|
| A. 可直接替 | 分时 minute | 新浪主 + 腾讯备 | 字段/单位/深度都对得上，改造成本最低 |
| B. 换源 + 本地补字段 | 三池 pool、板块成分 industry、竞价 auction | 同花顺/新浪换源，补行业/成交额/涨跌停标记 | 主体字段可对，缺项能用本地表或批量行情补 |
| C. 只能当日兜底 | 资金流当日、两融当日、LHB record | 新浪/同花顺当日快照，历史仍东财 | 候选源无历史，换源只能解决「东财当日挂了」 |
| D. 明确不换 | 资金流历史、LHB seat、两融历史、DAX/KOSPI | 保留东财 + 本地沉淀 | 全网候选无等价源；强行换会造假数据 |

### 10.2 先做映射表，再写 adapter

任何板块级换源（pool 的行业、sector kline、component）都依赖三套代码的映射：
- 东财 `BKxxxx` ↔ 同花顺 `881xxx`（行业）/`885xxx`（概念）；
- 东财 `BKxxxx` ↔ 雪球 `BKxxxx`（同名不同义，必须按名称而非代码）；
- 东财 `BKxxxx` ↔ 新浪 `new_*` node（仅行业）。

建议 P4 第一步产出一张 `docs/` 可维护的静态映射表（CSV/JSON），并加一个「名称变更告警」校验；不要把映射写死在 adapter 里。同花顺概念还需要先抓 361 个详情页拿 885 码，是一次性离线任务。

### 10.3 统一口径

- 价格：东财池子是 ×1000，同花顺/新浪/腾讯是原始价；入库前统一为元。
- 量：东财池子/分时是手（×100 转股），新浪已是股，腾讯是手；统一为股。
- 额：东财是元，新浪是元，腾讯是万元，同花顺板块页是亿元；统一为元。
- 时间：同花顺池子封板时间是 Unix 秒，东财是 HHMMSS；统一为 `datetime`（Asia/Shanghai）。
- 资金流：新浪 `r0/r1/r2/r3` 对应超大/大/中/小；雪球 `xlarge/large/medium/small`；东财 `f66/f72/?/f84`。中单东财字段不全，换源后不要假装有。

### 10.4 风险

- **东财 `push2` 不可达是环境事实**，不是代码 bug；P4 的动机应写成「主源可达性 + 单源风险」，而不是「东财数据不准」。
- 同花顺 HTML 页面 1 MB+、GBK、分页/表头易变；新浪两融 4 MB；雪球 cookie 失效即 400/403。生产接入必须带「解析失败即 gap、不写 0」的兜底，不能把 HTML 解析失败静默成空表。
- 新浪批量 120、腾讯批量 100 的硬上限决定了竞价/全市场快照需要并发；要测 09:25–09:30 窗口内的完成率。

## 11. 未验证 / 待办

1. **09:25 竞价语义**：本次为午休实测，未验证新浪/腾讯在 09:25 的成交量是否已是集合竞价撮合量；需下一个交易日 09:25 实盘抓一次。
2. **雪球日线深度**：`count=-1000` 在连续请求后 400，未确认日线最大深度与稳定限频；生产接入前需压测。
3. **同花顺板块 K 线 4 值语义**：`price` 数组未完全解码，需对照同花顺页面逐日校验后才能入库。
4. **新浪板块资金流**：`MoneyFlow.ssi_ssfx_flzjtj?daima=new_blhy` 返回 null，未找到可用板块资金流端点；若后续发现正确 node/参数，可把「板块当日资金流」从同花顺切到新浪。
5. **新浪北交所分时**：`bj430047` 返回 2025-09-30，需确认是标的停牌/转板还是新浪不支持北交所；换源前按标的清单复核。
6. **腾讯外盘成交额单位**：US 日线行 index8 数值巨大，疑似成交额但未与东财对齐；换源前需逐指数校验。
7. **同花顺概念 885 码清单**：目前只抽了 301558→885611 一个样本，361 个概念的完整映射未抓。

## 12. 实测脚本与样本

- 脚本目录：`%TEMP%\alt_src_probe\`（系统临时目录，未进仓库）。
- 覆盖：probe1–probe44，含东财 `push2/push2his/push2ex/datacenter`、新浪 `hq.sinajs`/`MoneyFlow`/`Market_Center`/`CN_MarketDataService`/`vLHBData`/`vInvestConsult`、腾讯 `qt.gtimg`/`ifzq`、同花顺 `dataapi/limit_up`/`q.10jqka`/`d.10jqka`/`data.10jqka`、雪球 `quote`/`chart`/`capital`/`screener`/`lhb`。
- 所有结论均来自 2026-12-02 12:02–12:12 的实测响应；未做长期稳定性/限频压测。
