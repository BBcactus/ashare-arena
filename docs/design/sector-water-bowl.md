---
title: 板块水位「碗模型」调研与设计
aliases: [板块水位碗模型, sector-water-bowl, 碗模型, 自身水位, 板块资金水位基线]
status: draft
updated: 2026-12-10
tags: [doc/design, domain/marketdata, domain/analysis]
code_anchor: [docs/glossary.md, docs/data-model.md, backend/app/marketdata/application/board_history.py, backend/app/marketdata/application/sector_flow_local.py, backend/app/marketdata/infrastructure/models.py, backend/app/marketdata/infrastructure/sync_repository.py, backend/app/analysis/infrastructure/screen_repository.py, backend/scripts/spike_sector_water_bowl.py]
---

# 板块水位「碗模型」调研与设计

> 输入：任务「调研+设计：板块水位碗模型优化」。owner 原意：缩量行情里资金不会流到每个板块，把板块当**大小不同的碗**，小碗稍微流入比平时多的资金就容易涨停；要一个「0 水位」基线（30/60/220 日窗口），看**板块自身资金相对自身历史**的变化，而不是现在偏横向热度的 share。
> 本文只做**现状盘点 + 指标形式化 + 历史数据验证 + 落地分片**：不写生产代码、不改 `share/crowd/rank_pct` 现有口径、不动采集、不改 MCP 返回结构。
> 基线：`BBcactus/ratfish`（`develop` 同源）@ `837a4262`。术语沿用 [glossary](../glossary.md)、[data-model](../data-model.md) §板块、[architecture](../architecture.md)。

## 0. 结论先行

1. **现有「板块水位」其实是横截面热度，不是「自身水位」**。`share` = 板块成交额 / 同 kind 全市场成交额；`rank_pct` 是**当日 share 的横截面名次**（`sync_repository.py:3099-3101`），不是 glossary 与 MCP 文案说的「自身 60 日分位」；`crowd` 才是唯一的自身历史比（share / 前 5 日均值）。`share_delta` 从未实现。
2. **`sector_daily` 的 `rank_pct / crowd / share_delta / main_net / zt_count` 五列从来没写过值**（全表 0 行非空，见 §2），全部是读侧现算或根本不存在。`upsert_sector_daily`（`sync_repository.py:426-494`）只写 share/amount/up_count/down_count。
3. **「资金」用 f62 绝对净额这条路线，数据不支持**：`main_net` 只存在 `sector_flow_daily`（144–150 天），换算成「净流入 / 自身 N 日均成交额」后，对次日板块涨跌 IC ≈ 0（工业 −0.004~+0.006，t<0.5），对次日板块涨停率 IC 0.03 上下且分层后在小碗为负。**真实主力的口径红利，在板块级这个粒度上被成分与口径差异吃掉了。**
4. **owner 最担心的分母污染被数据证实且很严重**：`share` 与「自身 f62 绝对净额比」的横截面秩相关只有 **0.007（缩量日）/ 0.047（放量日）**；`crowd5` 也只有 0.198/0.253。也就是说 share 上升大概率不是自己流入变多，而是全市场缩量时自己缩得少。**所以「share 型指标」不能叫「板块自身资金水位」，只能叫「成交额份额的自身热度」。**
5. **唯一有稳定增量的是「自身成交额份额基线比」**：`share_ratio_30 = share / 前 30 个交易日 share 均值`。工业板块对**次日板块内涨停率** IC **0.0550（t 9.6，90% 交易日为正）**，高于现有 `crowd5` 的 0.0359（t 5.7，80%）；按碗容量分层后 60 日基线比在**每一档**都为正且在大碗最强（0.0804, t 9.2, 正 96%）。**概念板块上无效**（IC 0.0093, t 1.61）。
6. **它不是买入信号**：对次日板块涨跌，`share_ratio_30` IC **−0.0512（t −3.30）**，控制当日涨幅后 −0.0453（t −3.34）。水位抬升的板块次日偏弱（均值回归），适合做「热度/拥挤」判断与选出「有涨停土壤的板块再落到个股形态」，不适合直接追板块。
7. **「小碗更容易涨停」的交互假设不成立**：同日横截面 `ret_next ~ z(flow_ratio_60) + z(log 碗容量) + 交互`，交互项系数 −0.00012（t −0.49），两段样本方向都不显著；小碗里 `flow_ratio` 对涨停率 IC 还是负的（−0.015）。**不要把「小碗加权」写进公式。**
8. **归一化选「均值比」而不是 z-score**：`amount_z_60` 对涨停率 IC 工业 −0.0152、概念 **−0.0523（t −5.03）**，`share_z_30` 概念 −0.0286，方向与直觉相反（碗越大 std 越大，z 值反而偏向小碗，而小碗的常态波动本来就大）。**0 水位用「比值 = 1.0」表达「回到自身常态」。**
9. **建议的落地形态是「加一个读侧现算字段」，不是改 share**：`share_ratio_30`（可选 `_60`）与现有 `crowd` 并列暴露；**不加列、不回填**（理由见 §5.2）。220 日窗口现在**数据不够**（`sector_daily` 仅 154 天），留配置位、不启用。
10. **结论诚实版：碗模型（绝对资金 + 小碗加权）收益有限；现有指标加一个「30/60 日自身基线比」就够，且只在行业板块上可信。** 先修四处口径债（§2.4），再决定是否值得把基线比接进选股 DSL。

---

## 1. 现状盘点（全链路）

### 1.1 写入侧

