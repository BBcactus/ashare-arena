---
title: 交易日志与反事实归因
aliases: [Trade Journal, 交易日志, 复盘, Counterfactual, 打法版本]
status: living
updated: 2026-12-24
tags: [doc/spec, domain/strategy, domain/trading]
code_anchor: [backend/app/strategy/domain/journal.py, backend/app/strategy/domain/counterfactual.py, backend/app/strategy/domain/journal_stats.py, backend/app/strategy/application/journal.py, backend/alembic/versions/20261311_trade_journal.py]
---

# 交易日志、事后反事实归因与版本化打法账本（item 634）

> 学习底座：先让 agent 能「看见 → 尝试 → 复盘 → 迭代」，把教训沉淀为可复用打法。
> **不改交易规则、不改风控阈值、不改撮合/订单/账本既有行为，不自动下单，不阻塞下单链路，不强制每笔复盘。**
> 术语以 `docs/glossary.md` 为准：**交易日志（trade journal）**、**决策当时视角**、**事后视角（post_hoc）**、**实际事实（actual）**、**打法版本（playbook version）**、**统计归因**。

## 1. 三条主轴

| 主轴 | 存哪 | 视角/口径 |
|---|---|---|
| 决策当时记录（结构化交易日志） | `trade_journal` | 决策当时知道什么（理由、假设、失效条件、计划仓位、风险点、市场特征快照、打法版本） |
| 实际事实（actual） | 从 `oms_order` / `oms_trade` / `oms_position` / `account_trades` / `kline_daily` **只读推导** | 真实成交价/数量/费用/已实现/浮动盈亏一律由后端读事实，不接受 agent 手填覆盖 |
| 事后复盘（反事实/归因） | `trade_journal_review` | **事后视角（post_hoc）**，与决策当时信息分开标注，不混进当时记录 |

打法本身沿用 `strategy` 域既有的 `playbook`（不新建平行概念）：新增 `playbook_version` 只追加不改写，旧版永久保留可追溯；`trade_journal` 记 `playbook_key + playbook_version` 关联到具体版本。

## 2. 数据模型（三张表，迁移 `20261311_trade_journal`）

- `playbook_version`：每次 `playbook` 创建/更新追加一行 `(playbook_key, version)` 快照（name/template/description/change_reason/effective_at/created_by），唯一 `(playbook_key, version)`。改版不覆盖旧快照；`playbook.version` 仍是当前版本号。删除打法只删 `playbook` 行、保留全部 `playbook_version` 快照；同 key 重建时新版本号接续该 key 历史最大值（如 v2 删除后重建从 v3 起），不撞 `(playbook_key, version)` 唯一约束也不丢旧快照。`seed_presets` 补预设打法时同事务写入 `v1` 快照（`created_by="preset"`，`ON CONFLICT (playbook_key, version) DO NOTHING` 幂等且不覆盖已有版本/快照）。迁移回填现存 playbook 的当前版本为基线。`set_shared` 不产生新版本。
- `trade_journal`：`agent_id` 归属（owner 看自己名下 agent 的日志；admin 可看全部）；`decision` ∈ `buy|sell|hold|watch`；`code`（buy/sell 必填 6 位）、`name`、`sector`、`playbook_key`、`playbook_version`（省略 key 时取当前版本；显式版本须是该 key 已存在快照，否则 422 `strategy.journal.unknown_playbook_version`）、`setup`、`reason`（必填）、`hypothesis`、`invalidation`、`plan_position_pct` (0–100)、`risk_points`、`market_snapshot`（JSONB：缺省/空 = `{"status":"unknown"}`，显式未知不当 0；给出对象则 `{"status":"provided","data":{…}}`）、`decision_at`、`order_id`（可空，须归属该 agent）、`account_id`（可空，须属该 agent；显式传 `order_id` 且省略 `account_id` 时按该订单事实里的账户回填，否则缺省默认绑定账户）。
- `trade_journal_review`：`journal_id` 唯一（二次复盘覆盖同一行），`verdict` ∈ `right|wrong|mixed|unknown`，`error_type` ∈ `entry_timing|exit_timing|position_size|risk_control|thesis_error|missed_opportunity|execution|other|NULL`，`lessons`、`tags`（≤20 个，每个 ≤32 字符）、`notes`、`horizon_days`（1–60，默认 5）、`counterfactual`（JSONB，事后反事实结果快照）、`reviewed_by`、`reviewed_at`。

## 3. 实际事实（actual）推导

`application/journal.py::_build_actual` 只读事实源（`infrastructure/journal_facts.py` 跨域只读投影）：

1. `order_id` 显式给出或记录 buy/sell 时自动在 `decision_at ±60min` 找同 agent/同 code/同 side 最近一笔订单并回写；显式 `order_id` 且省略 `account_id` 时以订单事实的账户回填 `trade_journal.account_id`（订单归属仍先校验）；找不到/未归属 → `status="unknown"` 并写 `unknown` 说明，不把缺失当 0。
2. 读 `oms_trade`（成交流水）→ `filled_qty/avg_fill_price/filled_amount/fees/filled/first_fill_date`；读 `oms_position` 与 `account_trades` 按 FIFO 推 `open_qty/open_avg_cost/realized_pnl`；`open_qty>0` 用最近日线收盘算 `floating_pnl`（`floating_pnl_basis`），缺行情则 `unknown`。持仓已清空（`open_qty==0`，例如买入后全部卖出）或账户只有卖出流水时，`open_avg_cost` 保持 `null`、`floating_pnl=0.0`，不参与浮盈计算也不因 `round(None)` 报错；只有卖出流水（无法配出历史成本）时 FIFO 标 `trade_history_insufficient` 进 `unknown`，已实现盈亏只按可配对部分计。
3. 任何缺数据都写 `unknown[]` 说明；`filled=False` 时费用/成交额不是「0 笔成交」的等价事实，而是未成交订单的 0，`filled` 标志区分。

