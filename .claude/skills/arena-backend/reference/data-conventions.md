# 时间 / ratio / 缺数据

> 正文：`docs/time-semantics.md`、`docs/standards/time.md`、`docs/standards/api-contract.md` §5。
> 本页只列「写代码时最容易错的三处」。

## 时间

- 唯一出口：`app/shared/kernel/time.py`
  - `now_utc()` — 存库的时点
  - `now_cn()` — 北京时区的「现在」
  - `to_cn(dt)` / `to_beijing_iso(dt)` — 出 API 的统一格式
  - `trade_date_of(dt)` — 由时间得交易日
  - `combine_cn(date, time)` — 拼北京时区日期时间
- **「昨天」走交易日历**，不用 `-1 day`（节假日 / 周末会错）。
- 三对齐：交易日对齐 / 时点对齐 / 采集对齐，见 `docs/time-semantics.md`。
- 双时间戳：`as_of`（数据本身的时点，来自源）+ `ingested_at`（我们采集到的时刻）。
  两个都不能省；回测防未来函数靠 `as_of`。

## ratio

- 单位：**0.2 = 20%**，列类型 `Numeric(7,4)`。
- 前端展示走 `formatRatioPct` / `ratioToPercent`，别手写 `* 100`。
- **列名带 `_pct` 也可能存 ratio**（如 `zt_pool.turnover_pct`、`candidates.turnover`），
  看 `docs/standards/api-contract.md` §5 的对照表，别按名字猜。
- 历史库曾用百分数原值（`Numeric(9,2)`），迁移 `20261211_candidates_ratio` 已 ÷100 回填；
  新增列一律 ratio。

## 缺数据

- 缺就写 `gap`（并在 `evidence` 里说明缺什么），**不要当 0**。
- 空结果约定见 `docs/data-source-adapter.md`「空结果约定」。
- 采集失败写 gap 记录，不要静默跳过（否则「没数据」和「数据是 0」长得一样）。

## 自检

- [ ] 时间只从 `app.shared.kernel.time` 出
- [ ] 「昨天 / 上一交易日」走交易日历
- [ ] 新列 ratio 是 `Numeric(7,4)`，前端用 `formatRatioPct`
- [ ] 缺数据写 gap，没当 0
- [ ] 双时间戳都在
