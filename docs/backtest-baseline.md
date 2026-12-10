---
title: 回测基线
aliases: [Backtest Baseline, 回测基线, 快照回放]
status: stable
updated: 2026-12-10
tags: [doc/spec, domain/strategy, domain/trading]
code_anchor: [backend/app/strategy/domain/backtest.py, backend/app/strategy/application/backtest.py, backend/scripts/backtest_baseline.py, backend/tests/test_strategy_backtest.py]
---

# 回测基线

> 目的只有一个：**让「策略能不能赚钱」这件事在历史上先有一把可复现的尺子**。
> 用已在采的全量日线（`kline_daily` 2016-12-02 起；`index_kline` 1990 起但只用于交易日历）
> + 涨停池 / 情绪 / 板块，还原任意交易日 T 的决策快照，跑**一条**最简单、可逐笔人工核对的基线，
> 把笔数 / 胜率 / 平均收益 / 最大回撤落成数字。不是策略库，不是实盘回放器，见文末「还没做」。
>
> **数字绑定数仓版本**：§四 的结果是 2026-12-10 在本机开发库上的实测（数据版本见 §零「数据版本」），
> 数据被重采/修正后必须重跑更新。**回测结果不代表实盘可成交收益**（§五）。

## 零、先回答：已有的是什么，能不能复用

| 已有 | 位置 | 结论 |
|---|---|---|
| 回测**引擎设计** | [backtest-engine](backtest-engine.md) | **设计稿（draft）**：同链路重放 / 五档撮合 / Role+Playbook 输入 / 完整评估指标都是目标，大部分未实现；策略侧可运行的简化实现是本文，撮合侧另有贴板排队只读回放（见 backtest-engine §三） |
| 测试规范里的对拍要求 | [testing](testing.md) §四 | 同上，只有要求 |
| 交易日历 | `app/shared/infra/calendar.py` `TradingCalendar` | **直接复用**（`from_dates` / `shift` / `trade_index_since`） |
| 涨停价 / 费用 / ST 判定 | `app/shared/kernel/trading_rules.py` | **直接复用**（`limit_prices` / `calc_fee` / `is_st`），不另写一套 |
| 复权与除权 | `kline_daily` 的 `adj_*` / `hfq_*` 派生列 | **不可用**：窗口内 `adj_close` / `hfq_close` 均 **111,441/111,441 为 NULL（100%）**。回测只用不复权原价（见「已知偏差」） |
| 打板回测「366 笔 / 胜率 55.7% / 累计 +118% / 盈亏比 1.98」 | 仓库内**找不到** | 在代码与提交历史里找不到产生这组数字的实现：限定代码路径检索 `git log -S'55.7' -- '*.py'` / `-S'+118%' -- '*.py'` 均 0 命中；不带路径过滤时 `55.7` 会子串误命中 `431b4f96`（`lhb_seed.json` 里的 `124417155.7`），其余命中均为引用/清理这组数字的文档提交（item 178 引入反例行、item 182 改写、本 PR 措辞修订），没有回测实现；该组数字来自**项目前身的一次观测**，本仓库无实现、不可复现，不能当基线。要可复现的数字，跑本文基线：`backend/scripts/backtest_baseline.py`（口径见 §一，实测结果见 §四，运行方式见 §六） |

结论：**没有可复用的「同链路」回测代码，只有设计稿**。已实现的**策略回测**只有本文这条基线：
「快照回放 + 策略接口 + 一条 MA20 放量策略」，涨停价、费用、日历这些正确口径接到
`shared/kernel`，不复制第二份；撮合侧的贴板排队回放另有 `backend/scripts/backtest_limit_queue.py`
（复用 `plan_order_fills`，不经过订单/风控/账务，不产生策略收益曲线）。

### 数据版本（2026-12-10 实测，只读 SQL）

数字绑定的是下面这份数仓状态（本机开发库，数据截至 2026-12-09）：

| 表 | 行数 | 覆盖区间 | 回测窗口 2026-10-28..11-24 内 |
|---|---|---|---|
| `kline_daily` | 10,812,022 | 2016-12-02 .. 2026-12-09 | 111,441 行 / 20 个交易日；`adj_close`、`hfq_close` 均 111,441 个 NULL（100%） |
| `zt_pool` | 718 | 2026-11-30 .. 2026-12-09 | **0 行** |
| `emotion_daily` | 8 | 2026-11-30 .. 2026-12-09 | **0 行** |
| `sector_daily` | 7,246（industry 3,472 / concept 3,774） | 2026-12-01 .. 2026-12-09 | **0 行** |
| `securities` | 5,932（全部 active；`is_st=196`；`listed_date` 无 NULL） | 当前快照 | —（名称/ST 用当前值，见 §五） |
| `index_kline` | 67,285 | 1990-12-19 .. 2026-12-09 | 仅用于交易日历 |

