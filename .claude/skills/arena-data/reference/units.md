# 单位口径（ratio / 百分数 / 金额 / 股数）

> 唯一事实源：`docs/standards/api-contract.md` §5、`docs/data-model.md`。
> 这里只补「怎么判断、看到什么要停」与仓库里的真实存量。

## 1. 唯一口径

| 概念 | 存什么 | 示例 | 说明 |
|---|---|---|---|
| 涨跌幅 / 换手率 / 占比 / 收益率 | **ratio** | `0.0159` = 1.59% | `*_pct` 字段一律如此 |
| 量比 / 封单比 / 净流入占比 | ratio（不是百分比） | `1.35` = 1.35 倍 | 字段名通常是 `*_ratio`，**不要**再 `/100` |
| 金额 | 元（Decimal） | `1234567.89` | 东财 f6/f62 等按元 |
| 股数 | 股 | `100` | 东财 volume 是「手」，适配器 ×100 |
| 科创板成交量 | 股（不 ×100） | 腾讯 f6 已是股 | `tencent.py:293` |

- 解析处：百分数 `/ Decimal(100)`，`quantize(Decimal("0.0001"))`；
- 缺失：`None` + gap，**不返回 0**；
- 出口：docstring 写清 ratio；前端只做 `×100 + %` 展示。

## 2. 仓库里的换算点（核对用）

| 位置 | 行为 |
|---|---|
| `backend/app/marketdata/infrastructure/eastmoney.py:168-173` | `_ratio()`：百分数→ratio，缺值 `Decimal(0)`（**gap 语义错**） |
| `backend/app/marketdata/infrastructure/eastmoney.py:176` | `_percent_to_ratio()`：缺值 `None`（正确版） |
| `backend/app/marketdata/infrastructure/tencent.py:287-302` | 先取百分数、缺则 `(price/prev-1)*100`，最后统一 `/100` |
| `backend/app/marketdata/infrastructure/sina.py:109-124` | 板块 `change_pct` 百分数 `/100`；缺→`Decimal(0)` |
| `backend/scripts/normalize_pct_columns.py` | `emotion_daily.premium_avg` 历史百分数→ratio，幂等地板：绝对值 > 0.05 视为百分数 |

## 3. 已知违规（存量，待清理）

1. **`backend/app/marketdata/infrastructure/sina.py:120`**
   `level.leader_change_pct = str(_dec(parts[9]))`——新浪板块行返回的是百分数，
   该字段直接以百分数进入 `level`，没有 `/100`，也**没有**被 `level.gap` 覆盖。
   前端若按 `*_pct` = ratio 解释会放大 100 倍。
   `check-units.py` 的 `raw-pct` 已把它写进 `baseline-units.txt`；清理时改成
   `/ Decimal(100)`，或删掉该字段并在 `level` 里报 `gap`。
2. **`backend/app/trading/api/binding_routes.py:184-186`**
   `total_pnl_pct = total_pnl / initial * 100`——出口百分数。
   `docs/standards/api-contract.md` §5.2 明列它是**唯一遗留例外**，未排期清理；
   改它要同时改前端，别在数据域 PR 里顺手动。
3. **`backend/scripts/import_from_longtou.py` 已不在仓库**（2026-11-24 删除）。
   历史记忆里的「flows / sector-flow / lhb / overseas 仍存百分数」现在对应
   `eastmoney.py` / `sina.py` 的解析器；旧分支若检出该文件，按本节口径重核，
   不要照旧文件名 grep 当前树。

## 4. 怎么判断一个 `*_pct` 是不是错的

1. 看**写入点**：上游是百分数（东财 fltt=2、新浪板块、腾讯 f32）就必须 `/100`；
2. 看**读取点**：库列是 `Numeric(7,4)`，正常值域 `|v| <= 0.2`（主板）；出现 `1.59` 这类值基本是百分数；
3. 看**出口**：REST/MCP 返回的 `*_pct` 必须是 ratio；前端格式化只乘一次；
4. 看**历史**：`emotion_daily.premium_avg` 在 2026-11-23 前是百分数，之后 ratio——
   跨日期对比先跑 `normalize_pct_columns.py --dry-run`。

## 5. 静态检查的边界

`check-units.py` 只扫适配器里**名字带 `_pct`** 的字典键/构造参数，且要求值直接来自
`parts[i]` / `.get()` 的解析结果；它**不追跨函数数据流**，也判不出 `/100` 两次。
所以：

- 新写/改写的解析器：按 §1 手核 + 跑脚本；
- 跨函数或库内混存：维护 `scripts/points.txt`（文件 + 符号 + 原因），让下一个人能看到；
- 不要因为脚本退出 0 就认为单位一定对。