| 环节 | 位置 | 事实 |
|---|---|---|
| 收盘定格 | `backend/app/marketdata/infrastructure/sync_repository.py:426-494` `upsert_sector_daily` | `total = Σ amount`（同 kind 当日全板块），`share = amount/total`（quantize 0.0001）；**只写** `board_name/amount/share/up_count/down_count/source/ingested_at`，`rank_pct/crowd/share_delta` 传 `None` |
| 冲突更新 | 同文件 `:478-481` | on conflict 只更新上面那几列，历史列不会被"补算" |
| 资金流 | `backend/app/marketdata/infrastructure/models.py:359-380` `SectorFlowDaily` | `main_net/main_pct/small/mid/big/super_net/close/change_pct`，来自 fflow/daykline，**可回溯 144–150 天**；`sector_daily.main_net` 从未被它填充 |
| 盘中快照 | `models.py:470-504` `SectorFlowTick` | 逐只 5 分钟快照（`f62/f6/f3/f2`），**只留 5 天**（2026-12-04..12-10） |
| 本地成分成交额 | `models.py:431-447` `SectorDailyLocal` | 按 PIT 成分聚合的板块成交额，**仅 3 天**（12-03/12-04/12-07） |

### 1.2 读侧（三个入口、四套现算）

| 消费者 | 位置 | share | crowd | rank_pct | 窗口/口径 |
|---|---|---|---|---|---|
| MCP `sector_water` / REST `/market/sector-water` | `backend/app/marketdata/application/board_history.py:209-313` `GetSectorWater` | 收盘读 `sector_daily.share`；盘中按 `sector_flow_tick` 现算 | 盘中 `live_sector_water`：share / 前 5 日均值 | — | 盘中窗口 `WATER_HISTORY_DAYS=5`（`sector_flow_local.py:118`），前 5 日**不含**当天 |
| 板块榜 | `sync_repository.py:3351-3411` `sector_water`（被 `board_history._closing` 调） | 读库 | share / 前 5 日均值 | — | 取最近 6 个交易日 |
| 板块榜（完整） | `sync_repository.py:2993-3103` `sector_board_rows` | 读库 | share / 前 5 日均值 | `round(1 - index/(total-1), 4)` 按 share 降序 | **rank_pct 是横截面名次**；zt_count 走 `sector_limit_up_counts`（当前成分 ∩ zt_pool，非 PIT） |
| 选股板块维度 | `backend/app/analysis/infrastructure/screen_repository.py:702-768` `_sector_board_metrics` + `:770-818` `_fill_crowd_from_share` | 读库 | share / **含当天**最近 5 日均值（要求恰好 5 天且 `dates[0]==trade_date`） | — | 与上面三处**窗口不同**（含当天 vs 不含当天） |

盘中现算在 `backend/app/marketdata/application/sector_flow_local.py:1015-1110` `live_sector_water`：share = 板块成交额 / 同 kind 全部板块成交额之和（动态概念板块**只进分母**、自身给 gap）；crowd = share / 最近 5 个**已收盘**交易日 `sector_daily.share` 均值；不足 5 日返回 `None` + `sector_water.history_short` gap。

### 1.3 消费面

- MCP `sector_water_get`（`backend/app/agent/api/mcp_server.py:1577-1598`）：描述写「今日成交额占比、**60 日分位** rankPct、拥挤度、占比变化」——三处与实现不符（见 §2.4）。
- REST `GET /api/v1/market/sector-water`、`GET /api/v1/market/sector-board`（`backend/app/marketdata/api/routes.py:636-639`、`:424`）。
- 选股字段 `sector_crowd`（`backend/app/analysis/domain/indicators.py:309`，别名 `sector_agg` / `sector.crowd`）。
- 前端 `frontend/src/components/market/sector-water-card.tsx`（crowd>1.1 高亮）、`sector-rank-list.tsx`（`crowd.toFixed(2)`）、`frontend/src/lib/types.ts:1035-1050`（注释 share 0..1、rank_pct「占比分位」）。

### 1.4 已知欠账（实测核实）

1. **死列**：`sector_daily` 四个 kind 合计 174,873 行，`rank_pct / crowd / share_delta / main_net / zt_count` 非空行数**均为 0**；`share`、`amount` 基本全非空；`up_count/down_count` 只有 2026-11-23 起有值。
2. **crowd 三套实现、两种窗口**：不含当天（MCP/板块榜）vs 含当天（选股）；满 5 天才给值 vs 前 5 日即可。同一板块同一天，选股看到的 crowd 与板块榜可能不同。
3. **rank_pct 语义漂移**：glossary:45 与 MCP 文案说「自身 60 日分位」，代码是「当日 share 横截面名次」。agent 会按文案理解成时间序列分位——这是正在生效的误导。
4. **`share_delta` 零实现**，但 glossary/MCP/前端类型都列了它。
5. **盘中与选股是否同口径**：share 的定义一致（板块额 / 同 kind 总额），但**数据源不同**（tick 现算 vs sector_daily 定格）、**crowd 窗口不同**（不含当天 vs 含当天）、**动态板块处理不同**（盘中只进分母；收盘落库的 `sector_daily` 只含有快照的板块）。

---

## 2. 数据可得性（只读实测，库 `ashare_arena_uuid_v1`）