- 2026-11-20 全市场 5,572 只票：Σ`volume` = **107,678,575,700 股**，Σ`amount` = 1,431,124,262,541.29 元——正常量级；旧版本记录的事故值 1.08e9 股在当前库**不存在**，本次窗口 `unreliable_volume` 为 0。
- 当前脚本**没有**数据覆盖率 preflight（不要声称有）：覆盖不足时只逐日写 gap，缺失类只有 `zt_pool` / `emotion_daily` 写（`sector_daily` / universe / 执行价缺失不写；量能异常另写独立 gap）。缺口未补齐前，结果只能当「管道连通性证明」，**不可当尺子**。

## 一、分层与职责

```
scripts/backtest_baseline.py        命令行入口（--days / --start --end / --json / --show-snapshot）
        ↓ 只读
app/strategy/application/backtest.py     MarketReplay（SQL → 快照）、replay_strategy（按日重放 + 结算）
        ↓ 纯函数
app/strategy/domain/backtest.py          Bar / MarketSnapshot / Strategy / Ma20VolumeBreakout / Trade / 统计
```

- **domain 零 IO**：快照、策略、费用、统计全是纯函数，`pytest` 不用连库；策略拿不到 session，
  也就没有「偷偷查一下明天」的入口。
- **application 只读**：`MarketReplay` 全是 `select`，没有 `insert/update`；回测结果只进报告，**不落表**。
- **不改上游**：采集、撮合、trading 域一行没动。

## 二、快照回放怎么做的

给定信号日 T，`MarketReplay.load([...])` 一次性拉出窗口内全部数据，然后**按票切片**构造快照：

| 快照字段 | 数据源 | 时点口径 |
|---|---|---|
| `bars` | `kline_daily`（原始价） | 每票取 **严格 ≤ T** 的最后 `--history`（默认 30）根 |
| `universe` | `securities` | 全市场代码 → **当前**名称（涨停幅度与 ST 判定要用） |
| `zt_pool` | `zt_pool` | T 日 15:05 后最终口径（连板高度 `limit_days` 直接取自这里） |
| `emotion` | `emotion_daily` | T 日收盘后计算（涨停/炸板/跌停家数、连板高度、情绪） |
| `sectors` | `sector_daily`（`kind='industry'`） | 按成交额份额取前 10 个行业板块（不筛层级） |
| `unreliable_volume` | 由 `bars` 派生 | VWAP 偏离前 5 日中位数 5 倍以上的票 |
| `gaps` | 由缺失派生 | 涨停池/情绪缺失、量能口径异常，**逐条写清，不填 0**；板块/universe/执行价缺失**不写**（已知缺口） |

执行价（T+1 / T+2 开盘）**不在快照里**，由 `ReplayData.opens` 单独存，只在策略返回之后查。

`--show-snapshot` 实测（2026-12-10 跑 `--start 2026-10-28 --end 2026-11-24`，最后一日）：

```json
{"trade_date": "2026-11-24", "bars": 5585, "limit_up": 0, "max_board": 0,
 "zt_count": null, "zb_count": null, "dt_count": null, "zb_rate": null,
 "sentiment": null, "top_sectors": [], "unreliable_volume": 0,
 "gaps": ["2026-11-24: 涨停池无数据（zt_pool 未采集或当日无涨停）",
          "2026-11-24: 情绪指标缺失（emotion_daily 未计算）"]}
```

（快照内容随数仓变化；旧版文档的 `limit_up=54 / sentiment=退潮` 来自当前库已不存在的历史数据，不可复现。）

## 三、防未来函数：四道闸 + 测试

1. **SQL 上界**：`_load_bars` 的 `where` 到 `max(signal_dates)` 为止，数据库层面拿不到 > T 的 bar。
2. **快照构造期校验**：`MarketSnapshot.__post_init__` 遇到 `bar.trade_date > self.trade_date` 抛
   `FutureDataError`（`code="future_data"`, HTTP 422），**不是丢掉那根 bar**——静默截断等于把未来函数藏起来。
   顺带拒绝未按交易日升序的序列。
