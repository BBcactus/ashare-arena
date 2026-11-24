---
title: 回测基线
aliases: [Backtest Baseline, 回测基线, 快照回放]
status: stable
updated: 2026-11-24
tags: [doc/spec, domain/strategy, domain/trading]
code_anchor: [backend/app/strategy/domain/backtest.py, backend/app/strategy/application/backtest.py, backend/scripts/backtest_baseline.py, backend/tests/test_strategy_backtest.py]
---

# 回测基线

> 目的只有一个：**让「策略能不能赚钱」这件事在历史上先有一把可复现的尺子**。
> 用已在采的全量日线（`kline_daily` 1990 起）+ 涨停池 / 情绪 / 板块，还原任意交易日 T 的
> 决策快照，跑**一条**最简单、可逐笔人工核对的基线，把笔数 / 胜率 / 平均收益 / 最大回撤
> 落成数字。不是策略库，不是实盘回放器，见文末「还没做」。

## 零、先回答：已有的是什么，能不能复用

| 已有 | 位置 | 结论 |
|---|---|---|
| 回测**口径规范** | [backtest-engine](backtest-engine.md) | 规范在、代码不在。它规定「同链路重放 / 防未来函数 / 五档撮合 / 评估指标」，本文是它的**第一个最小实现** |
| 测试规范里的对拍要求 | [testing](testing.md) §四 | 同上，只有要求 |
| 交易日历 | `app/shared/infra/calendar.py` `TradingCalendar` | **直接复用**（`from_dates` / `shift` / `latest_on_or_before`） |
| 涨停价 / 费用 / ST 判定 | `app/shared/kernel/trading_rules.py` | **直接复用**（`limit_prices` / `calc_fee` / `is_st`），不另写一套 |
| 复权与除权 | `kline_daily` 的 `adj_*` / `hfq_*` 派生列 | **不可用**：`adj_close` 全窗口约 46% 为 NULL，`hfq_close` 在 2026-11-23/24 两天全 NULL。回测只用不复权原价（见「已知偏差」） |
| 打板回测「366 笔 / 胜率 55.7% / 累计 +118% / 盈亏比 1.98」 | 仓库内**找不到** | 全仓 grep 不到 366 / 55.7 / +118% / 1.98，`git log -S` 也没有；该组数字来自**项目前身的一次观测**，本仓库无实现、不可复现，不能当基线。要可复现的数字，跑本文基线：`backend/scripts/backtest_baseline.py`（口径见 §一，实测结果见 §四·结果，运行方式见 §六） |

结论：**没有可复用的回测代码，只有规范**。所以本次是从零实现「快照回放 + 策略接口 + 一条基线」，
但把涨停价、费用、日历、连板这些已经正确的口径**全部**接到 `shared/kernel`，不复制第二份。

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
| `universe` | `securities` | 全市场代码 → 名称（涨停幅度与 ST 判定要用） |
| `zt_pool` | `zt_pool` | T 日 15:05 后最终口径（连板高度 `limit_days` 直接取自这里） |
| `emotion` | `emotion_daily` | T 日收盘后计算（涨停/炸板/跌停家数、连板高度、情绪） |
| `sectors` | `sector_daily`（`kind='industry'`） | 按成交额份额取前 10 个一级行业 |
| `unreliable_volume` | 由 `bars` 派生 | VWAP 偏离前 5 日中位数 5 倍以上的票 |
| `gaps` | 由缺失派生 | 涨停池/情绪缺失、量能口径异常，**逐条写清，不填 0** |

执行价（T+1 / T+2 开盘）**不在快照里**，由 `ReplayData.opens` 单独存，只在策略返回之后查。

`--show-snapshot` 实测（2026-11-24）：

```json
{"trade_date": "2026-11-24", "bars": 5585, "limit_up": 54, "max_board": 4,
 "zt_count": 54, "zb_count": 69, "dt_count": 2, "zb_rate": "1.2778",
 "sentiment": "退潮", "top_sectors": ["电子", "半导体", "机械设备", "通信", "通信设备"],
 "unreliable_volume": 0, "gaps": []}
```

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

对应测试（`backend/tests/test_strategy_backtest.py`，27 条）：

- `test_snapshot_rejects_future_bar`：喂一根 T+1 的 bar → `FutureDataError`；
- `test_snapshot_rejects_unordered_bars`：倒序序列 → `InvalidArgument`；
- `test_validate_rejects_future_date`：喂晚于行情最后一天的日期 → `FutureDataError`；
- `test_validate_rejects_non_trading_day` / `test_validate_rejects_empty_calendar`；
- `test_strategy_signature_only_takes_snapshot`：`inspect.signature` 断言参数恰好是 `["self", "snapshot"]`
  ——**以后谁给策略加个 `session` 或 `opens` 参数，这条会红**。

## 四、基线：站上 MA20 + 放量

**为什么选它，不选「打板确认」**：它是日线口径里字段最全、最不依赖盘中数据的一条——只用
OHLCV + 涨停价，任何一天都能算、结论可逐笔人工核对；打板确认需要首封时间/封单额（`zt_pool`
只有 2026-10-16 起），且天然带「按涨停价成交」的乐观偏差。先有能验的，再谈复杂的。

规则（全部公开常识值，**不在样本上调参**）：

- 收盘价 > 20 日均线；
- 当日成交量 ≥ 前 5 日均量 × 1.5；
- 成交额 ≥ 5000 万、股价 ≥ 1 元、非 ST / 非退市、当日不是涨停（收盘 = 涨停价则买不到）；
- 剔除量能口径异常的票；按量比降序取前 `--top-n`（默认 5）只，等权。

