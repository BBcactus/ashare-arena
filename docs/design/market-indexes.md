---
title: 行情页全量指数与点击看图
aliases: [market-indexes, 全部指数, 指数矩阵, 指数分时, 外盘日线]
status: draft
updated: 2026-11-30
tags: [doc/design, domain/marketdata, domain/frontend]
code_anchor: [backend/app/marketdata/api/routes.py, backend/app/marketdata/application/search.py, backend/app/marketdata/application/get_overseas.py, backend/app/marketdata/application/get_minute.py, backend/app/marketdata/application/sync_extras.py, backend/app/marketdata/application/sync_runner.py, backend/app/marketdata/infrastructure/eastmoney.py, backend/app/marketdata/infrastructure/sync_repository.py, frontend/src/pages/MarketPage.tsx, frontend/src/pages/IndexDetailPage.tsx, frontend/src/lib/queries.ts]
---

# 行情页全量指数与点击看图（第一阶段：盘点与接口方案）

## 0. 一句话结论

库里现在只落了 **6 个 A 股指数日线 + 10 个外盘/商品/汇率标的日线**。参考图里其余品类——上证50 / 中证500 / 中证1000 / 中证A500 / 创业板50 / 深证100、恒生科技 / 国企指数 / 中国互联网30 / 恒生医疗保健 / 港股创新药、台湾加权、离岸人民币、A50 期指 / 纳指期货 / 布伦特原油——**库里一条都没有**，但东财 `push2his` 对它们都有日线，现有 `EastmoneyAdapter.get_overseas_kline` / `get_index_kline_all` 不用新增外部数据源就能取；缺的是**元数据、采集清单和读接口**。

国内指数分时没有落库，但东财 1 分钟接口对指数 secid 可用（实测 `1.000001` 返回 240 根）；只要给适配器加一个「按指数 secid 取分钟线」的方法，就能做**当天分时**。跨历史日期的 1 分钟分时没有上游来源，要落 `index_minute` 表才有。

> 说明：owner 附的三张参考图在仓库里不存在（`reports/market-ref/` 目录本 worktree 与主 checkout 都没有），本文的分区与品类以任务文字列出的项为准，不猜测图里未写出的条目。

## 1. 现有数据盘点（只读实测，2026-11-30，库 `ashare_arena_uuid_v1`）

### 1.1 一览

| 用途 | 表 | 粒度 | 实际覆盖 | 最新数据 | 行数 | 采集入口 |
|---|---|---|---|---|---|---|
| 国内指数日线 | `index_kline` | 日 | 6 个指数 | 2026-11-27 | 29,610 | `SyncIndexKline`（每日 15:30，`task_run` 名称 `index`） |
| 国内指数元数据 | `index_meta` | 行 | 6 个指数 | 种子于 2026-11-19 | 6 | **没有运行期写入方**（`upsert_index_meta` 无调用者） |
| 外盘/港股/商品/汇率日线 | `overseas_kline` | 日 | 10 个 secid | 2026-11-27（美股 3 个到 11-25） | 5,422 | `SyncOverseasKline`（每日 16:20，`task_run` 名称 `overseas`） |
| 个股日线 | `kline_daily` | 日 | 5,927 只 | 2026-11-27 | 18,410,201 | `--what kline`（按 30 天窗口，默认不跑） |
| 个股分钟线 | `kline_minute` | 5 分钟 | 1,178 只（池子并集） | 2026-11-27 | 129,600 | `--what minute`（只覆盖涨停/炸板/跌停/持仓/自选） |
| 个股快照 | `quote_tick` | 秒级采样 | 215 只 | 2026-11-27 14:56（北京） | 124,213 | 盘中快照任务；不等同于全市场 tick |
| 证券主数据 | `securities` | 行 | 5,928 只 | — | 5,928 | `--what float-shares` / `securities` |

### 1.2 国内指数（`index_kline` + `index_meta`）

`index_meta` 6 行，`kind` 全是 `index`：