3. **日期闸**：`MarketReplay._validate` 对 `trade_date > calendar.last` 直接报错
   （`"{T} 晚于行情最后一天 {last}：回测不能用未来数据"`），非交易日抛 `NoTradingDayError`，
   不会因为「那天没数据」就返回空信号。
4. **签名闸**：`Strategy.select(self, snapshot)` 只接快照；执行价（T+1/T+2 开盘）在策略返回**之后**
   才由 `replay_strategy` 查，策略连「看一眼明天开盘价」的入口都没有。

对应测试（`backend/tests/test_strategy_backtest.py`，29 条）：

- `test_snapshot_rejects_future_bar`：喂一根 T+1 的 bar → `FutureDataError`；
- `test_snapshot_rejects_unordered_bars`：倒序序列 → `InvalidArgument`；
- `test_validate_rejects_future_date`：喂晚于行情最后一天的日期 → `FutureDataError`；
- `test_validate_rejects_non_trading_day` / `test_validate_rejects_empty_calendar`；
- `test_strategy_signature_only_takes_snapshot`：`inspect.signature` 断言**基线策略** `Ma20VolumeBreakout.select` 的参数恰好是 `["self", "snapshot"]`
  ——以后谁给基线策略加 `session` 或 `opens` 参数，这条会红；新增策略的签名测试要求见 §七 第 4 条。

## 四、基线：站上 MA20 + 放量

**为什么选它，不选「打板确认」**：它是日线口径里字段最全、最不依赖盘中数据的一条——只用
OHLCV + 涨停价，任何一天都能算、结论可逐笔人工核对；打板确认需要首封时间/封单额（`zt_pool`
当前只有 2026-11-30 起），且天然带「按涨停价成交」的乐观偏差。先有能验的，再谈复杂的。

规则（全部公开常识值，**不在样本上调参**）：

- 收盘价 > 20 日均线；
- 当日成交量 ≥ 前 5 日均量 × 1.5；
- 成交额 ≥ 5000 万、股价 ≥ 1 元、非 ST / 非退市、当日收盘不是涨停（**策略规则**：不追当日收盘涨停）；
- 剔除量能口径异常的票；按量比降序取前 `--top-n`（默认 5）只，等权。

执行：**T 日收盘出信号 → T+1 开盘买 → T+2 开盘卖**；T+1 开盘即涨停（含一字板）或停牌记为
「跳过」而不是亏损；费用按 `calc_fee` 扣（佣金万 2.5 最低 5 元 + 卖出印花税 0.05% + 过户费双边 0.001%），
每笔名义本金 10 万元（股数 = 名义本金 ÷ 买价，**允许小数股，不校验整手**）。

### 结果（窗口 2026-10-28 .. 2026-11-24，20 个交易日；2026-12-10 实测）

| 指标 | 数值 |
|---|---|
| 笔数 | **100**（20 个交易日有成交） |
| 胜 / 负 | 42 / 58 |
| 胜率 | **42.00%** |
| 平均净收益 | **−0.915%/笔**（毛 −0.814%，费用 −0.101%） |
| 收益中位数 | −0.900% |
| 累计收益（逐日复利） | **−17.711%** |
| 最大回撤 | **−23.990%** |
| 等权基准（全市场 T+1 开→T+2 开） | −13.049% 累计 / −0.664% 日均 |
| 日均超额 | **−0.251%** |
| 最好 / 最差单笔 | 002685 +13.80% / 301176 −14.27% |

逐日组合收益（20 天，7 正 13 负）：`10-28 −6.87, 10-29 −3.37, 10-30 +2.22, 11-02 −0.28,
11-03 −1.35, 11-04 +0.27, 11-05 −1.10, 11-06 −3.94, 11-09 +4.08, 11-10 −2.12, 11-11 −1.05,
11-12 +0.53, 11-13 −6.43, 11-16 −3.51, 11-17 −1.62, 11-18 −2.04, 11-19 +2.90, 11-20 +6.45,
11-23 −3.54, 11-24 +2.46`（%）。

跳过 **0 条**（`skips={}`；跳过原因包括停牌、成交价非正、T+1 开盘涨停、窗口末端无法结算，本次均为 0）。数据缺口 **40 条**（20 个交易日 × 涨停池/情绪各 1 条，§零）。
`--start/--end` 只约束**信号日**：本次结算卖出最晚到 2026-11-26，落在信号窗口之外。

### 怎么读这个数字