| 表 | 行数 | 覆盖天数 | 区间 | 备注 |
|---|---|---|---|---|
| `sector_daily` industry | 76,384 | **154** | 2026-04-27..12-10 | 每日固定 **496** 个板块 |
| `sector_daily` concept | 77,254 | **160** | 2026-04-17..12-10 | 早期 6 天只有 1 行；近期每日 ~486 |
| `sector_daily` sw1/sw2 | 4,247 / 16,988 | 137 | 止于 2026-11-19 | 已停更 |
| `sector_flow_daily` | 144,388 | 150 | 2026-05-06..12-10 | industry 144 天、concept 150 天；`main_net` 全非空 |
| `sector_flow_tick` | 3,369,237 | **5** | 2026-12-04..12-10 | 盘中水位唯一源，不可回溯 |
| `sector_daily_local` | 3,179 | 3 | 2026-12-03..12-07 | PIT 成分聚合，不足做统计 |
| `sector_member_snapshot` | 301,002 | 3 | 2026-12-03/04/07 | 1,058–1,063 boards |
| `stock_flow` | 118,829 | 35 | 2026-10-19..12-10 | 个股 f62，仅 35 天 |
| `zt_pool` | 2,963 | 40 | 2026-10-16..12-10 | 每日 23–420 家（11-27 极端 420） |
| `kline_daily` | 18,460,398 | 8,845 | 1990-12-19..12-10 | — |

**推论**：30/60 日窗口可做，**120 日只有 10 个可用涨停标签日，220 日完全不可做**（sector_daily 154 天，sector_flow_daily 150 天）。想要 220 日必须先回补 `sector_daily`（采集侧改动，本设计不做）。

**涨停→板块映射**：`zt_pool.sector` 是东财行业名且被截断成 4 字（「汽车零部」「计算机设」），25.5% 与 `sector_meta.board_name` 精确匹配失败；前缀匹配覆盖 100% 但 30 处歧义（半导体→半导体/设备/材料）。因此验证统一走 **`zt_pool.code → 当前 sector_member`**（8,887 行只有 1 行映射不到），与生产 `sector_limit_up_counts`（`sync_repository.py:3105-3114`，当前成分、非 PIT）**同口径**。代价：概念板块一只涨停股会被计入 20–45 个板块。

---

## 3. 「碗模型」形式化

owner 的一句话拆成四个必须定的东西：

```
碗容量 bowl(board)      = 该板块「平时」的成交额规模          → 前 60 日均 amount
水位 water(board, t)    = 今天碗里的水 / 碗平时的水            → 比值，1.0 为常态
0 水位                   = water = 1.0（回到自身常态）
碗壁（可选）             = 平时水量的波动幅度                 → 前 N 日 std，仅做展示/分层，不进公式
```

### 3.1 决策一：「资金」用什么度量 → 用 `share_ratio`，不用 f62 绝对净额

| 候选 | 定义 | 次日涨停率 IC（行业 / 概念） | 次日涨跌 IC（行业） | 判定 |
|---|---|---|---|---|
| **A. share 自身比** `share_ratio_30` | share / 前 30 日 share 均值 | **0.0550 / 0.0093** | −0.0512（t −3.3） | 行业可用作热度，概念无效 |
| B. f62 绝对净额比 `flow_ratio_60` | main_net / 前 60 日均 amount | 0.0315 / 0.0055 | −0.0044（t −0.3） | 无稳定增量 |
| B′. f62 / 自身净额规模 `flow_absratio_60` | main_net / 前 60 日均 \|main_net\| | −0.0000 / −0.0199 | −0.0085 | 无 |
| C. share 绝对值（现状） | share | 0.3018 / 0.1930 | −0.0161 | **那是盘子大小**（`member_cnt` IC 0.34/0.24、`bowl_60` 0.29/0.21），不是热度 |
| 现状 crowd5 | share / 前 5 日均值 | 0.0359 / 0.0176 | −0.0125 | 弱，窗口太短 |

**为什么不是 f62（owner 倾向的绝对资金）**：
1. **板块级 f62 是"成分聚合"，与"这只票的主力"不是一回事**。成分漂移、大单阈值、拆单都会让板块净额在「流入」与「流出」之间跳，`flow_ratio` 对次日涨停率只有 0.03（t 4.6），分层后小碗为负。
2. **历史只有 144–150 天**，且 `sector_flow_tick` 只有 5 天——盘中无法用同一口径回溯自身历史。
3. **口径污染比 share 更隐蔽**：`sector_daily.amount` 与 `sector_flow_daily.main_net` 来自不同端点（clist vs fflow），分母不是同一时点；把「净额 / 成交额」相除，是拿两个口径相除。
4. **share 型的自身比已经能拿到同样的信息量**（0.055 > 0.032），且数据可回溯 154 天、与现有链路同源。

**但必须把话说清**：`share_ratio` **不是**「自身资金流入」。数据：`share ~ flow_ratio_60` 横截面秩相关 **0.007（缩量日）/ 0.047（放量日）**，`crowd5 ~ flow_ratio_60` 0.198/0.253。缩量日 share 上升几乎与自己的绝对净流入无关——owner 担心的分母污染**是真的**，而且比预想更彻底。所以：
- 命名/文案禁止写「板块资金流入水位」，只能写「**成交额份额的自身水位**」；
- 真·资金口径（f62）只能作为**说明性 gap**，不能作为水位基线。

### 3.2 决策二：碗大小怎么归一化 → 均值比，不用 z-score、不用分位

| 归一化 | 次日涨停率 IC（行业 / 概念） | 问题 |
|---|---|---|
| **均值比** `x / mean_prevN` | 0.0550 / 0.0093（N=30） | 选出 |
| z-score `(x−mean)/std` | share_z_30 **−0.0286（概念）**；amount_z_60 −0.0152 / **−0.0523（t −5.03）** | 方向反了：std 随碗容量增大，z 系统性偏向小碗，而小碗常态化波动大 |
| 分位（自身 N 日 rank） | 与均值比在秩 IC 上等价（单调变换） | 220 日分位不可得；可解释性差 |

