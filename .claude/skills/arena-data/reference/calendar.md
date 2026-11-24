# 交易日历与「今天/昨天」

> 唯一事实源：`docs/time-semantics.md`、`docs/collection-schedule.md`。
> 这里只说判断顺序与代码落点。

## 1. 两条路径，别混

| 问题 | 走哪 | 代码 |
|---|---|---|
| 「某天是不是交易日」（历史） | `index_kline` 里的真实日期（权威） | `backend/app/shared/infra/calendar.py` `TradingCalendar.is_trading_day(d, today=...)` |
| 「今天/未来是不是交易日」 | 离线假日表 + 工作日 | `backend/app/marketdata/domain/trading_days.py:is_trading_day()` |

`is_trading_day(d)` = `d.weekday() < 5` 且 `d` 不在 `HOLIDAYS`。
`holidays.json` 的 `_estimated_years`（当前含 `2027`）表示该年假日是**估算**，
国务院安排公布后要更新；CI 跑 `python scripts/check_holidays.py`。

## 2. 硬规则

1. **不要用「已有日线」推今天**：今早的日线还没采，推出来就是「今天不是交易日」；
2. **不要 `datetime - timedelta(days=1)` 算「昨天」**：周一的前一交易日是周五，
   节假日更离谱。用 `latest_on_or_before(d)` / 交易日历；
3. 上海时区：统一 `now_cn()` / `now_utc()`（`docs/time-semantics.md`），
   不要用机器本地时区；
4. 盘中/盘后口径：15:05 后涨停池才最终，16:00 后龙虎榜才全，09:25 定开盘价；
   未收盘不写当日日线 bar（`collect_daily_kline.py:9-19`）。

## 3. 常见症状

| 症状 | 根因 | 处理 |
|---|---|---|
| `NoTradingDayError: 交易日历为空` | `index_kline` 没采 | `python -m scripts.sync_marketdata --what index` |
| 周一算出「昨天=周日」 | `-1 day` | 改 `latest_on_or_before()` |
| 今天被判成非交易日 | 用日线倒推 | 改 `is_trading_day()`（离线表） |
| 春节/国庆假日错一天 | `holidays.json` 过期/估算 | 更新 JSON，跑 `check_holidays.py` |
| 盘中数据缺当天 | 未收盘不写 bar | 等收盘后采集窗口，不要手写当日 bar |

## 4. 改日历时

- 只改 `backend/app/marketdata/infrastructure/holidays.json`，别在代码里写死日期；
- 新增年份要更新 `_estimated_years` 与维护注释；
- 跑 `cd backend && python ../scripts/check_holidays.py`；
- `calendar.py` 的 `today` 参数存在是为了**可测**，生产路径不要传固定日期。