1. **这条基线是负的，而且合理**：窗口等权基准 −13.0%，是明显的下跌窗口，日线「放量突破」在下跌期
   买的是最后一波接盘。**负参照点也是参照点**——以后任何策略跑同一窗口，都要先证明它显著优于
   −17.7% / −0.92% 每笔（且必须注明数据版本与执行假设）。
2. **费用不是主因**：每笔平均费用只占 0.101%，−0.81% 的毛收益是方向性亏损，不是摩擦成本。
3. **高量比 = 高换手 = 高波动**：42% 胜率 + 平均亏 0.92%，说明「当日量比最大」这类票在下跌窗口
   是反向指标；这条结论本身可用（选股方向该反过来，或加情绪闸门）。
4. **样本只有 20 个交易日 / 100 笔**：统计上不足以下结论，只能当**管道连通性证明 + 基准线**。
   想看策略优劣，至少要跑 250 个交易日（`--days 250`，能跑，只是本文没写）。

## 五、已知偏差（读结果前先看）

**回测结果不代表实盘可成交收益**：当前执行层不校验整手 / 板块白名单 / 可用资金 / mandate /
agent 自设规则，也不模拟滑点、成交量占比、五档排队与跌停卖不出（缺口总表见
[backtest-engine](backtest-engine.md) §九）。同一份数据下可以证明「策略 A 比策略 B 好」，
不能证明「实盘能赚这么多」。

**偏乐观（真实收益应更低）**

- 「按开盘价全额成交」：10 万元单笔、无滑点、无成交量占比约束；真实开盘竞价可能吃不到。
- 非一字板但开盘价低于涨停价的票一律按开盘价全额买入，不模拟排队与部分成交。
- 卖出侧：永远假设 T+2 开盘可成交；T+2 停牌时整笔从统计中删除（相当于假设「没买过」），
  跌停也照卖，低估尾部风险。
- 幸存者偏差：`securities` 只有当前 active 的 5,932 只（`is_st=196`），已退市/长期停牌票
  不在池里，历史截面缺「后来退市」的样本。
- 名称/ST 用**当前**快照回放历史（名称 lookahead）：2026 年才戴帽的票会被当 ST 剔除，
  当时是 ST、现在摘帽的票会按正常票参与，ST 过滤与涨跌幅都会错判。
- 基准是全市场等权、未扣费，且会剔除 T+2 无开盘价（停牌/退市）的票——基准自身也有幸存者偏差；未扣费又比策略口径乐观约 0.1%，因此「日均超额 −0.25%」对策略偏**有利**。

**偏悲观 / 口径偏差（结果可能被低估）**

- 剔除「当日收盘涨停」的票——这是**策略规则**（不追涨停），不是成交约束；执行层另有
  「T+1 开盘涨停跳过」。对纯打板策略，这条会漏掉全部样本。
- 停牌票直接跳过，不模拟「买进去后停牌卖不掉」。
- 不复权原价：除权日会出现假跌破/假突破，未做除权修正（`adj_*` 列不可用，见 §零）。
- 涨跌停与费用口径**不随历史日期变化**：创业板恒 20%（2020-08-24 前实际 10%）、
  沪深主板 ST 恒 10%（2026-07-06 前 5%）、印花税恒 0.05%（2023-08-28 前 0.1%）、
  过户费恒 0.001%（2022-04-29 前 0.002%）——跑 2020 年以前的窗口时这些规则都是错的
  （见 [trading-rules-reference](trading-rules-reference.md) §2 / §6）。

**数据缺口（不当 0，写进报告 `gaps`；但只覆盖一部分）**

- 窗口内 20 个交易日的 `zt_pool` / `emotion_daily` 全部无数据 → 40 条 gap。基线策略不消费
  这两张表，所以对本次结果无直接影响；但任何依赖涨停池/情绪的策略在当前窗口都无数据可用。
- `sector_daily` 窗口内 0 行，脚本**不会**为板块写 gap；`universe` / 执行价缺失同样不写
  （已知缺口，[backtest-engine](backtest-engine.md) §九）。
- 2026-11-20 的成交量：当前库 Σ`volume` = 1.0768e11 股（正常量级），旧版文档记录的
  1.08e9 股事故值已不存在；本次窗口无 `unreliable_volume`。
- **量能异常检测有盲区**：基线取前 5 个交易日 VWAP 中位数，连续 ≥4 天同向异常会污染基线，
  当天不再被标记 `unreliable_volume`（审计 P2-5，当前未修）。