| key | 名称 | 东财 secid | index_kline 根数 | 起始日 | 最新日 |
|---|---|---|---|---|---|
| `sh` | 上证指数 | `1.000001` | 8,773 | 1990-12-19 | 2026-11-27 |
| `sz` | 深证成指 | `0.399001` | 8,728 | 1991-04-03 | 2026-11-27 |
| `cyb` | 创业板指 | `0.399006` | 4,005 | 2010-06-01 | 2026-11-27 |
| `kc50` | 科创50 | `1.000688` | 1,674 | 2019-12-31 | 2026-11-27 |
| `bj50` | 北证50 | `0.899050` | 1,111 | 2022-04-29 | 2026-11-27 |
| `hs300` | 沪深300 | `1.000300` | 5,319 | 2005-01-04 | 2026-11-27 |

`index_kline` 字段：`code / trade_date / open / high / low / close / change_pct / volume / amount / ingested_at`，主键 `(code, trade_date)`，与个股 `kline_daily` 分表（`000001` 在两张表里是不同标的）。

**注意**：`index_meta` 的 6 行是建表时种下的，代码里 `SqlSyncRepository.upsert_index_meta`（`backend/app/marketdata/infrastructure/sync_repository.py:1281`）**没有任何调用者**。新增指数只改 `DEFAULT_INDEXES` 能补 `index_kline`，但 `index_meta` 不会自动多出行——中间件里查名称/基准的地方会缺失。

### 1.3 外盘 / 港股 / 商品 / 汇率（`overseas_kline`）

`overseas_kline` 字段：`secid / us_date / open / high / low / close / change_pct / volume / amount / ingested_at`，主键 `(secid, us_date)`。`us_date` 实际是**上市地本地交易日**，不只美股，港股、期货、汇率也塞在同一列，命名有历史债（见 §3.4）。

| secid | 名称 | 根数 | 起始日 | 最新日 |
|---|---|---|---|---|
| `100.DJIA` | 道琼斯 | 543 | 2024-09-27 | 2026-11-25 |
| `100.NDX` | 纳斯达克100 | 543 | 2024-09-27 | 2026-11-25 |
| `100.SPX` | 标普500 | 543 | 2024-09-27 | 2026-11-25 |
| `100.HSI` | 恒生指数 | 545 | 2024-09-11 | 2026-11-27 |
| `100.N225` | 日经225 | 544 | 2024-09-02 | 2026-11-27 |
| `100.KS11` | 韩国综合 | 545 | 2024-08-29 | 2026-11-27 |
| `100.GDAXI` | 德国DAX | 545 | 2024-10-04 | 2026-11-27 |
| `100.FTSE` | 英国富时100 | 524 | 2024-11-04 | 2026-11-27 |
| `100.UDI` | 美元指数 | 545 | 2024-10-28 | 2026-11-27 |
| `101.GC00Y` | COMEX黄金 | 545 | 2024-10-18 | 2026-11-27 |

`SyncOverseasKline` 每次拉 520 根、按 `(secid, us_date)` 幂等 upsert；`pct` 用 `close/prev_close - 1` 现算（不信上游 f58）。

### 1.4 个股行情

- **日线**：`kline_daily` 18,410,201 行 / 5,927 只 / 1990-12-19 起，最新 5,576 只到 2026-11-27；主列不复权原价，`adj_*` 是派生列。
- **实时**：没有全市场实时表，`/market/quotes` 每次现打东财 `ulist.np`（最多 50 只/次，20 秒缓存）；`quote_tick` 只是 215 只的盘中采样，保留约 5 个交易日，**不能当全市场行情源**。
- **分钟**：`kline_minute` 仅 1,178 只、5 分钟、2026-11-02..2026-11-27；按日 148–404 只（2026-11-27 为 404 只 / 19,392 行）。
- 结论：参考图里的「个股」分区，现有 `/market/stocks`（全市场筛选）+ `/market/ranking`（排行）+ `kline_daily` 已经覆盖，不需要新增采集。

### 1.5 采集入口与调度