**理由**：z-score 假设「波动幅度」是可比的尺子，但板块的 std 与规模强相关（大碗绝对波动大），除以 std 等于给大碗惩罚、给小碗奖励——这与「哪天比平时热」不是同一个问题。均值比只问「比自己的常态多多少」，不改变量级语义，也便于显示成 1.0 基线。

### 3.3 决策三：「0 水位」语义 → 比值 1.0

- **推荐**：`water = share / mean_prev30(share)`，**1.0 = 自身常态**；显示分级 `<0.8 枯水 / 0.8–1.2 常态 / 1.2–2 抬升 / >2 异动`（分界来自实测分位，代码里做成常量）。
- 不用 z 的 0：z=0 是「等于均值」，与 1.0 同义但丢量级；且 z-score 本身已被否。
- 不用分位 0.5：分位把「抬升 1.2 倍」与「抬升 3 倍」压成同一档，而实测涨停率随比值单调上升（十分位 top 0.0707 vs bottom 0.0111，6.4 倍）。

### 3.4 决策四：多窗口 30/60/220 各表达什么

| 窗口 | 语义 | 实测 | 建议 |
|---|---|---|---|
| 30 | **短期常态**（约 6 周），回答「这一波比最近一个月热多少」 | 行业涨停率 IC 最高（0.0550）；收益 IC −0.0512 | **主字段** `share_ratio_30` |
| 60 | **中期常态**（约 1 季度），更稳，分档内更强 | 行业 0.0493；大碗分层内 0.0804（t 9.2，96% 正） | 次字段 `share_ratio_60`，与 30 一起出，让 agent 自己比 |
| 120 | 半年 | 仅 10 个标签日，IC 0.037（t 3.2）不可信 | 只做研究，不暴露 |
| 220 | **年度水位**（跨风格切换） | **数据不足**（sector_daily 154 天） | 配置位预留 `baseline_days`，**不启用**；等回补或积累后重估 |

窗口做成配置项：`sector_water.baseline_days = 30`（可 60），`sector_water.baseline_long_days = 60`；不硬编码在 SQL 里，避免下一次改口径又要发版。默认只算 30/60 两个窗口（一条 SQL 两个 `FILTER`），成本可忽略。

### 3.5 决策五：碗容量怎么定义、用来干什么

`bowl_60 = 前 60 日均 amount`（与基线窗口解耦，避免"用 30 日基线又用 30 日碗"的循环）。用途仅两种：
1. **分层展示**：板块榜加「碗型」标签（小/中/大按当日横截面三分位），帮 agent 理解「这个板块本来多大」；
2. **门槛**：小碗（如 < 20 亿/日）的指标噪声更大，给 gap 标记。

**不写进公式**：交互项实测不显著（§4.7），「小碗加权」没有数据支撑。

---

## 4. 数据验证（spike）

脚本：`backend/scripts/spike_sector_water_bowl.py`（一次性、只读 asyncpg、不进业务模块）。两个子命令：`inventory`、`predict --kind industry|concept`。复现：

```bash
cd backend
PYTHONIOENCODING=utf-8 python -m scripts.spike_sector_water_bowl predict --kind industry
PYTHONIOENCODING=utf-8 python -m scripts.spike_sector_water_bowl predict --kind concept
```

- 数据：`sector_daily`(share/amount/up/down) ⨝ `sector_flow_daily`(main_net/change_pct)，按 `(board_code, trade_date)` inner join；涨停标签 `zt_pool.code → 当前 sector_member`（非 PIT，与生产同口径）。
- 指标：一律只用 **t 及之前**（基线窗口 `shift(1)` 再 rolling），不偷看当天之后的任何数据。
- 标签：`zt_next`（次日板块内涨停数，早于 2026-10-16 保持空不填 0）、`zt_rate_next = zt_next / member_cnt`（去掉盘子大小）、`zt_surprise_next = zt_next / (该板块前 10 个有数据日均值 + 0.5)`、`ret_next`（次日板块 change_pct）。
- 评估：逐日横截面 Spearman IC（`rank().corr(rank())`，环境无 scipy）；mean_ic / ic_ir / t / 为正天数比例；十分位 lift；缩量日（全市场成交额环比 <0）与放量日切分；按碗容量三分档；同日 OLS 交互。

### 4.1 样本

```
kind=industry rows=71424 boards=496 days=144 range=2026-05-14..2026-12-10
次日标签覆盖：zt_next 非空 19840，ret_next 非空 70928；含 zt 的日期 40

kind=concept  rows=85050 boards=567 days=150 range=2026-05-06..2026-12-10
次日标签覆盖：zt_next 非空 21106，ret_next 非空 72453；含 zt 的日期 40
```

### 4.2 对次日涨停率（`zt_rate_next`，已除以成分数）——主表

**行业（上涨停率是"次日该板块内涨停股占比"）**

