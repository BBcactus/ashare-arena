---
name: arena-data
description: 在本仓库加数据源、改采集器、排查「数据是 0/空」的 gap、单位口径（ratio 与百分数）对不上、补历史数据或交易日历问题时使用。触发词：gap、缺数据、填 0、单位、ratio、百分数、采集器、数据源、补历史、bootstrap、交易日历、securities 空。
---

# arena-data

> 数据域的动作层。**数字归工具**：缺就报 gap，不猜、不填 0、不原样重试。
> 事实在 `docs/`，这里只说「现在该看哪、该跑什么、什么时候停」。

## 1. 什么时候用

- 加/换数据源、改采集器、改落库口径；
- 页面或工具返回 0/空数组，怀疑没采到；
- `*_pct` 数值差 100 倍、前后端显示对不上；
- 补历史、`securities` / 日线是空的、交易日历报错；
- 要判断「这个 0 是真 0 还是缺数据」。

**不用于**：撮合/账务/风控规则（看 `arena-backend` + `docs/trading-rules-reference.md`）；
纯前端展示（看 `arena-frontend`）。

## 2. 先读哪份（按问题）

| 我现在要… | 先读 | 再读 |
|---|---|---|
| 判断 0 / 空 / gap | `reference/gaps.md` | `docs/data-bootstrap.md` §5 |
| 改 pct / 单位 | `reference/units.md` | `docs/standards/api-contract.md` §5 |
| 补历史 / 初始化 | `reference/collection.md` | `docs/data-bootstrap.md` |
| 交易日历 | `reference/calendar.md` | `docs/time-semantics.md` |
| 加数据源 | `reference/collection.md` §4 | `docs/data-source-port.md`、`docs/data-source-adapter.md` |
| 调度/采集时间 | `reference/collection.md` §3 | `docs/collection-schedule.md` |

术语以 `docs/glossary.md` 为准；单位与接口字段以 `docs/standards/` 为准（冲突时 standards 赢）。

## 3. 两条门禁（改完先跑）

```bash
# 仓库根任意目录
python .claude/skills/arena-data/scripts/check-gap.py
python .claude/skills/arena-data/scripts/check-units.py
```

- 退出 0 = 没有**新增**；退出 1 = 新增（输出 `NEW path:line [rule] snippet`）。
- 存量白名单在 `scripts/baseline-gap.txt` / `baseline-units.txt`；清掉一条要在 PR 里说明，**别静默删**。
- `check-units.py` 还会打印 `scripts/points.txt` 的人工点位（静态查不出的，需人核）。

## 4. 工作流 A：数据是 0 / 空 / 对不上

按顺序做，**不要先重试**：

1. **看返回体**：工具/接口是否带 `gap`、`evidence`、`as_of`。有 gap 就以 gap 为准，不要读同级的 0。
2. **分三种空**：
   - 合法空：非交易日、当日无涨停、板块无成分——`fact=[]` 且 gap 说明原因；
   - 采集失败：上游不可达 / 字段缺失——`gap` 带错误类型，**保留现场**；
   - 写坏了：DB 里有行但值是 0/占位——先查单位守卫与写入路径（见 §6）。
3. **查证据**：`RAW_STORE_DIR`（默认 `backend/data/raw`）原始响应 → 采集日志 → `daily_collection_run`/调度结果。
4. **只补缺口**：历史缺口用 `bootstrap_history` 按代码补；当日截面等下一个采集窗口。
   `stale_kline`（停牌/退市）不重试，`volume_unit_suspect` 不自动 ×100。

代码锚点：
- `backend/app/marketdata/application/collect_daily_kline.py:9-19` 头部口径 + `:150` `securities` 空直接返回 gap；
- `:193` 单位守卫（量级不对不写，报 `volume_unit_suspect`）；
- `:224` 停牌/退市按 `stale_kline` 报 gap，不无限重试；
- `backend/app/marketdata/infrastructure/eastmoney.py:168-173` `_ratio()` 缺值→0（**错误示范**，见 `reference/units.md`）。

## 5. 工作流 B：改单位 / 口径

唯一口径：**ratio**，`0.2` = 20%，`*_pct` 一律存 ratio（`docs/standards/api-contract.md` §5）。

- 解析处：百分数 `/ Decimal(100)`，保留 4 位；**不要**在 DB 层再乘回 100；
- 缺失：返回 `None` + gap，不返回 0；
- 出口：docstring/字段注释写清 ratio；前端只做 `×100 + %` 展示；
- 历史混存：`backend/scripts/normalize_pct_columns.py` 是幂等地板（`|v|>0.05` 视为百分数）。

已知存量（**不改业务代码时不要顺手清**，写进 baseline / points 即可）：
- `backend/app/marketdata/infrastructure/sina.py:120` `level.leader_change_pct` 裸百分数（`check-units` 已白名单）——待清理；
- `backend/app/trading/api/binding_routes.py:184-186` `total_pnl_pct` 出口 ×100——`api-contract` §5.2 唯一例外，待清理；
- `backend/scripts/import_from_longtou.py` **已不在仓库**（2026-11-24 删除）。旧分支若见到它，flows/sector-flow/lhb/overseas 仍是百分数，按 §5 改。

