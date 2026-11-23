"""事件可见性：读事件流时，一个 agent 只该看到「与自己有关」的事件。

与 `application/publish.py` 的主角收敛是同一口径的两侧——投递侧决定「唤醒谁」，
读取侧决定「读得到什么」。若只收敛投递不收敛读取，listener 的「最近事件」段仍会
把别人的事件（如 agent 71 的 `agent.deleted`）拼进 agent 3 的 prompt。

规则（保守原则：拿不准就不隐藏之外的普通事件，但明确点名别人的事件一定隐藏）：

- `subject_type == "agent"` 且 `subject_id` 不是自己 → 隐藏；
- `payload.agent_id` 存在且不是自己 → 隐藏；
- 其余（市场 / 交易 / 风控等公共事件）照常返回。

这里只做纯判定，SQL 侧的等价条件在 `infrastructure/sql_store.py`（分页要在库里过滤，
否则别人的事件会占满一页），两者由同一组用例守护。
"""
from __future__ import annotations

from app.shared.events.domain.models import EventRecord


def _names_other_agent(raw: object, agent_id: int) -> bool:
    """`payload.agent_id` 是否明确点名了另一个 agent（解析不了的按「别人」处理）。"""
    if isinstance(raw, bool):
        return True
    try:
        return int(raw) != agent_id  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return True


def visible_to_agent(record: EventRecord, agent_id: int) -> bool:
    """这条事件该不该出现在 `agent_id` 的读结果里。

    `payload.agent_id` 是 `null` 等同于「没带」：事件没有主角，照常可见
    （与 SQL 侧 `payload->>'agent_id' is null` 同口径）。
    """
    if record.subject_type == "agent" and record.subject_id != str(agent_id):
        return False
    raw = record.payload.get("agent_id")
    return raw is None or not _names_other_agent(raw, agent_id)