- **没有覆盖率 preflight**：覆盖不足时只逐日写 gap，结果不可当尺子。

## 六、怎么跑

```bash
cd backend
# Linux / macOS（worktree 无 venv 时用主 checkout 的 backend/.venv/bin/python）
.venv/bin/python -m scripts.backtest_baseline                       # 最近 20 个交易日（默认）
.venv/bin/python -m scripts.backtest_baseline --start 2026-10-28 --end 2026-11-24 --trades 0 --json /tmp/bt.json
.venv/bin/python -m scripts.backtest_baseline --days 1 --show-snapshot
```

```powershell
cd backend
# Windows
.venv/Scripts/python.exe -m scripts.backtest_baseline
.venv/Scripts/python.exe -m scripts.backtest_baseline --start 2026-10-28 --end 2026-11-24 --trades 0 --json bt.json
.venv/Scripts/python.exe -m scripts.backtest_baseline --days 1 --show-snapshot
```

本文 §四 的数字由以下命令产生（2026-12-10）：

```bash
.venv/bin/python -m scripts.backtest_baseline --start 2026-10-28 --end 2026-11-24 --trades 0 --json /tmp/bt-doc-align.json
```

退出码：`0` 跑通、`1` 参数/读取失败。**只读**：不写库、不下单、不碰 8700。

## 七、怎么加一条新策略

1. 在 `app/strategy/domain/backtest.py` 写一个类，满足 `Strategy` 协议即可（**只接快照**）：

```python
@dataclass(frozen=True, slots=True)
class MyStrategy:
    name: str = "my_strategy"
    top_n: int = 5

    def params(self) -> dict[str, object]:
        return {"top_n": self.top_n}

    def select(self, snapshot: MarketSnapshot) -> Sequence[BuyIntent]:
        # 只能读 snapshot（≤ T 的全部信息）；想读库/执行价 → 签名会变，测试会红
        return [...]
```

2. 在 `scripts/backtest_baseline.py` 的 `STRATEGIES` 里登记：`"my_strategy": MyStrategy`
   （工厂统一按 `top_n=` 调用，策略类需要接受这个关键字参数）。
3. 跑 `--strategy my_strategy`，并**在同一窗口、同一执行假设下**对比 §四 的基线数字。
4. 新增策略必须在 `tests/test_strategy_backtest.py` 补：选股正例、至少两条过滤反例、
   一条签名测试（`inspect.signature` 断言 `select` 只接 `snapshot`）；
   如果策略引入了新的时点口径（比如盘中数据），必须补一条「未来数据会报错」的用例。

**不要**在策略里读数据库、读 `ReplayData.opens`、或用 `datetime.now()` 推日期——这三件事都会
让防未来函数的结构保证失效。

## 八、还没做（缺口，别当成已完成）

与 [backtest-engine](backtest-engine.md) §九 是**同一份缺口清单**，不维护两套。与基线直接相关的：

- 策略回测接五档撮合、滑点、成交量占比（撮合侧贴板排队/封单已有只读回放 `backtest_limit_queue.py`，但策略回测未消费其结果）；
- 除权修正（等 `adj_*` 列回补完整后接上复权价）；
- 组合层：仓位 / 资金曲线 / 多策略并行 / 样本外分段；
- 回测与实盘同链路的对拍：规则是同一份 `shared/kernel` 代码 + 黄金值单测，不是两套实现对拍；撮合侧只有 `backtest_limit_queue.py` 的排队模型只读回放，没有「回测 vs 实盘成交」对拍；
- 接入 MCP 工具与前端页面（本次刻意不做，先脚本）；
- Role（mandate）+ Playbook（`sizing_pct` / `stop_loss_pct` / `take_profit_pct` / `entry_window` / `exit`）
  作为回测输入，任意 Playbook 可回测；
- 整手 / 板块白名单 / 可用资金 / mandate / 自设规则校验（所以结果不代表实盘可成交收益）；
- 年化 / 夏普 / 盈亏比 / 爆仓率 / 样本内外指标；
- 数据覆盖率 preflight；`sector_daily` / universe / 执行价缺失也写 gap；
- 历史 as-of 证券主数据（名称 / ST / 上市状态）与按日期生效的涨跌停、费用规则。
- 量能异常检测盲区：基线取前 5 日中位数，连续 ≥4 天同向异常会污染基线导致漏检（审计 P2-5）；需加长基线/横截面校验。