| 任务 | 代码 | 频率 | 说明 |
|---|---|---|---|
| 国内指数 | `SyncIndexKline`（`backend/app/marketdata/application/sync.py:159`） | 每日 15:30 | 遍历 `DEFAULT_INDEXES`（`sync_runner.py:68`，6 个） |
| 外盘 | `SyncOverseasKline`（`backend/app/marketdata/application/sync_extras.py:365`） | 每日 16:20 | 遍历 `OVERSEAS_SECIDS`（`sync_extras.py:331`，10 个） |
| 个股分钟 | `--what minute` | 定时 | 只采池子并集，不采指数 |
| 个股日线 | `--what kline` | 手动/按需 | 全市场逐只，默认不跑 |

`task_run` 里最近一次 `index` / `overseas` 均成功、`gaps=[]`；`index` 的 `DEFAULT_INDEXES` 和 `index_meta` 是两处独立的硬编码/种子，新增指数要同时动。

## 2. 差距清单：参考图品类 vs 现有数据

「现有适配器能否取」的判据是**实测东财 kline 接口返回了日线**（`push2his.eastmoney.com/api/qt/stock/kline/get`，`klt=101&fqt=0`），不是按代码猜的。

### 2.1 国内指数（`index_kline` 路线）

| 参考项 | 库里 | 东财 secid | 上游日线根数 | 现有适配器 | 结论 |
|---|---|---|---|---|---|
| 上证50 | ❌ 无 | `1.000016` | 5,562 | ✅ `get_index_kline_all`（`secid_for_index` 已支持 `1.`） | 加 key + 补采 |
| 中证500 | ❌ 无 | `1.000905` | 5,319 | ✅ 同上 | 加 key + 补采 |
| 中证1000 | ❌ 无 | `1.000852` | 5,319 | ✅ 同上 | 加 key + 补采 |
| 中证A500 | ❌ 无 | `1.000510` | 5,319 | ✅ 同上 | 加 key + 补采 |
| 创业板50 | ❌ 无 | `0.399673` | 3,027 | ✅ 同上 | 加 key + 补采 |
| 深证100 | ❌ 无 | `0.399330` | 5,063 | ✅ 同上 | 加 key + 补采 |
| 中小100 | ❌ 无 | `0.399005` | 5,063 | ✅ 同上 | 加 key + 补采 |
| 中证A50 | ❌ 无 | `2.930050` | 可取（实测 1 根正常） | ⚠️ `secid_for_index` 只认 `1.`/`0.`，需加 `2.` 分支 | 加 key + 适配器小改 |
| 上证指数 / 深证成指 / 创业板指 / 科创50 / 北证50 / 沪深300 | ✅ 有 | 同 `index_meta` | — | — | 直接用 |

### 2.2 港股指数（`overseas_kline` 路线）

| 参考项 | 库里 | 东财 secid | 上游日线根数 | 现有适配器 | 结论 |
|---|---|---|---|---|---|
| 恒生指数 | ✅ 有（`100.HSI`） | `100.HSI` | 8,000+ | ✅ | 直接用 |
| 恒生科技指数 | ❌ 无 | `124.HSTECH` | 2,931 | ✅ `get_overseas_kline` 任意 secid | 加 secid + 补采 |
| 国企指数 | ❌ 无 | `100.HSCEI` | 8,231 | ✅ | 加 secid + 补采 |
| 中国互联网30 | ❌ 无 | `2.930604` | 1,203 | ✅ | 加 secid + 补采 |
| 恒生医疗保健 | ❌ 无 | `124.HSHCI` | 1,798 | ✅ | 加 secid + 补采 |
| 港股创新药 | ❌ 无 | `2.931787` | 1,045 | ✅ | 加 secid + 补采 |

### 2.3 汇率 / 期货 / 黄金

| 参考项 | 库里 | 东财 secid | 上游日线根数 | 现有适配器 | 结论 |
|---|---|---|---|---|---|
| 美元指数 | ✅ 有 | `100.UDI` | — | — | 直接用 |
| COMEX黄金 | ✅ 有 | `101.GC00Y` | — | — | 直接用 |
| 美元兑离岸人民币 | ❌ 无 | `133.USDCNH` | 4,232 | ✅ | 加 secid + 补采 |
| A50期指（当月连续） | ❌ 无 | `104.CN00Y` | 4,073 | ✅ | 加 secid + 补采 |
| 富时中国A50 | ❌ 无 | `100.XIN9` | 可取 | ✅ | 加 secid + 补采 |
| 纳指期货（小型当月连续） | ❌ 无 | `103.NQ00Y` | 7,044 | ✅ | 加 secid + 补采 |
| 布伦特原油（当月连续） | ❌ 无 | `112.B00Y` | 7,116 | ✅ | 加 secid + 补采 |
| 道指期货 / 标普期货（可选） | ❌ 无 | `103.YM00Y` / `103.ES00Y` | 可取 | ✅ | 按需加 |
| 在岸人民币 `133.USDCNY` | ❌ 无 | 实测无数据 | — | ❌ | **不做**，只做离岸 |