```
       indicator        label  days  mean_ic  ic_std   icir     t  pos%
           share zt_rate_next    40   0.3018  0.0499  6.049 38.26 100.0   ← 盘子大小
          crowd5 zt_rate_next    40   0.0359  0.0397  0.903  5.71  80.0   ← 现状
     rank_pct_cs zt_rate_next    40   0.3018  0.0499  6.049 38.26 100.0
 amount_ratio_20 zt_rate_next    26   0.0501  0.0372  1.347  6.87  88.5
 amount_ratio_60 zt_rate_next    26   0.0329  0.0368  0.893  4.55  80.8
     amount_z_60 zt_rate_next    26  -0.0152  0.0537 -0.284 -1.45  38.5   ← z-score 否
  share_ratio_30 zt_rate_next    40   0.0550  0.0362  1.519  9.61  90.0   ← 最优
  share_ratio_60 zt_rate_next    40   0.0488  0.0355  1.374  8.69  92.5
      share_z_30 zt_rate_next    40   0.0323  0.0415  0.778  4.92  80.0
      share_z_60 zt_rate_next    40   0.0310  0.0367  0.845  5.34  77.5
   flow_ratio_20 zt_rate_next    27   0.0331  0.0364  0.907  4.72  70.4
   flow_ratio_30 zt_rate_next    27   0.0314  0.0359  0.876  4.55  70.4
   flow_ratio_60 zt_rate_next    27   0.0315  0.0351  0.898  4.67  74.1
  flow_ratio_120 zt_rate_next    10   0.0375  0.0367  1.022  3.23  70.0
       flow_z_30 zt_rate_next    40   0.0150  0.0761  0.197  1.25  55.0
       flow_z_60 zt_rate_next    40   0.0182  0.0781  0.233  1.48  55.0
flow_absratio_30 zt_rate_next    40  -0.0009  0.0692 -0.012 -0.08  47.5
flow_absratio_60 zt_rate_next    40   0.0001  0.0698  0.002  0.01  47.5
         bowl_60 zt_rate_next    27   0.2828  0.0506  5.588 29.04 100.0
      member_cnt zt_rate_next    40   0.3395  0.0532  6.383 40.37 100.0
          zt_cnt zt_rate_next    39   0.5804  0.0990  5.862 36.61 100.0   ← 持续性最强
```

**概念（同样的表，只摘关键行）**

```
           share zt_rate_next    40   0.1930  0.0380  5.083 32.15 100.0
          crowd5 zt_rate_next    40   0.0176  0.0383  0.460  2.91  65.0
     amount_z_60 zt_rate_next    26  -0.0523  0.0530 -0.987 -5.03  15.4
  share_ratio_30 zt_rate_next    40   0.0093  0.0368  0.254  1.61  60.0
  share_ratio_60 zt_rate_next    40   0.0052  0.0302  0.171  1.08  62.5
      share_z_30 zt_rate_next    40  -0.0286  0.0714 -0.400 -2.53  25.0
      share_z_60 zt_rate_next    40  -0.0319  0.0661 -0.483 -3.05  25.0
   flow_ratio_20 zt_rate_next    27   0.0028  0.0400  0.069  0.36  51.9
   flow_ratio_60 zt_rate_next    27   0.0048  0.0417  0.115  0.60  48.1
      member_cnt zt_rate_next    40   0.2315  0.0380  6.094 38.54 100.0
         zt_cnt zt_rate_next    39   0.5784  0.0900  6.423 40.11 100.0
```

十分位（行业，`share_ratio_30` → 涨停率）：top10 **0.0009** vs bottom10 **0.0004**（2.3 倍），spread 正值天数 72.5%；正确读法是「相对提升小但稳定」，不是「翻倍」。

### 4.3 对次日板块涨跌（`ret_next`）

```
           share ret_next   143  -0.0161  0.2563 -0.063 -0.75  46.9
          crowd5 ret_next   138  -0.0125  0.1533 -0.082 -0.96  43.5
  share_ratio_30 ret_next   113  -0.0512  0.1650 -0.310 -3.30  38.1   ← 反向
  share_ratio_60 ret_next    83  -0.0482  0.1410 -0.342 -3.12  38.6
      share_z_30 ret_next   113  -0.0495  0.1775 -0.279 -2.96  39.8
   flow_ratio_20 ret_next   110   0.0049  0.1403  0.035  0.37  44.5
   flow_ratio_60 ret_next    70  -0.0044  0.1263 -0.035 -0.29  40.0
       flow_z_60 ret_next    83  -0.0043  0.1490 -0.029 -0.26  45.8
          zt_cnt ret_next    39   0.0123  0.0811  0.152  0.95  51.3
```

控制当日涨幅后仍为负：`share_ratio_30` **−0.0453（t −3.34）**；`flow_ratio_60` −0.0065（t −0.61）。
概念：`share_ratio_30` −0.0389（t −1.98）；`flow_ratio_60` −0.0154（t −0.60）。

**结论**：水位抬升 ≠ 次日更强，反而是均值回归。**别把碗模型做成择时/追涨信号**；它回答的是「这个板块现在有没有涨停土壤（热度）」。

### 4.4 缩量 / 放量切分（分母污染）