执行：**T 日收盘出信号 → T+1 开盘买 → T+2 开盘卖**；T+1 开盘即涨停（含一字板）或停牌记为
「跳过」而不是亏损；费用按 `calc_fee` 扣（佣金万 2.5 最低 5 元 + 卖出印花税 0.05% + 过户费双边 0.001%），
每笔名义本金 10 万元。

### 结果（最近 20 个交易日：2026-10-28 .. 2026-11-24）

| 指标 | 数值 |
|---|---|
| 笔数 | **85**（17 个交易日有成交） |
| 胜 / 负 | 30 / 55 |
| 胜率 | **35.29%** |
| 平均净收益 | **−1.517%/笔**（毛 −1.416%，费用 −0.101%） |
| 收益中位数 | −1.452% |
| 累计收益（逐日复利） | **−23.467%** |
| 最大回撤 | **−25.626%** |
| 等权基准（全市场 T+1 开→T+2 开） | −8.699% 累计 / −0.471% 日均 |
| 日均超额 | **−1.046%** |
| 最好 / 最差单笔 | 002685 +13.80% / 920489 −16.22% |

逐日组合收益（17 天，5 正 12 负）：`10-28 −6.87, 10-29 −3.37, 10-30 +2.22, 11-02 −0.28,
11-03 −1.35, 11-04 +0.27, 11-05 −1.10, 11-06 −3.94, 11-09 +4.08, 11-10 −2.12, 11-11 −1.05,
11-12 +0.53, 11-13 −6.43, 11-16 −2.48, 11-17 −4.76, 11-18 −2.04, 11-19 +2.90`（%）。

跳过 10 条（窗口末端 11-23 / 11-24 各 5 条，算不出 T+1/T+2）；数据缺口 2 条（见下）。

### 怎么读这个数字

1. **这条基线是负的，而且合理**：窗口是明显退潮市（等权基准 −8.7%），日线「放量突破」在退潮期
   买的是最后一波接盘。**负参照点也是参照点**——以后任何策略跑同一窗口，都要先证明它显著优于
   −23.5% / −1.5% 每笔。
2. **费用不是主因**：每笔平均费用只占 0.101%，−1.42% 的毛收益是方向性亏损，不是摩擦成本。
3. **高量比 = 高换手 = 高波动**：35% 胜率 + 平均亏 1.5%，说明「当日量比最大」这类票在退潮期
   是反向指标；这条结论本身可用（选股方向该反过来，或加情绪闸门）。
4. **样本只有 20 个交易日 / 85 笔**：统计上不足以下结论，只能当**管道连通性证明 + 基准线**。
   想看策略优劣，至少要跑 250 个交易日（`--days 250`，能跑，只是本文没写）。

## 五、已知偏差（读结果前先看）

**偏乐观（真实收益应更低）**

- 「按开盘价全额成交」：10 万元单笔、无滑点、无成交量占比约束；真实开盘竞价可能吃不到。
- T+1 开盘涨停后回落的票（非一字板）仍按开盘价成交，真实情况是排队成交概率很低。
- 幸存者偏差：`securities` 只有当前 active 的 5927 只（`is_st` 全 false），已退市/长期停牌票
  不在池里，历史截面缺「后来退市」的样本。
- 基准是全市场等权、未扣费，比策略口径乐观约 0.1%，因此「日均超额 −1.05%」对策略偏**有利**。

**偏悲观 / 口径偏差（结果可能被低估）**

- 剔除「当日收盘涨停」的票——打板类策略恰恰要买这些，对纯打板策略这会漏掉全部样本。
- 停牌票直接跳过，不模拟「买进去后停牌卖不掉」。
- 不复权原价：除权日会出现假跌破/假突破，未做除权修正（`adj_*` 列不可用，见 §零）。

**数据缺口（不当 0，已写进报告 `gaps`）**

- **2026-11-20 全市场成交量口径异常**：当日 `volume` 合计仅 1.08e9 股（正常 ~9e10），
  `amount` 正常 1.43e12，VWAP 中位数 1155 元（正常 ~12）→ 只可能是「手」混进了「股」。
  当日 5572 只票被剔除，**0 个信号**；这条不是策略没机会，是数据不可用。
- 2026-11-23 另有 4 只票 VWAP 异常，同样剔除。

## 六、怎么跑

```powershell
cd backend
# 最近 20 个交易日（默认）
.venv/Scripts/python.exe -m scripts.backtest_baseline
# 指定窗口 + 打印逐笔 + 导出 JSON
.venv/Scripts/python.exe -m scripts.backtest_baseline --start 2026-10-08 --end 2026-11-24 --trades 200 --json bt.json
# 看某日快照长什么样
.venv/Scripts/python.exe -m scripts.backtest_baseline --days 1 --show-snapshot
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

2. 在 `scripts/backtest_baseline.py` 的 `STRATEGIES` 里登记：`"my_strategy": MyStrategy`。
3. 跑 `--strategy my_strategy`，并**在同一窗口、同一执行假设下**对比 §四 的基线数字。
4. 新增策略必须在 `tests/test_strategy_backtest.py` 补：选股正例、至少两条过滤反例；
   如果策略引入了新的时点口径（比如盘中数据），必须补一条「未来数据会报错」的用例。

**不要**在策略里读数据库、读 `ReplayData.opens`、或用 `datetime.now()` 推日期——这三件事都会
让防未来函数的结构保证失效。

## 八、还没做（缺口，别当成已完成）

- 五档快照撮合、滑点、成交量占比、涨跌停封单模拟（[backtest-engine](backtest-engine.md) §五档吃单）；
- 除权修正（等 `adj_*` 列回补完整后接上）；
- 组合层：仓位/资金曲线/多策略并行/样本外分段；
- 回放与「实盘同链路」的对拍（现在只对拍了规则口径，没对拍撮合）；
- 接入 MCP 工具与前端页面（本次刻意不做，先脚本）。