### 2.4 海外指数

| 参考项 | 库里 | 东财 secid | 结论 |
|---|---|---|---|
| 道指 / 纳指100 / 标普500 / 日经225 / 韩国综合 / 德国DAX / 英国富时100 | ✅ 有 | 现有 10 个 secid | 直接用 |
| 台湾加权 | ❌ 无 | `100.TWII`（日线 8,451 根） | 加 secid + 补采 |
| 纳指综合（`100.IXIC`） | ❌ 无 | 实测无数据；可用 `100.NDX100` | 不做，仍用现有 `100.NDX` 并在名称写清「纳指100」 |

### 2.5 个股

✅ 已有：`kline_daily` 全市场日线 + `/market/quotes` 实时报价 + `/market/ranking` 排行 + `/market/stocks` 筛选。无需补数据源。

## 3. 日线与分时可行性

### 3.1 国内指数日线：✅ 完全可行

- 库内 6 个指数全历史已落；新增 7–8 个用现有 `SyncIndexKline` / `EastmoneyAdapter.get_index_kline_all` 即可，`secid_for_index` 已覆盖 `000xxx → 1.`、`399xxx → 0.`，只需补注册 key 和一次全量补采（每个几千根，单指数几秒）。
- 最新一根是 15:30 采集的收盘；盘中想看当日实时点位，现有 `GetIndexSnapshot` 已经有「库里没有今天就打东财 `get_index_kline`」的补实时逻辑（`search.py:210`），可以复用，但全量 20+ 个指数逐个打上游会放大限流风险，建议改成一次 `ulist.np` 批量拿现价（见 §4.2）。

### 3.2 国内指数分时：⚠️ 当天可行，历史要建表

实测东财 `klt=1`：

| 标的 | 返回根数 | 覆盖 |
|---|---|---|
| `1.000001` 上证指数 | 240 | 仅最近一个交易日（`lmt=1000` 仍只回 240 根） |
| `0.399001` 深证成指 | 240 | 仅最近一个交易日 |
| `124.HSTECH` 恒生科技 | 330 | 仅最近一个交易日 |
| `104.CN00Y` A50期指 | 750 | 仅最近一个交易日（含夜盘） |

- **当天分时（含收盘后看最后一个交易日）**：上游可取，不用落库。点击时按指数 secid 拉一次、缓存 20 秒即可。
- **最近约 21 个交易日的 5 分钟线**：`klt=5&lmt=1000` 返回 1,000 根 / 21 个交易日（实测 `1.000001`），可以作为「历史分时」的降级方案（5 分钟粒度，不是 1 分钟）。
- **更早的 1 分钟分时**：上游没有，库里 `kline_minute` 也只有个股、没有指数。要做只能新建 `index_minute`（`code / trade_date / bar_time / klt / open / high / low / close / volume / amount / source`）+ 收盘后快照任务，保留 N 天。
- **现有代码缺口**：`EastmoneyAdapter.get_minute_bars`（`eastmoney.py:592`）用 `secid_for_code(c)`，`sh` 这种 key 会被 `normalize_code` 拒绝，`000001` 会被解析成深市个股 `0.000001`（平安银行），**不能直接把指数 key 传给 `/market/minute/{code}`**。需要新增 `get_index_minute_bars(index, klt, count)`，内部走 `secid_for_index`。

### 3.3 海外指数日线：✅ 可行（库内已有两年）