```
== 缩量日 IC（ret_next） ==
         share ret_next    81   0.0273  0.2462  0.111  1.00  54.3
        crowd5 ret_next    78  -0.0040  0.1576 -0.025 -0.22  47.4
share_ratio_60 ret_next    47  -0.0652  0.1392 -0.468 -3.21  34.0
 flow_ratio_60 ret_next    39   0.0089  0.1251  0.071  0.44  46.2

== 放量日 IC（同组指标） ==
         share ret_next    61  -0.0735  0.2602 -0.282 -2.21  37.7
share_ratio_60 ret_next    36  -0.0262  0.1402 -0.187 -1.12  44.4
 flow_ratio_60 ret_next    31  -0.0212  0.1258 -0.168 -0.94  32.3

== 缩量日 IC（zt_rate_next） ==
        share zt_rate_next    23   0.3067  0.0538 5.699 27.33 100.0
       crowd5 zt_rate_next    23   0.0368  0.0449 0.820  3.93  73.9
flow_ratio_60 zt_rate_next    15   0.0281  0.0328 0.857  3.32  73.3

== 放量日 IC（zt_rate_next） ==
        share zt_rate_next    17   0.3031  0.0467 6.491 26.76 100.0
       crowd5 zt_rate_next    17   0.0357  0.0321 1.115  4.60  88.2
flow_ratio_60 zt_rate_next    12   0.0357  0.0381  0.937  3.25  83.3

== share 类指标 vs 绝对资金流（横截面秩相关，按日平均） ==
缩量日 share~flow_ratio_60 均值 0.007  crowd5~flow_ratio_60 均值 0.198  share_ratio_60~flow_ratio_60 均值 0.065（39 天）
放量日 share~flow_ratio_60 均值 0.047  crowd5~flow_ratio_60 均值 0.253  share_ratio_60~flow_ratio_60 均值 0.095（31 天）
```

`share` 与「自身绝对净流入」在缩量日几乎不相关（0.007）——**owner 的分母污染担忧成立**，而且是结构性的：share 度量的是自己相对别人缩得少，不是自己流得多。

### 4.5 小碗假设（按 `bowl_60` 三分档）

**行业**

```
== 小碗（zt_rate_next） ==
  小碗  flow_ratio_20 zt_rate_next     7  -0.0151  0.0711 -0.212 -0.56  42.9
  小碗  flow_ratio_60 zt_rate_next     7  -0.0165  0.0715 -0.230 -0.61  42.9
  小碗 share_ratio_30 zt_rate_next     7   0.0644  0.0421  1.530  4.05  85.7
  小碗 share_ratio_60 zt_rate_next     7   0.0625  0.0444  1.407  3.72  85.7

== 中碗（zt_rate_next） ==
  中碗 share_ratio_30 zt_rate_next    26   0.0458  0.0537  0.852  4.34  80.8
  中碗 share_ratio_60 zt_rate_next    26   0.0544  0.0464  1.170  5.97  88.5

== 大碗（zt_rate_next） ==
  大碗 flow_ratio_20 zt_rate_next    27   0.0424  0.0723  0.586  3.05  77.8
  大碗 share_ratio_30 zt_rate_next    27   0.0670  0.0569  1.177  6.12  88.9
  大碗 share_ratio_60 zt_rate_next    27   0.0804  0.0452  1.779  9.24  96.3
```

**概念**

```
  小碗 flow_ratio_60 zt_rate_next    20  -0.0121  0.0851 -0.142 -0.63  55.0
  小碗 share_ratio_30 zt_rate_next    20   0.0286  0.0752  0.380  1.70  75.0
  中碗 share_ratio_30 zt_rate_next    27  -0.0019  0.0759 -0.025 -0.13  51.9
  中碗 share_ratio_60 zt_rate_next    27   0.0007  0.0744  0.010  0.05  48.1
  大碗 share_ratio_30 zt_rate_next    27  -0.0091  0.0599 -0.152 -0.79  44.4
  大碗 share_ratio_60 zt_rate_next    27   0.0274  0.0552  0.497  2.58  70.4
```

**结论**：absolute flow（f62）在小碗里是**负**的；share 基线比在每一档为正，大碗最强（60 日 0.0804）。「小碗更容易涨停」在**资金敏感度**上没有被数据支持——小碗更容易涨停是事实（`member_cnt`/`bowl` 与涨停数天然相关），但不是因为「同样一笔钱对小碗影响更大」这个机制。

### 4.6 小碗交互项（同日横截面 OLS，跨日平均系数）

**行业**

```
           term  mean_coef     t  pos%  days
          const  -0.002159 -1.25  48.6    70
flow_ratio_60_z   0.000160  0.46  51.4    70
     log_bowl_z  -0.000609 -1.38  47.1    70
      flow×bowl  -0.000122 -0.49  45.7    70      ← 不显著
```

**概念**

```
          const  -0.002295 -1.19  48.6    70
flow_ratio_60_z  -0.000172 -0.47  45.7    70
     log_bowl_z  -0.000323 -1.11  45.7    70
      flow×bowl  -0.000126 -0.63  44.3    70      ← 不显著
```

### 4.7 与现有指标的横截面相关 + 组合

```
== share_ratio_30 与现有指标的横截面秩相关（按日平均，行业） ==
  share_ratio_30 ~ share: 0.208（114 天）
  share_ratio_30 ~ crowd5: 0.665（114 天）
  share_ratio_30 ~ flow_ratio_60: 0.097（70 天）

== 组合指标（crowd5 + share_ratio_30 等权秩和） ==
                      combo        label  days  mean_ic     t  spread  spread_pos%
crowd5+share_ratio_30（等权秩和） zt_rate_next    40   0.0468  7.45  0.0007   67.5
crowd5+share_ratio_30（等权秩和）    ret_next   113  -0.0339 -2.20 -0.0087   40.7
```

组合（0.0468）**不如** `share_ratio_30` 单用（0.0550）——两者相关 0.665，等权组合等于把强信号稀释。**结论：直接换窗口（5→30），不要叠加。**

### 4.8 方法上的一处自我否决（诚实记录）