## 4. 事后反事实（post_hoc counterfactual）

`domain/counterfactual.py::compute_counterfactual` 纯函数，输入 `decision/decision_at/code/bars/actual_fill_price/actual_fill_date/horizon_days`：

- 参考价：有实际成交价 → `actual_fill` 口径（原价，另算 `slippage_pct` 与决策日收盘差）；无成交 → 决策日后首根日线开盘价（`next_open`），若窗口内 `adj_*` 齐全用前复权口径，否则退回原价并在 `price_basis` 标注。
- 窗口：从参考日往后取 `horizon_days` 根日线；不足 → `status="partial"` 并写 `window_incomplete`，完全无数据 → `status="unknown"` 并写 `unknown` 原因，不臆造。
- 输出 `max_favorable_excursion_pct`（最大浮盈）、`max_adverse_excursion_pct`（最大浮亏）、`continue_hold_return_pct`、`end_close`、`return_pct`；`sell` 追加 `avoided_pct`（规避跌幅），`watch` 追加 `opportunity_return_pct` / `would_have_gained`。
- 所有百分比字段单位是**百分点**（`5.0` = +5%），与前端 `pctText` 一致；`perspective="post_hoc"` 与 `note` 恒带「事后视角：决策当时不可知」。

## 5. 统计归因

`domain/journal_stats.py::aggregate_journal_stats`：按 `setup|playbook|playbook_version|market_stage|sector|code` 分组汇总 `count/decided/wins/losses/flats/unknown_outcome_count/win_rate/avg_win_pct/avg_loss_pct/payoff_ratio/expectancy_pct/fees_total/filled_amount_total/fee_impact_pct/avg_slippage_pct/max_drawdown_pct/cash_opportunity_cost_pct/cash_opportunity_count/sample_status/note`。
样本门槛 `min_sample`（默认 5）：`decided < min_sample` → `insufficient`（note 写明样本不足）、`< 2×min_sample` → `preliminary`、否则 `ok`；摘要首行与每行都带样本状态，**不把 1–2 笔当结论**。未知收益不按 0 计（`notes` 提示）；空样本返回空组与行动摘要。分组数超过 `MAX_GROUPS`（50）时 `groups` 只返回前 50 组、`group_count` 为返回组数；但摘要里的总组数、有效结果数、样本不足组数、无结果条数都按**截断前全量分组**统计，并在摘要末尾明确写「分组超过 50 个：共 N 组，仅返回前 50 组…汇总数字按全部 N 组统计」。`journal_stats` 默认最多 2000 条日志；统计只批量读取轻量摘要（`JournalFactsPort.actual_briefs`，按订单 ID 分批查询 `oms_order`/`oms_trade` 与归属关系，一次调用），不逐条重算完整 `actual`，避免大样本下 N+1 串行查询。

## 6. 权限与归属

- agent 凭证：只能写/读 `agent_id == 自己` 的日志；跨 agent 写 403 `strategy.journal.forbidden_agent`、缺 agent_id 403 `strategy.journal.forbidden`；列表只返回自己的。复盘同样按可见性校验（不可见 404 `strategy.journal.not_found`，不泄露存在性）。
- 用户 JWT（owner）：可为自己名下 agent 记录/查看/复盘（body 需 `agent_id`，缺 422 `strategy.journal.agent_required`，非自己 agent 403 `strategy.journal.agent_not_owned`）；列表可按自己 agent 过滤，不传只返回自己用户下。
- admin：可代任意已存在 agent 记/看/复盘（agent 不存在 422 `strategy.journal.agent_not_found`），可按 `agent_id` 过滤或看全量。
- 列表/统计/详情读取后均按同一可见性范围过滤；`order_id` 不归属 422 `strategy.journal.order_not_owned`，`account_id` 不归属 403 `strategy.journal.account_forbidden`。

## 7. 接口与工具

REST（`docs/api-reference.md`）：`GET /api/v1/strategy/playbooks/{key}/versions`、`POST/GET /api/v1/strategy/journal`、`GET /api/v1/strategy/journal/{journal_id}`、`POST /api/v1/strategy/journal/{journal_id}/review`、`GET /api/v1/strategy/journal/stats`。列表返回 `{items,count,total,reviewed_total,pending_total,limit,offset,has_more}`：`total`/`reviewed_total`/`pending_total` 为过滤后全量口径（服务端 `count_reviewed` 统计），不受 `limit` 截断；用户端「我的」日志卡三类计数直接取它，不能拿第一屏 `items` 数已复盘。
MCP（`docs/mcp-tools.md` §五之四）：`journal_add`、`journal_list`、`journal_get`、`journal_review`、`journal_stats`、`playbook_versions`。
前端：`/me/journal`（用户侧只读列表 + 统计归因摘要 + 详情三块「当时记录 / 实际事实 / 事后复盘」）；`/me/playbooks` 编辑框可填 `change_reason` 并可查看版本历史；admin-v2 `/admin-v2/strategy?tab=journal` 只读。

## 8. 关键口径

- 没有数据就显式 `unknown` / `null` / gap，**不当 0、不编造**；「未记录」和「值为 0」是两回事。
- 实际成交事实只从订单/成交/持仓表读，不让 agent 填覆盖；不自动下单、不改订单/风控/撮合。
- 允许未成交/观望记录，不强制每笔填写复盘；记录与复盘是 append/upsert 的数据，不阻塞任何现有下单链路。
- 旧版打法保留可追溯，不原地覆盖。
