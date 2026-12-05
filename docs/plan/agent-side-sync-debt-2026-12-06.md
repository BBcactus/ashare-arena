---
title: Agent 侧同步欠账盘点（2026-12-06）
aliases: [agent-side-sync-debt, agent 侧同步欠账]
status: draft
updated: 2026-12-06
tags: [doc/plan, domain/agent, doc/prompt]
code_anchor: [backend/app/agent/listener/prompt.py, backend/app/identity/api/install_docs.py, backend/app/identity/api/SKILL.md, docs/risk-control.md]
---

# Agent 侧同步欠账盘点（2026-12-06）

> 与 [前端同步欠账盘点](frontend-sync-debt-2026-12-06.md) 并列：后端能力已经在跑，但
> agent 拿到的是旧的 prompt / skill / 工具描述，行为就会跟平台实际能力脱节。
> 口径：只认已落到 `origin/develop` 的能力；`mcp` 侧以工具描述与 prompt 是否提到为准。

## 一、本次已补

| 能力 | 后端落点 | 之前 agent 侧看到什么 | 本次改动 |
|---|---|---|---|
| 非交易日显式化 | `backend/app/marketdata/domain/trading_days.py:119`（`market_session`） | 非交易日只有「（休市）」或「（国庆休市）」，要靠 agent 自己推断今天不能下单 | `backend/app/agent/listener/prompt.py` 的 `WakeContext` 新增 `is_trading_day`；`_now_text` 在非交易日渲染「（休市·非交易日，不能下单）」；`backend/app/agent/listener/daemon.py` 与 `backend/app/agent/application/prompt_snapshot.py` 都传 `market_session(now).is_trading_day`（服务端快照路径同样生效） |
| 原生保护单（OCO） | 2026-12-03 `b8debf9b`；`docs/trading-engine.md` §4.1、`docs/mcp-tools.md:52` | prompt 能力段写「平台没有条件单，也不会替你自动下单或砍仓」；`install_docs` 与 SKILL 写「没有条件单 / 服务端自动单」 | `order_place(protect=...)` 仅 **BUY** 可绑，成交后触发引擎自动发平仓卖单，一腿触发另一腿撤，`order_query(kind="triggers")` 看状态；SELL 不能挂。三处文案已同步，`docs/risk-control.md` 的止损语义也加了口径说明 |
| 7%/10% 监控提醒链的边界 | `backend/app/system/domain/pulse_rules.py:71` | 与保护单混在一起，容易被理解成「开自动执行就会代砍」 | 文案改为「监控提醒是另一件事，不等于 `protect` 自动平仓」 |

`session_label`（时段）本身早在 listener 1.2.5 就有：`backend/app/agent/listener/daemon.py:1061`、
`backend/app/agent/application/prompt_snapshot.py:95` 传入，`prompt.py` 的 `_now_text` 拼进「现在」行。
本次把 `is_trading_day` 一并传下去，旧 listener（< 1.2.10）本地唤醒仍只有「休市」两个字；
服务端生成快照的路径不受 listener 版本影响。

## 二、存量欠账清单

优先级：P0 = owner 已点名/会导致错误动作；P1 = 有使用场景但要改多文件或引导升级；P2 = 文案/速查小补。

| 后端能力 | 后端落点 | agent 侧现状（prompt/skill/mcp） | 是否要补 | 优先级 |
|---|---|---|---|---|
| 非交易日 `is_trading_day` | `trading_days.py:119` | 已补显式文案；老 listener 不传时仍只有「休市」 | 已补；升级提示见下 | P1 |
| 原生 OCO `order_place(protect)` | `backend/app/trading/application/protection.py`、`docs/trading-engine.md` §4.1 | 三处文案原来都写「没有条件单」，已改 | 已完成 | — |
| `memory_search` 工具 | `backend/app/agent/api/mcp_server.py:2346` | 工具清单由服务端动态下发，prompt 记忆段已提；无需改 | 无需 | — |
| `news_get` 关键词 `q` / `url` / `severity` | `backend/app/agent/api/mcp_server.py:1240` | 工具描述已写 `q` 与返回字段 | 无需 | — |
| agent 级联网开关 | `backend/app/agent/domain/web_gate.py`、`backend/app/identity/api/user_routes.py:858` | prompt「出网」行按开关渲染「可出网 / 不可出网」 | 无需 | — |
| `speed_get` / `sector_speed_get` | `backend/app/agent/api/mcp_server.py:1056`、`:1082` | 工具描述有，SKILL 场景速查没有对应条目 | 可补 SKILL 一行 | P2 |
| 订阅 `where` 正则/子串 | 订阅用例；模板 `backend/app/agent/listener/workspace_files.py:152-160` | AGENTS.md 模板讲了写法；prompt 没列「哪些事件支持过滤」 | 观察，等真实误用再补 | P2 |
| `schedule.trading_review` 复盘节律 | `backend/app/shared/events/domain/catalog.py:26`；`prompt.py:201`、`:1919` | prompt 有「交易复盘」专门段和格式说明 | 无需 | — |
| `schedule.housekeeping` | `catalog.py:20`；`prompt.py:1883` | prompt 有记忆整理段 | 无需 | — |
| 默认订阅覆盖新节律事件 | `backend/app/shared/events/domain/defaults.py` | 新事件默认进 `schedule.*` 订阅 | 无需 | — |
| 工具清单动态渲染 | `frontend/src/components/agents/agent-tools-panel.tsx`（前端只是展示层） | agent server 新增工具即出现在清单 | 无需 | — |

## 三、升级与验证

- `backend/scripts/check_listener_version_bump.py` 要求 listener 包内改动必须 bump，
  本次 `backend/app/agent/listener/__init__.py` 从 1.2.9 → 1.2.10。
- 回归：`backend/tests/test_prompt_session_label.py`（新增休市/节日/交易日三例）、
  `backend/tests/test_agent_prompt_audit.py`（golden 已按新句重生成对应片段）。
- 旧 listener 的风险是**本地唤醒**缺「非交易日」提示；平台事件唤醒走 `prompt_snapshot`，
  一直带 `market_session`，不受影响。给 owner 的升级口径：listener ≥ 1.2.10。

## 四、剩余风险

- golden 是按旧句逐字替换新句（6 处），不是整份重生成；`pytest test_agent_prompt_audit.py`
  能兜住字节差异。
- 根 `CLAUDE.md` 的约束速查行「止损止盈是提醒非自动砍仓」已按新能力改写，但其他文档若还有
  同一句旧话，遇到时按 `docs/risk-control.md` 新口径处理。