曾尝试「控制 `log 成分数` 后看增量 IC」，得到 `share` 的 IC **−0.569**（t −65）、`share_ratio_30` −0.052。原因是涨停数是**零膨胀**分布、规模效应非线性（越大的板块越容易出现 0 与多只涨停并存），线性残差控制会系统性翻转符号，**数值不可解释**。故本文**不采用**该表，只报原始 IC 与规模基准对照（`member_cnt`/`bowl_60`/`zt_cnt` 三行即是规模基准）。连续标签 `ret_next` 的控制（当日涨幅）无共线性问题，保留。

---

## 5. 落地分片

### 5.1 S0：先修口径债（0.2d，无迁移、无行为变化）

> **状态：已落地（2026-12-10）**。四行改法全部实现，见 `docs/changelog.md` 顶部「板块水位 S0 口径债修复 + `sector_water_30` 落地」。与本文的偏差一处：`crowd` 统一口径选的是「**前 5 个已收盘交易日、不含当天**」，比本文写的「去掉『必须恰好 5 天』差异」更严——不足 5 个已收盘日一律给 `None`，因为拿更短窗口凑数会让 crowd 在不同板块间不可比。死列「是否回补落库」已由 owner 授权、在本文件 §5.6 落地（写路径 + 历史回填）。

| 修什么 | 位置 | 改法 |
|---|---|---|
| `rank_pct` 文案 | `docs/glossary.md:45`、`mcp_server.py:1577-1598`、`frontend/src/lib/types.ts:1035-1040` | 一律改成「当日成交额份额的**横截面名次**（1=最高）」，删掉「60 日分位/占比变化」；`share_delta` 从文档与描述里删掉（从未实现） |
| `crowd` 三处统一 | `sync_repository.sector_water:3351-3411`、`sector_board_rows:2993-3103`、`screen_repository._fill_crowd_from_share:770-818` | 抽一个共用口径常量/helper：**前 5 个已收盘交易日、不含当天**；选股侧去掉「含当天」与「必须恰好 5 天」的差异（改为「不足 5 天给 None + gap」）。这是口径统一，不改数值含义以外的接口 |
| 死列 | `models.py:326-356` | 在模型注释上标注 `rank_pct/crowd/share_delta/main_net/zt_count` **保留但不由 `upsert_sector_daily` 写**（或在下一片迁移里 drop，本片只注释） |
| 测试 | `tests/` | 加一个参数化用例：同一板块同一天，三个入口的 crowd 相等 |

**门禁**：`pytest -m "not env_data"` 绿；`check_docs` 绿；MCP 描述与 glossary 用词一致（`check_docs.py` 会校验工具名，不校验描述，需人工 PR review）。

### 5.2 S1：加「自身基线比」读侧字段（0.5d，**不加列**）

**加列 vs 现算的判断**：

| 方案 | 成本 | 风险 | 判定 |
|---|---|---|---|
| 加列 `share_ratio_30` 到 `sector_daily` | 迁移 + 改 `upsert_sector_daily` + 回填 154 天 | 窗口一变就要重刷全表；采集路径多一个"读 30 天历史"的依赖，慢 30 倍；与"upsert 只写当日事实"的既有约束冲突 | ❌ |
| **读侧现算（选）** | 一条 SQL 的子查询/窗口函数 | 每次多扫 30 天 × 496 行（工业 ~1.5 万行），毫秒级 | ✅ |

**改法**：
- `sync_repository` 加一个 `sector_share_baseline(kind, days)`：`sector_daily` 最近 `days` 个交易日按 `board_code` 求 `avg(share)`（`trade_date < today`）；`sector_board_rows` 与 `sector_water` 在同一查询里带上 `baseline_ratio = round(share / avg_share, 3)`、`baseline_days`、`baseline_gap`（不足 `days` 天或 avg=0 时 `None`）。
- `board_history.GetSectorWater`：收盘路径透传；**盘中路径**用 `sector_share_history` 换窗口（现在固定 5 天，改成配置 `baseline_days`，且**保留** crowd 的 5 天口径不动，避免影响现有 crowd 语义）。
- MCP `sector_water_get` 返回新增字段 `baselineRatio / baselineDays / baselineGap`（**只增不改**，现有 `share/rankPct/crowd/shareDelta` 结构原样）。
- 前端 `sector-water-card.tsx` / `sector-rank-list.tsx`：新增一个小徽标「自身 30 日 1.35×」，不加说明书式文案；`crowd` 保持原样。

### 5.3 S2：选股接入（0.5d，可选、默认不进 DSL）

> **状态：已落地（2026-12-10）**。字段名 `sector_water_30`，实现方式与本文略有出入：没有单加 `_fill_baseline_ratio`，而是把 `_fill_crowd_from_share` 重写成 `_fill_share_baselines`——一次查询（最近 30 个已收盘交易日）同时算 crowd(前 5) 与 water_30(前 30)，两者共用 `sector_flow_local.share_ratio`，避免再出现「两套实现」。**「默认不进 DSL 白名单」这条没有对应机制**：字段只要注册进 `indicators.py` 就可被 `screen_query` 查到，没有白名单开关；若观察期后要收回，得先加白名单机制（属新增设计，不在本片）。
- `screen_repository._fill_crowd_from_share` 旁加 `_fill_baseline_ratio`（同一个 5 日数据窗口换成 30 日），字段名 `sector_water_30`，进 `indicators.py` 的字段目录但**默认不进 DSL 白名单**（先用一周观察 agent 是否真的用）。
- 选股结果 `sector_crowd` 保留；新增字段只在 `fact` 里出现，不改变现有排序/命中。

### 5.4 S3：220 日窗口（阻塞中）