## 6. 工作流 C：加 / 换数据源

依赖方向：`domain` 定义 Port → `infrastructure` 实现 Adapter → `application` 编排，
注册进 `registry`，配置走 `settings`，降级链写 `MARKETDATA_FALLBACK_SOURCES`。

1. 复制 `backend/app/marketdata/infrastructure/template.py`；
2. 实现 Port 方法，失败抛 `DataUnavailable`（**不许**返回 0 / 空列表 / None 冒充成功）；
3. `infrastructure/registry.py` 注册，`settings` 加源名；
4. 补 `tests/test_adapter_conformance.py` 的签名/契约用例；
5. 用 `collect_daily_kline` / `sync_runner` 的真实入口跑一遍，确认 gap 能被看见；
6. 更新 `docs/data-source-inventory.md`（端点、坑）与 `docs/data-source-port.md`（若改 Port）。

六步细节与 Port 清单：`docs/data-source-adapter.md`、`docs/data-source-port.md`。

## 7. 工作流 D：补历史 / 交易日历

初始化**顺序不能换**（跳过会安静采空）：

```bash
cd backend
python -m alembic upgrade head
python -m scripts.sync_marketdata --what index          # 交易日历
python -m scripts.sync_marketdata --what float-shares   # securities 主数据 + 流通股本
python -m scripts.bootstrap_history --dry-run           # 看 codes_from
python -m scripts.bootstrap_history --years 3
```

- `--dry-run` 的 `codes_from` 必须是 `"securities"`；打印「全市场规模估算」= 主数据没落库，
  先回去跑 `--what float-shares`（`backend/scripts/bootstrap_history.py:73,89`）。
- 补指定代码：`--codes 600000,000001`；限速：`--throttle 1.2`。
- 交易日历：离线假日表 `backend/app/marketdata/infrastructure/holidays.json` +
  `backend/app/marketdata/domain/trading_days.py:is_trading_day()`；历史日期以 `index_kline` 为权威
  （`backend/app/shared/infra/calendar.py`）。**不要用「已有日线」推今天**，也不要 `-1 day`。

## 8. 门禁脚本的边界（别把它当万能）

`check-gap.py`
- 范围：`backend/app/marketdata/{application,infrastructure}`；
- 抓：`_dec/_num/_int/_float/_ratio/_to_decimal(...) or 0`、上游 `.get("price|amount|…") or 0`；
- 不抓（盲区）：`except: value = 0`、`COALESCE(x, 0)`、`get(k, 0)` 计数器、`sum(..., 0)` 初值、
  `key=lambda … or 0` 排序、其它域（analysis/trading/agent）。

`check-units.py`
- 范围：`backend/app/marketdata/infrastructure`（适配器）；跳过 `sync_repository/db_*/registry/container`；
- 抓：`*_pct` 键/参数直接来自远程 `_dec(...)`（`raw-pct`）、`*_pct` 值里 `* 100`（`pct-x100`）、
  注释写 ratio/比例但值是百分数（`comment-ratio`）；
- **不抓**：跨函数数据流、`/100` 两次、库内历史混存、非 `_pct` 命名的百分比字段。
  这些看 `scripts/points.txt`，人工核。

## 9. 常见错误

| 现象 | 根因 | 正确做法 |
|---|---|---|
| `codes`/行数是 0，脚本不报错 | `securities` 空，股票池为空 | 先 `--what float-shares`，再回补 |
| `NoTradingDayError: 交易日历为空` | `index_kline` 没采 | 先 `--what index` |
| `--dry-run` 显示「全市场规模估算」 | 读 `securities` 失败/空 | 看 `codes_from`，补主数据 |
| 页面 pct 放大 100 倍 | 存了百分数，前端按 ratio 格式化 | 解析处 `/100`，历史用 `normalize_pct_columns.py` |
| 某天 bar 缺失被当成 0 | 采集失败写 0 | 改为 gap + `stale_kline` / `fetch_failed` |
| 停牌股每天重试烧时间 | 把 stale 当失败 | 按 `stale_kline` 上报，不再重试 |
| 板块净流入恒为 0 | 新浪不提供（`net_inflow_missing`） | 先读 `level.gap`，不要当真实 0 |

## 10. 自检（交付前）

- [ ] `check-gap.py`、`check-units.py` 退出 0，新增条目解释得出来；
- [ ] 新数据源失败时抛 `DataUnavailable`，上层能看到 gap；
- [ ] 新字段的单位写进 docstring / 契约，`*_pct` 是 ratio；
- [ ] 改了口径：`docs/data-model.md`、`docs/standards/api-contract.md` 同步；
- [ ] 改完跑了对应采集/补数命令，贴真实行数与 `as_of`，不是「应该能跑」。
