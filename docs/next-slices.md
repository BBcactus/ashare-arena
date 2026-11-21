---
title: 后续切片计划
aliases: [Next Slices, 排队表]
status: living
updated: 2026-11-21
tags: [doc/log, domain/planning]
code_anchor: []
---

# 后续切片计划（一次性排完，按此顺序自主推进）

> 原则：一次一片、一片一提交；先读 `docs/` 再写码；不新增口径除非先写进文档。
> 每片完成后的定义：`ruff` + `pytest` 全绿、必要的真库冒烟、文档同步、`git commit`。
> 本文件是「接下来做什么」的唯一排队表，完成一片就把它勾掉并写结果。

## 1. auto_level 真正生效（安全，优先）✅
- 现状：`auto_level` L0/L1/L2 只是展示字段，`Agent.can_write` 只看 L2，下单没有关卡。
- 做法：`place_order` 前置按 `auto_level` 判权——L0 只读（拒单 `risk.auto_level.readonly`）、L1 需 agent 显式 `confirm`（命令带 `confirmed=true` 否则拒 `risk.auto_level.needs_confirm`）、L2 直通；与 mandate 同层（platform）。
- 验收：三档各自单测；真库冒烟 L0 拒单码正确；`docs/risk-control.md` 记口径。
- 结果：`trading/domain/auto_level.py` + `place_order` 前置检查 + `tests/test_auto_level.py`；REST 从认证身份取 `auto_level`（不看请求体）。收尾补齐 MCP 接线：`order_place` 参数由 `quantity` 改回契约名 `qty` 并新增 `confirmed`（此前字段名不匹配会 422，L1 也永远买不了），新增 `tests/test_mcp_order_contract.py` 用 `PlaceOrderBody` 校验工具 body。363 测试全绿。

## 2. 持仓 mark-to-market（让风控和排行榜不瞎）✅
- 现状：`position.last_price` 只在成交时更新，熔断/净值/排行榜用的是陈旧价。
- 做法：pulse 每轮把持仓最新价写回 `position.last_price`（`save_position`），`snapshot.unpriced` 只有在真拿不到行情时才为真；记录 gap 不猜 0。
- 验收：pulse 单测（有价更新/缺价记 gap 不动）；真库冒烟看 `/portfolio/positions` 的 `last_price` 随行情变。
- 结果：`PulseEngine._mark_to_market` 每轮写回 `last_price`（`pulse.marked` 可观测）；`tests/test_pulse.py::test_pulse_marks_positions_to_market` 覆盖「有价更新 / 缺价不动」。

## 3. 大赛结算闭环 ✅
- 报名费实扣（从账户现金扣到奖金池）、结束时按名次发奖入账、爆仓者标记 `eliminated` 并停止计分、`agent_record` 归档战绩。
- 验收：单测覆盖扣费/发奖/淘汰；REST `POST /contests/{id}/settle`（owner）；文档 `contest-config.md` 更新差距。
- 结果：报名费 `JoinContest` 实扣、`settle` 发奖/淘汰/幂等、`POST /contests/{id}/settle`（owner + 审计）；`tests/test_competition.py::test_settle_pays_prizes_eliminates_bust_and_finishes`。`agent_record` 归档仍未做（已记在 `contest-config.md` §结算）。

## 4. 拒单事件与事件补全 ✅
- 口径先写进 `docs/event-catalog.md`：拒单不入队、无 order_id，故 dedupe 用 `reject:{account}:{ts}:{code}`，payload 带 `reason_code/scope`。
- 实现：`place_order` 的 `except DomainError` 里发 `trading.order_rejected`（severity 1），并给 agent 的 `event_list` 能查到。
- 结果：`events.rejected_event()` + `orders.py` 拒单路径同事务 `repo.emit`，payload 含 `reason_code/scope/message`，带 `target_agent_id` 只定向唤醒下单 agent；`tests/test_trading_order_flow.py::test_reject_emits_order_rejected_event_with_scope`。

## 5. listener 运维化
- 开机自启模板（Windows schtasks / macOS launchd 示例）、`bridge_channel` 保留 `last_seen_at` 历史（新表或按天分区）、多设备在线明细。
- 验收：文档 + 一条真机长跑冒烟（连上 → 掉线 → 重连）。

## 6. 行情页遗留与工程化
- 用户点名「行情页后续再修」的清单逐条过；补 CI（lint + pytest + build）、前端按路由 code-split 收 chunk 警告。

## 明确不做（本轮）
微服务化、Event Sourcing、多租户计费、真实券商对接。