- `overseas_kline` 已存 520 根左右（2024-08 起），日线图直接用；想更长可把 `SyncOverseasKline(count=520)` 调大（上游单次上限 2000，`get_overseas_kline` 允许 1..2000），不是新数据源。
- 当前读接口 `/market/overseas` 把 `count` 卡在 60（`get_overseas.py:100`），**日线图要 250 根会被截断**；新接口要放开到 520 或按 key 单独取。
- 海外指数分钟线不在本阶段需求内；上游对 `124.HSTECH` / `104.CN00Y` 也有 `klt=1`，但先不做。

### 3.4 口径坑（落地时必须一起处理）

1. **`us_date` 不是「美」日期**：港股、A50、离岸人民币都写这一列，实际是「上市地/交易所本地交易日」。文档与接口要写清，别让前端按美东时间换算。
2. **收盘判定**：`get_overseas.py:91` 的 `CLOSE_AT` 只列了 HSI/N225/KS11/GDAXI/FTSE，未列出的按美股 `(1, 05:00)` 算。新增 `124.HSTECH`、`100.HSCEI`、`124.HSHCI`、`2.930604`、`2.931787` 会**晚判 `is_final` 到次日 05:00**，必须补映射；A50/纳指期货是近 24 小时交易，`is_final` 不能按股票收盘算，建议直接标 `is_final=false` 或按结算时刻单独配置。
3. **期货「当月连续」会换月**：`104.CN00Y` / `103.NQ00Y` / `112.B00Y` 是连续合约，换月日的涨跌幅是合约价差，不是市场涨跌；接口要带 `continuous=true`，前端在换月日不要拿 `change_pct` 当行情解读。
4. **`pct_chg` 单位**：现有 `overseas_kline.change_pct` 历史导入行是百分数、实时采集行是比例（代码注释已说明），`GetOverseas` 一律用 `close/prev_close - 1` 现算规避。新增 secid 走 `SyncOverseasKline` 会写入比例，但要确认没有旧行混用。
5. **元数据三处硬编码**：`eastmoney.py:124 INDEX_SECIDS`、`sync_runner.py:68 DEFAULT_INDEXES`、`search.py:27 INDEX_LABELS`，外加 `sync_extras.py:331 OVERSEAS_SECIDS`、`board_history.py:48 OVERSEAS_LABELS`、`get_overseas.py:34 CORE_SECIDS/47 OVERSEAS_ALIASES/91 CLOSE_AT`，以及前端 `queries.ts:50 INDEX_ITEMS`。加一个指数要改 4–6 处，漏一处就出现「列表有、详情没有」或「采集了、接口读不到」。落地前先把它们收敛成一份目录（见 §4.1），否则这次扩到 20+ 个一定漂移。

## 4. 接口设计建议

### 4.1 先收敛元数据（无迁移的 v1）

新增 `backend/app/marketdata/application/index_catalog.py`，用一张常量表描述「展示目录」：

```python
@dataclass(frozen=True)
class IndexDef:
    key: str            # 对外 key：sh / sh50 / 100.HSI / 104.CN00Y
    name: str           # 展示名：上证指数 / 上证50 / 恒生指数 / A50期指
    secid: str          # 东财 secid
    market: str         # cn / hk / us / futures / fx
    groups: tuple[str, ...]  # ("cn",) / ("hk", "global") / ("futures_fx",)
    chart: str          # minute（国内指数）/ daily（外盘、期货、汇率）
    series: str         # index_kline（1./0./2. 的国内指数）/ overseas_kline
    sort: int
```

- `INDEX_SECIDS` / `DEFAULT_INDEXES` / `INDEX_LABELS` / `OVERSEAS_SECIDS` / `OVERSEAS_LABELS` / `CORE_SECIDS` 全部从这张表派生（或保留旧名做别名），加一个指数只改一处。
- 与 `index_meta` 的关系：v1 仍以 `index_catalog` 为准，`index_meta` 只作为 `index_kline` 的名称补充；v2 如果要管理员在后台加指数，再把目录落成 `index_catalog` 表（加迁移，不改现有表结构）。
- 同一标的多分区：恒生指数同时出现在「港股」和「海外」，用 `groups` 多值解决，不要复制两条采集。

### 4.2 端口一：全部指数列表（分区）