- 前置条件：`sector_daily` ≥ 240 个交易日（当前 154），或先做一次历史回补（属采集/回补，本设计不做）。
- 数据到位后只需改配置 `baseline_long_days = 220` 重跑 §4，验证「年度水位」是否比 30/60 更强；若仍不显著，**就不加**。

### 5.5 明确不做

- 不改 `sector_flow_tick` / `sector_daily` 采集与调度；
- 不改 MCP `sector_water` 现有字段结构与含义；
- 不把 f62 做成「主力净额水位」新指标；§5.6 只把 f62 填进 `sector_daily` 已有的 `main_net` 列，供读侧直接取，不新增排名/基线字段；
- 不做「小碗加权」评分；
- 不动前端现有水位卡片文案以外的布局。

### 5.6 S4：五列落库 + `share_delta`（2026-12-10，已落地）

> owner 授权在共享开发库回填历史行。本片只把值写进库，**不改读侧现算**；读侧是否改读列是后续优化。

- **写路径**：`SqlSyncRepository.refresh_sector_daily_metrics(trade_date, kinds=...)`，在 `sync_runner` 的 sector/sector-flow 块后调用。sector 任务（15:25）先写 `rank_pct/crowd/share_delta/zt_count`；sector-flow 任务（15:40）再补 `main_net`。重复执行幂等（同一输入 UPDATE 同值）。
- **口径**：
  - `rank_pct` = 当日 share 在同 kind 横截面中的名次归一化：`round(1 - index/(total-1), 4)`，`total` = 当日有快照板块 ∪ `sector_meta` 同 kind 板块数；不足 2 个板块时 1.0。
  - `crowd` = `share_crowd(share, 前 5 个已收盘交易日 share)`（复用读侧 helper，三位小数；不足 5 天 `None`）。
  - `share_delta` = 当日 share − `previous_trading_day(trade_date)` 的 share；上一交易日无行或 share 为空时 `None`（不跨日偷算、不补 0）。
  - `main_net` = 同日 `sector_flow_daily.main_net`（f62）；无资金流行时 `None`。
  - `zt_count` = 当日 `zt_pool` ∩ 板块当前成分；**当日无 zt_pool 数据时保持 `None`**（不是 0）。
- **并列处理**：`share` 只存 4 位小数，12-10 industry 496 行有 44 个并列组、460 行在并列组内（最大 58 行）。读侧 `sector_board_rows` 只按 share 稳定排序，并列名次取决于查询返回顺序，且同一日不同查询/UPDATE 后顺序都会变，**逐板块复现并列名次不可行**。写路径改用 `share desc → amount desc → board_code asc` 确定性 tie-break（amount 是 share 舍入前的真实排序依据）。
- **已回填**：`scripts/backfill_sector_daily_metrics`，2026-04-17..2026-12-10 共 160 个交易日、174,873 行；非空行数：rank_pct 174,873 / crowd 162,317 / share_delta 171,923 / main_net 143,878 / zt_count 40,946；重复执行 delta 全 0。
- **对拍协议**：非并列板块落库值必须与读侧逐板相等；并列板块只要求名次落在同 share 组内（名次多重集相同）。12-10 industry 496 / concept 567 全部满足；crowd/main_net/share_delta/zt_count 另用独立 SQL 对拍，0 差异。
- **明确不做**：不改读侧现算、不改 MCP/前端、不动 `sector_flow_daily` 采集、不新增列。

---

## 6. 口径坑与风险（写进设计，实现时必须守）

1. **成分漂移 / 非 PIT**：`zt_pool → sector_member` 用当前名单；`sector_member_snapshot` 只有 3 天。行业板块（496 个）名单稳定，可信；概念板块（567 个，动态增减）标签噪声大——**这解释了概念侧 IC 全线下滑，也是「概念不做基线比」的直接理由**。
2. **动态概念板块**：盘中 `live_sector_water` 把动态板块只放进分母，收盘 `sector_daily` 只落有快照的板块；两者 share 的分子分母不完全一致。基线比在盘中要先确认分母板块集合稳定，否则比值会跳。
3. **复权/ST/停牌**：`amount` 是成员当日成交额之和，除权日不受影响；但 ST 进出会同时改变成分与涨停归属（主板 ST 10% 也是涨停）。基线比不直接受影响，但「涨停率」标签会受 ST 名单变化影响——验证里未剔除 ST，属已知噪声。
4. **分母污染**：见 §4.4。任何「水位」文案都不能暗示「资金流入」。
5. **涨停池映射**：25.5% 的 `zt_pool.sector` 与板块名对不上；若未来改用 PIT 快照，历史标签会变，IC 需重跑。
6. **样本期短且单一行情段**：144/150 天、40 个涨停标签日，含 11-27 的 420 家涨停极端值。IC 只说明「方向上不是噪声」，不是稳定 alpha；上线后要按月滚动复核。
7. **`sector_daily` 早期残缺**：concept 有 6 个日期只有 1 行，任何分档/组合逻辑都要跳过当日样本过少的日期（spike 里用 `<30` 行跳过）。

---

## 7. 参考：spike 原始输出位置

- `backend/scripts/spike_sector_water_bowl.py`（一次性脚本，可删）
- 完整输出（本地）：`D:/tmp/bowl_industry.txt`、`D:/tmp/bowl_concept.txt`（各 276 行，含本文未贴的 `zt_next` 原始表、`zt_surprise_next` 表、`ret_next` 十分位表）
- 数据只读来源：`ashare_arena_uuid_v1`（`DATABASE_URL` 见主 checkout `backend/.env`），未写任何表。
