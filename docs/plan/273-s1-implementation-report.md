---
title: 273 S1 交付报告 —— system 组装 11 段 + rebuild_key
aliases: [273-s1-report, prompt-11-sections-delivery]
status: draft
updated: 2026-11-27
tags: [agent, prompt, listener, rebuild-key, delivery]
code_anchor: backend/app/agent/listener/prompt.py
---

# 273 S1 交付报告

> 落地设计稿 `docs/design/system-prompt-composition.md` §8-S1 的第一片（不可拆）。已在
> `origin/develop`（含 item 278 / 281 / 279 / 282 / 280）之上 rebase 完成，两个提交：
> `4d43f03` 实现 + `a3a56da` 报告。以下「来源」列指 system 段的事实从哪里来。

## 1. 11 段各自的内容来源

| 段 | 标题 | 内容来源 | 会话内可变 |
|---|---|---|---|
| `platform` | `## 平台：A股模拟盘竞技场` | 常量 `PLATFORM_SECTION`（代码内文案） | 否 |
| `who` | `## 你是谁` | `WakeContext.agent_name/agent_id/role_kind/trading_enabled` + 交付契约 `output_contract`（来自 `/agent/me`） | 否 |
| `owner` | `## 你的 owner 与账户` | `GET /agent/environment` 的 `owner` / `accounts` / `capital`（identity + trading 投影） | 否（条件段） |
| `competition` | `## 比赛` | `GET /agent/environment` 的 `contests`：`contest.prompt_text`（版本化快照）+ `contest_entry.account_id` → `capital_account.name` | 否（条件段） |
| `role` | `**角色设定**` | `/agent/me` 的 `brief/style/horizon/allowed_boards/allowed_playbooks/forbidden`（275 已切到默认账户规则） | 否（文案变更只通知） |
| `playbook` | `## 这一轮怎么打` | `EVENT_PLAYBOOKS` 按 `event_type` 取模板 + `prompt_profile.playbooks` 覆盖 | 否（取首次组装那轮的模板） |
| `capabilities` | `## 你能做什么` | `WakeContext.capabilities/trading_enabled/local_tools_allowed/allow_web`（`/agent/me`） | 否（这四项变 → 重建） |
| `tools` | `## 你能用什么工具` | 常量 + `trading_enabled`（非交易角色走 `_non_trader_tools`）；唯一会被预算裁剪的段 | 否 |
| `subscriptions` | `## 你的订阅` | `wake_policy.on / where / priority`（events 域投影，`subscribe_on` >12 条按 `域.*` 归并） | 否（快照，改订阅只通知） |
| `config` | `## 当前配置` | `/agent/me`：`role` / `playbook.name` / `additional_playbooks` / `mandate` / `max_held_orders_per_day` / `budget` / `autoexec_enabled` / `auto_level` / `can_write` + `environment.watch_count` | 否（快照） |
| `closing` | `## 收尾（必须）` | 常量 `CLOSING_RULES` | 否 |

动态段（不进 system、每轮重渲染）：`situation`、`owner_notes`；`market_stream` / `event_delta` /
`config_delta` / `capital_delta` / `handoff` 是 S2/S3 的预留键。`build_resume_sections` 现在
只发 `situation` + `owner_notes`——system 11 段一个都不重发。

## 2. `rebuild_key` 哈希了什么

`PROMPT_BUILD_VERSION = 1`，`rebuild_fingerprint(me, competition_sig)` 的 payload：

```
v / role / role_kind / trading_enabled / capabilities(sorted) / mandate /
local_tools_allowed / allow_web / owner_user_id / competition / sections(sorted) / max_chars
```

`json.dumps(sort_keys=True, ensure_ascii=False, separators=(",", ":"))` → sha256 前 12 位。

`competition_signature`（`backend/app/shared/kernel/prompt_key.py`）每场取
`contest_id / account_id / account_name / prompt_version`，按 `(contest_id, account_id or 0)`
排序后同样哈希；无 active 参赛 = 空串。

**进签名**：角色档位、交易开关、能力、mandate、本机/出网闸、owner、报名·退赛·结算·换比赛账户·
规则升版、段选择、字符预算。
**不进签名**（owner 拍板：只通知不重建）：role brief / 风格 / 持有周期、打法文案、订阅、盯盘数、
净值 / 名次 / 资金、**赛事改名**（只改展示文案）。

## 3. 旧 `"sh"` 兼容

`SessionRecord.static_hash` → `rebuild_key`，encode 键 `"sh"` → `"rk"`，CLI 裸键前缀
`"sh:"` → `"rk:"`。`decode_record`：`rebuild_key = data.get("rk", data.get("sh", ""))`——老记录存的
是静态文本哈希，与新指纹算法不同，**读出来必然不等**，于是每个存量 agent 首次唤醒重建一次会话
（一次性成本，好过让旧会话带着过期契约继续跑）。这一条写在 `session_reuse.py` 的注释里，避免
后来者当成 bug 修掉。