`GET /api/v1/market/indexes?group=all|cn|hk|global|futures_fx`

- `group` 缺省 `all`；**盘中实时自动叠加**（不加 `live` 查询参数）：want-list = 该行未定格（`final=false`）/ 本地缺数 / 「下一交易会话存在、日期 ≤ 今天且尚未收盘」；命中时国内指数用一次 `ulist.np` 批量补当日现价（不要 N 次 kline），结果缓存 10s。周五收盘后 / 周末 / 节假日 want 为空，一次上游都不打；上游失败 warning 回落日线，不 500。判定必须基于「下一个交易会话是否正在进行」，**不能用「全 final 就整组跳过」**——上周五的行在周一盘中仍 `final=true`。
- 返回：

```json
{
  "code": 0, "message": "ok",
  "data": {
    "fact": {
      "trade_date": "2026-11-30",
      "session": "trading",
      "groups": [
        {
          "group": "cn", "label": "中国指数",
          "items": [
            {
              "key": "sh", "name": "上证指数", "secid": "1.000001",
              "market": "cn", "chart": "minute",
              "price": 3606.49, "change": 129.61, "change_pct": 0.0373,
              "as_of": "2026-11-27", "source": "index_kline",
              "stale": false, "available": true
            }
          ]
        }
      ]
    },
    "gap": null,
    "evidence": "index_kline / overseas_kline 各取最新 2 根；盘中 want-list 命中时国内指数补东财 ulist",
    "as_of": "2026-11-30T09:35:00+08:00"
  }
}
```

- 实现：国内用一条窗口查询（`row_number() over (partition by code order by trade_date desc) <= 2`）取全部 key 的最新两根；外盘同样一条查 `overseas_kline`。**不要按 key 循环查库**，20+ 个 key 会变成 20+ 次往返。
- 缺数据的 item 仍返回，`price=null / available=false`，原因进 `gap`（沿用「缺数据不当 0」）。
- 这条接口同时服务「大盘 + 外盘合成一张卡片」：卡片只取 `groups` 里 `cn_broad` + `global` 两组的前 N 项，不需要再调第二个接口。

### 4.3 端口二：单个指数日线（国内 + 外盘统一）

`GET /api/v1/market/index/{key}/kline?count=250`

- 复用现有 `/market/index/{index}/kline` 路由，扩展 `key` 解析：
  - 国内 key（`sh` / `sh50` / `zz500` …）→ `index_kline`；
  - 外盘 secid（`100.HSI` / `124.HSTECH` / `104.CN00Y` …）→ `overseas_kline`；
  - 未知 key → 200 + `gap`，不 500。
- 只读库，不现场打上游（与 `/market/overseas` 同一原则：读接口不做采集）。
- 返回：

```json
{"data": {"fact": {
  "key": "100.HSI", "name": "恒生指数", "market": "hk", "chart": "daily",
  "bars": [{"trade_date": "2026-11-27", "open": 22263.70, "high": 22781.03,
            "low": 22263.70, "close": 22694.77, "change_pct": 0.0211,
            "volume": 16611586816, "amount": 257140490240}],
  "source": "overseas_kline", "synced_at": "2026-11-27T16:20:00+08:00"
}, "gap": null, "evidence": "overseas_kline（东财日线，16:20 同步）", "as_of": "..."}}
```

- `count` 国内上限 2000（沿用现有），外盘上限 520（`SyncOverseasKline` 的存量）；要更长先调大同步窗口。
- 1 周 / 1 月周期 v1 不做，前端在日线序列上本地聚合即可（避免两套口径）。

### 4.4 端口三：单个指数分时（国内）

`GET /api/v1/market/index/{key}/minute?trade_date=&granularity=1|5`

