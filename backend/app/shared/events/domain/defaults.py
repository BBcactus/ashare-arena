"""新 agent 建出来时的默认订阅（`wake_policy.subscribe_on`）。

为什么放在 `shared/events/domain` 而不是 `identity/application`：订阅目录
（`available_event_types`）要按它判定「这个事件是否默认订阅」，而 `shared/events`
不能反向 import `identity`（依赖单向指向 domain）。`identity.application.agents`
仍 re-export 这个名字，调用方 `from app.identity.application.agents import
DEFAULT_SUBSCRIPTIONS` 不受影响。

默认订阅的口径（`docs/agent-cycle-and-arena.md` §5）：P0 全订 + 节律 + 行情/风控 +
成交结果 + owner 指令。**用 `dict.fromkeys` 去重**——P0 自动全订已经包含
`human.directive` 等，再显式列一遍会重复，建出来的 agent 在管理端表格里会出现
两行同 pattern（item 286-S2）。
"""
from __future__ import annotations

from app.shared.events.domain.catalog import EVENT_SEVERITY

DEFAULT_SUBSCRIPTIONS: tuple[str, ...] = tuple(
    dict.fromkeys(
        [
            *(t for t, s in sorted(EVENT_SEVERITY.items()) if s == 0),
            "schedule.*",
            "market.*",
            "risk.*",
            "trading.order_filled",
            "trading.order_partial",
            "trading.order_rejected",
            "trading.order_cancelled",
            # 触发结果（执行链 §8.4）：不默认订，新 agent 就不知道「条件触发了、子单成没成」，
            # 只能靠 order_query(kind=triggers) 轮询。
            "trading.order_triggered",
            "agent.agenda_due",
            # 任务板（item 111 / S5）：只订「收到任务」，不订「任务回执」——发起方下次唤醒
            # 用 task_list 读状态，避免每条 accept/decline 再唤醒一次（100 条任务=100 次风暴）。
            "agent.task_assigned",
            # 随机主动看盘（item 265）：平台按抽签叫醒「抬头看一眼」。退订 = 长期静默
            # （临时静默仍用 budget.quiet_hours），所以默认订、`subscription_update` 可退。
            # 存量 agent 的口径由迁移 `20261241_glance01` 对齐（只补还在收听节律的活 agent）。
            "agent.proactive_glance",
            # 配置变更（item 273-S2a）：owner/管理员改了角色/打法/订阅/额度/mandate，agent 要在
            # 下一次唤醒的 `config_delta` 里看到「system 里的是旧快照」。**不可退订**（见
            # `shared.events.application.subscription.UpdateAgentSubscription`）。
            "agent.config_changed",
            # 资金变化（item 273-S2b）：本金池分配/撤回、比赛入金/报名费/奖金/退款。P1 定向事件，
            # 只投给钱变了的那一个 agent；退订等于「不想知道自己的钱」，所以默认订。
            "trading.capital_changed",
            # 09:25 开盘竞价结算：只投给在这只票上挂了竞价单的账户（payload.account_id），
            # 默认订——开盘价与「我的竞价单成没成」是当日第一笔交易事实。
            "trading.auction_settled",
            "human.directive",
        ]
    )
)