## 4. `prompt_golden.json` 人工 diff 结论

- `full`：开头新增 `## 平台：A股模拟盘竞技场`（4 条：模拟盘撮合 / 交易时段 / mandate 约束 /
  数据以工具为准）；`## 一、你是谁` → `## 你是谁`，且不再带 mandate 行；新增
  `## 你能做什么`、`## 你的订阅`、`## 当前配置`；`## 现在什么情况` 从第 2 段挪到**最后**
  （它现在是动态段）；`## 收尾（必须）` 随 system 前移。
- `resume`：删掉 `## 收尾（必须）` 与全部静态段，只剩「新的一轮唤醒」+（有则）`## owner 的
  持久指令（只读，不许改）`。
- `owner` / `competition` 两段在 golden 里**不出现**：审计用的 `_ctx()` 没有环境快照，
  正好验证条件段不硬凑。
- 长度（rebase 后三方对照）：`trading_held_full_context.full` = 1963（rebase 前的 develop）
  → 2658（本片单独）→ **2868**（合并结果）。正好 = 两边增量之和：本片 +695，item 278 的
  `CLOSING_RULES` 两条闭环 +210（closing 段 458 → 668）。

## 5. 门禁原始输出

```
$ python -m pytest tests/ -q
FAILED tests/test_token_budget_admin_db.py::test_agent_cost_view_404_for_missing_agent
ERROR tests/test_token_budget_admin_db.py::test_agent_cost_view_shows_measured_unmeasured_and_remaining
ERROR tests/test_token_budget_admin_db.py::test_breakdown_uses_run_day_and_only_measured_runs
ERROR tests/test_token_budget_admin_db.py::test_run_list_contains_detail_fields
ERROR tests/test_token_budget_admin_db.py::test_run_list_resolves_trigger_type_from_wake_session
ERROR tests/test_token_budget_admin_db.py::test_overview_lists_agent_with_day_usage_and_limit
1 failed, 3496 passed, 140 skipped, 16 warnings, 5 errors in 364.91s (0:06:04)
```

6 个结果同一个根因：`asyncpg.exceptions.InvalidPasswordError: password authentication failed for
user "postgres"`（本机 PG 口令与测试配置不符），单独重跑该文件 2 次同样失败 → 环境性，与本片无关。

```
$ python -m ruff check app tests
All checks passed!
$ python scripts/check_docs.py
0 error(s), 0 warning(s)
$ python -m scripts.check_changelog_monotonic
docs/changelog.md：基线 origin/develop 267 段 → 结果 HEAD 266 段（新增 1 段）
[FAIL] 合并结果里少了 2 段（append-only 文档只增不减）：
  - item 278 agenda 闭环修复
  - item 281 停用「模拟入账」加钱
```

最后一条**不是本片造成**：本 worktree 分支落后 `origin/develop`（`683cec8` item 278、
`8b9c981` item 281 未合入本分支），改动前的 HEAD 就已经是 265/267。收口时把 develop 合进来即恢复。

## 6. 剩余风险 / 衔接点

1. **与 275 账户字段的衔接**：`role` 段的允许板块/打法来自 `/agent/me`（275 已切到默认账户规则），
   `config` 段的 mandate 也来自 `/agent/me`。若某个账户做了「非默认账户」绑定，`/agent/me` 仍返回
   默认账户口径——S1 没有按「本次用哪个账户」区分，属已知口径（与本片无关，S2b 的资金变化通知会先撞上）。
2. **`watch_count` 只给计数**：明细靠 `watchlist_get`；`environment` 现在多一次 `count(*)`，成本可忽略。
3. **`playbook` 属 system**：复用的会话看到的是首次组装那轮的模板（设计稿 §3.6 既定取舍，S3 由
   `event_delta` 纠正）。
4. **老服务端**：没有两个新端点时 `owner` / `competition` 缺席、`watch_count=None` 不渲染，其余段照常；
   老 listener + 新服务端也一样（新字段被忽略）。
5. **`rules_summary` 兜底**：`prompt_text` 未绑定的老赛事退成 `contest.params` 一行摘要并标 gap；
   若服务端把 dict 塞进该键会被忽略（防 Python repr 泄漏）。
6. **未做**：S2a（`agent.config_changed` + `config_delta`）、S2b（`trading.capital_changed` +
   `capital_delta`）、S3（`situation` 拆 `event_delta` / `market_stream`）、S4（silent）、S5（本期不做）。
