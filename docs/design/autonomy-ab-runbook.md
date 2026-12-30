---
title: 自主化 A/B 实验与基线报告操作手册
aliases: [autonomy-ab-runbook, 自主化AB实验, 自主化实验手册]
status: implemented
updated: 2026-12-30
tags: [domain/agent, doc/runbook, doc/design]
code_anchor: [backend/app/agent/application/autonomy_experiment.py, backend/app/agent/application/autonomy_experiment_report.py, backend/app/agent/api/experiment_routes.py, backend/scripts/autonomy_baseline_report.py]
---

# 自主化 A/B 实验与基线报告操作手册（Phase 5）

本手册对应《自主成长型 Agent 实施计划》Phase 5，配套实现位于 `backend/app/agent/application/autonomy_experiment.py`、`autonomy_experiment_report.py`、`backend/app/agent/api/experiment_routes.py` 与 `backend/scripts/autonomy_baseline_report.py`。

## 1. 分组语义

| 分组 | 行为 |
|---|---|
| `control` | 旧机制：强制 `autonomy_promise_gate_enabled=true`、`autonomy_contest_prescriptions_enabled=true`。prompt 注入未结动作/比赛策略处方，`wake_done` 未结承诺仍可能返回 409。 |
| `treatment` | 新自主机制：两个 flag 取全局 settings 默认（Phase 1 默认均为 `false`）。prompt 不注入上述平台指导段，`wake_done` 不因未结承诺阻断。 |
| 未分配 / `inactive` | 使用全局 settings 默认值。 |

分组按 `(experiment_key, agent_id)` 唯一，重复分配会幂等更新 `arm/status/notes/updated_at`；回滚只停用并保留历史，不物理删除。

## 2. 分配与回滚

管理接口沿用现有管理员认证与权限：读 `agent:agent:read`，写 `agent:agent:write`，写操作落审计。

```bash
# 单个分配
curl -X POST "$BASE/api/v1/admin/autonomy-experiments/autonomy_v1/assign" \
  -H "Authorization: Bearer <admin-token>" -H "Content-Type: application/json" \
  -d '{"agent_id":"<uuid>","arm":"control","notes":"baseline cohort"}'

# 批量分配（也支持 assignments 为 {"<uuid>":"treatment"} 的映射）
curl -X POST "$BASE/api/v1/admin/autonomy-experiments/autonomy_v1/assign" \
  -H "Authorization: Bearer <admin-token>" -H "Content-Type: application/json" \
  -d '{"assignments":[{"agent_id":"<uuid-1>","arm":"control"},{"agent_id":"<uuid-2>","arm":"treatment"}]}'

# 查看当前生效分组（include_inactive=true 可看历史停用行）
curl "$BASE/api/v1/admin/autonomy-experiments/autonomy_v1/assignments" \
  -H "Authorization: Bearer <admin-token>"

# 回滚全部或指定 agent：status 置为 inactive，恢复全局默认
curl -X POST "$BASE/api/v1/admin/autonomy-experiments/autonomy_v1/rollback" \
  -H "Authorization: Bearer <admin-token>" -H "Content-Type: application/json" \
  -d '{"agent_ids":["<uuid-1>"]}'

# Agent 自己或 owner 只读查询（不暴露敏感数据）
curl "$BASE/api/v1/agents/<agent_id>/autonomy-experiment" \
  -H "Authorization: Bearer <agent-key-or-owner-token>"
```

建议先把现有 agent 尽量均衡分入 `control` 与 `treatment`，并冻结分组直到评估窗口结束；中途改动需记录操作审计与窗口切分。

## 3. 运行基线/分组报告

### 3.1 CLI（在 `backend/` 下）

```bash
# 冒烟：不连库，只校验参数
python -m scripts.autonomy_baseline_report \
  --experiment-key autonomy_v1 --since 2026-12-01T00:00:00+08:00 --until 2026-12-31T00:00:00+08:00 --dry-run

# 完整 JSON 报告（使用当前服务配置的 DATABASE_URL 等环境变量）
DATABASE_URL="<db-url>" python -m scripts.autonomy_baseline_report \
  --experiment-key autonomy_v1 \
  --since 2026-12-01T00:00:00+08:00 --until 2026-12-31T00:00:00+08:00 --json > report.json
```