- 仅国内指数（`chart=minute`）。外盘 key 返回 200 + `bars=[]` + `gap="外盘只提供日线"`，不 500。
- `granularity=1`：东财 `klt=1`，只支持**最近一个交易日**；`trade_date` 不是该日时返回 gap（上游没有更早的 1 分钟）。
- `granularity=5`：东财 `klt=5&lmt=1000`，支持最近约 21 个交易日，作为历史分时的降级。
- 返回 `fact={key,name,trade_date,bars:[{time,price,avg_price,volume,amount}],prev_close,baseline:"prev_close"|"open",is_final,source:"eastmoney"}`；`time` 用北京时间 `HH:MM`。
- 适配器新增 `get_index_minute_bars(index, *, klt=1, count=240)`，内部 `secid_for_index`，复用现有 `_minute_gate` 并发闸；**不要改 `get_minute_bars` 的签名**，个股分时还在用 `secid_for_code`。
- 缓存 20 秒；同一时刻多个前端点同一指数只打一次上游。

### 4.5 兼容性

- 旧接口全部保留：`/market/index-snapshot`（6+10，前端顶栏/首页还在用）、`/market/overseas`（MCP `overseas_get` 契约）、`/market/index/{index}/kline`（旧 key 继续可用）、`/market/minute/{code}`（个股）。
- 新接口只增加，不改旧返回结构；等前端切完再考虑把 `/index-snapshot` 标 deprecated。
- MCP 工具本阶段不新增；如果后续要暴露给 agent，`indexes_get` / `index_chart_get` 按 `docs/mcp-tools.md` 的 `{fact,gap,evidence,as_of}` 口径补，不要复用 REST 裸结构。

## 5. 落地路径与工作量粗估

| 切片 | 内容 | 估时 |
|---|---|---|
| A0 元数据收敛 | `index_catalog.py` + 旧常量派生 + 单测防漂移 | 0.5–1 人天 |
| A1 国内指数扩展 | 加 7–8 个 key（`index_meta` 种子/迁移 + `DEFAULT_INDEXES`）+ 一次性补采 | 0.5 人天 |
| A2 外盘/港股/期货扩展 | 加 10–14 个 secid + `CLOSE_AT` 语义 + 别名 + 补采 520 根 | 1 人天 |
| A3 三个读接口 | `/indexes`、扩展 `/kline`、新增 `/minute` + 假表/真库用例 | 1 人天 |
| A4 前端（后续 codex） | 全部行情页分区 + 卡片合并 + 点击图表 | 2–3 人天 |
| B1 历史指数分时（可选） | `index_minute` 表 + 15:05 快照 + 保留策略 | 1.5–2 人天 |
| B2 目录落库（可选） | `index_catalog` 表 + 管理后台维护 | 1 人天 |

**新增外部数据源：0 人天**——所有品类都能从东财现有接口取到。只有在要求「东财挂了要有第二源」时才需要新适配器（腾讯/新浪指数接口），按「适配器 + 入库 + 口径对拍」估 2–3 人天。

## 6. 结论：不新增外部数据源，能做到哪一步

**能做的：**

- 参考图全部品类的**列表与最新价**：国内 13 个左右指数 + 港股 6 个 + 海外 9 个 + 汇率/期货/黄金 7 个，全部走现有东财接口，落 `index_kline` / `overseas_kline`。
- 国内指数**日线全历史**（上证 8,000+ 根，其余 1,000–5,000 根）。
- 海外/港股/期货/汇率**日线约 2 年**（520 根，可调大到 2000）。
- 国内指数**当天分时**（1 分钟，含收盘后看最后一个交易日）。
- 国内指数**最近约 21 个交易日的 5 分钟线**（降级历史分时）。
- 个股行情：现有全市场日线 + 实时报价 + 排行。

**做不到（不新增采集/存储）：**

- 更早的**指数 1 分钟分时**（上游只回最近一个交易日，库里没有 `index_minute`）。
- **海外指数分时**（本阶段不做；上游部分标的能取，但没落库，读接口不应现场打上游）。
- **期货连续合约的「真实」历史涨跌**（换月跳空，只能展示连续合约本身）。
- 海外日线超过 520 根（不是不能，是要改同步窗口并补一次历史）。

**边界提醒：** 本阶段只写文档与接口方案，没有改任何产品代码、没有写库、没有补跑采集；上面所有「可取」都是只读实测东财公开接口的单次请求结果，未做 20+ 标的 × 520 根的压测，落地时要关注东财限流（现有 `_minute_gate` 只罩分钟线，日线同步是串行 for 循环）。