不加 `--json` 时输出按 arm 分组的可读摘要。`--since/--until` 为 ISO 8601，窗口按 `[since, until)` 语义查询；不传则覆盖全量历史。

### 3.2 HTTP

```bash
curl "$BASE/api/v1/admin/autonomy-experiments/autonomy_v1/report?since=2026-12-01T00:00:00%2B08:00&until=2026-12-31T00:00:00%2B08:00" \
  -H "Authorization: Bearer <admin-token>"
```

返回顶层字段：`experiment_key`、`window`、`generated_at`、`flags`、`sample_sizes`、`by_arm.{control,treatment}`、`metrics`、`definitions`、`warnings`。

## 4. 指标定义与限制

- **样本**：`sample_sizes` 为 active 分组 agent 数；历史行为不会自动回填到分组，因此分组前的历史数据**只能作为全局基线**，不能当作随机对照实验（RCT）。
- **活跃度**：区间内 `run_record.started_at` 的 run 数、`wake_queue.created_at` 的 wake 数与 done 数；自驱唤醒按 event `origin=agent:<id>` 或 `origin=scheduler` 且事件类型 `agenda_due/proactive_glance/schedule.*` 统计；`self_directed_artifacts` 为区间内新建的 `agenda_item/plan/note/watch_item/utterance_action` 数。均为可观测代理指标，不是完整内部思考次数。
- **平台指导性注入占比**：`run_prompt.used=true` 且正文非空为分母；正文含「比赛策略处方」或「未结动作与承诺」标题为分子；同时输出 `agent_context_delivery` 中对应 `item_kind` 的投递行数。`run_prompt` 正文约 30 天后清理，超期窗口会低估，需结合 delivery ledger 与审计核对。
- **未结承诺阻塞**：查 `audit_log` 中 `result=rejected` 且 action/detail 指向 `wake.unclosed_promises` 的区间记录；另报当前 open 的 `kind='promise'` 草稿存量。当前 `wake_done` 冲突路径不写审计，所以 `unclosed_promise_blocks` 通常为 0，不能单独据此断言没有阻塞，应结合访问日志/409 指标。
- **交易与风险**：`oms_trade` 区间成交笔数、买卖笔数、成交额、涉及 agent 数；账户指标是**当前快照**（非归档账户的现金占比与持仓市值占比，低仓阈值 `<20%`）；收益优先取区间内 `leaderboard_snapshot` 中每个 agent 最新 `trade_date` 的 `return_pct` 均值，无榜单时回退到当前账户 `equity/initial_capital-1` 并标注 `return_basis`；最大回撤仅在榜单至少两个净值点时计算，样本不足为 null。
- **风格多样性**：存在 Phase 3 的 `agent_style_snapshot` 表时统计其行数与覆盖 agent 数；本基线无该表时用 `agent.role` 分布作为代理并写入 warnings。该降级口径不能替代正式风格指纹。
- **警告**：报告会在 `warnings` 中标注缺失表、空样本、正文缺失/清理、回退收益口径、审计缺失等情况；阅读结论时必须同时查看 `warnings` 与样本量。

## 5. 建议验收流程

1. 先跑全量基线报告，记录当前状态（历史未分组数据仅作基线）。
2. 分配 `control` / `treatment` 并冻结名单，至少观察一个完整评估窗口。
3. 窗口结束后分别拉取 `report` 与 CLI JSON，核对样本量、warnings、treatment 指导性注入占比是否趋近 0、未结承诺阻塞与草稿存量、风险与收益差异。
4. 若验收通过，保持全局默认新机制（两个 flag 默认 `false`）并归档报告；若需回滚，调用 `rollback` 停用分组或切回显式 `control`，保留全部审计与历史分组。

## 6. 测试与验证

```bash
cd backend
ruff check app/agent/application/autonomy_experiment.py \
  app/agent/application/autonomy_experiment_report.py \
  app/agent/api/experiment_routes.py scripts/autonomy_baseline_report.py tests/test_autonomy_experiment.py
ARENA_TEST_DATABASE_URL="<test-db-url>" python -m pytest tests/test_autonomy_experiment.py \
  tests/test_utterance_actions.py tests/test_prompt_layering.py tests/test_mcp_tools_inventory.py -q
```
