"""跨域清库：把一个用户连同他的 agent / 账户 / 会话从库里真正抹掉。

**为什么用裸 SQL**：这些表分属 identity / agent / trading 三个领域，identity 的
基础设施不能 import 它们的 ORM 模型（依赖方向会反过来）。代价是表名清单硬编码，
`backend/tests/test_admin_user_delete.py` 会拿真实 schema 对一遍，漏表就红。

**删什么、不删什么**：
- 删：`principal` 及其 `apikey / pairing_code / principal_session`、名下 `agent` 及其
  desk / note / agenda / plan / wake / 会话 / 桥接通道 / 记忆、`capital_account` 及其
  空订单、绑定与日权益快照、用户自己的 `chat_room` 与附件、`user_account`，以及
  P2-4 补齐的用户侧数据：`notification`（收件人 `recipient_user_id = :uid`，正文/
  payload 里内嵌的 agent_id 快照一并清）、`channel_identity`（`user_id = :uid`）、
  `channel_binding` / `channel_link_code`（按 owner 与指向本用户名下 agent/room 的
  `target_kind/target_id` 清，非 `*_agent_id*` 列的 agent 引用）、本金池流水
  `capital_transfer`（随 `user_capital` / 账户一起清，避免留下悬空 principal/account）。
- 不删：`event`（事件中枢是 append-only 的流水，删了会断审计链）、`audit_log`
  （同样 append-only，留着才能回答「谁在什么时候删了这个号」）。他人房间里的
  `chat_room_message`（含本用户名下 agent 发的）是房间资产，保留历史 `sender_id` /
  `mentions` / `recalled_by`（见 `shared.agent_purge.domain.RETAINED_AGENT_TEXT_REFERENCES`）；
  用户自己名下房间的消息随 `chat_room` 一并删。
- 成交 / 持仓 / 资金流水 / 比赛报名**不允许出现在这里**：`DeleteUser` 会先拦下，
  这类用户只能停用。
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.application.admin_users import UserFootprint

# 账户挂在 principal 上，而 principal 有两种：用户本人，以及每个 agent 自己的 principal
# （比赛/个人账户走 `ensure_personal_account(agent.principal_id)`）。只按用户 principal
# 查会漏掉 agent 名下的账户，删号时就留下孤儿账户和看不见的成交。
_PRINCIPALS = (
    "(select principal_id from agent where owner_user_id = :uid union select :pid)"
)

_FOOTPRINT_SQL = f"""
select
  (select count(*) from agent
     where owner_user_id = :uid) as agents,
  (select count(*) from capital_account
     where principal_id in {_PRINCIPALS} and archived_at is null) as accounts,
  (select count(*) from oms_order
     where agent_id in (select id from agent where owner_user_id = :uid)) as orders,
  (select count(*) from oms_trade
     where account_id in (select id from capital_account where principal_id in {_PRINCIPALS})) as trades,
  (select count(*) from oms_position
     where account_id in (select id from capital_account where principal_id in {_PRINCIPALS})) as positions,
  (select count(*) from oms_ledger
     where account_id in (select id from capital_account where principal_id in {_PRINCIPALS})) as ledger,
  (select count(*) from contest_entry
     where agent_id in (select id from agent where owner_user_id = :uid)) as entries
"""

_AGENTS = "select id from agent where owner_user_id = :uid"
_ACCOUNTS = f"select id from capital_account where principal_id in {_PRINCIPALS}"
_ROOMS = "select id from chat_room where owner_user_id = :uid"
_MESSAGES = "select id from chat_message where agent_id in (select id from agent where owner_user_id = :uid)"
_ROOM_MESSAGES = (
    "select id from chat_room_message where room_id in "
    "(select id from chat_room where owner_user_id = :uid)"
)
_CONVERSATIONS = "select id from agent_conversation where agent_id in (select id from agent where owner_user_id = :uid)"


def _by_agent(table: str) -> str:
    return f"delete from {table} where agent_id in ({_AGENTS})"


# 顺序有约束：子表在前（附件→消息、事件→会话、绑定→账户），主体最后。
_PURGE_SQL: tuple[str, ...] = (
    # 队列项是运行时状态：先于 chat_message / chat_room 清掉（无 FK，但 room_id 删后成孤儿）
    (
        "delete from chat_queue_item where agent_id in (select id from agent where owner_user_id = :uid)"
        " or room_id in (select id from chat_room where owner_user_id = :uid)"
    ),
    f"delete from dm_attachment where message_id in ({_MESSAGES})",
    f"delete from chat_message where agent_id in ({_AGENTS})",
    f"delete from chat_room_attachment where message_id in ({_ROOM_MESSAGES})",
    f"delete from chat_room_message where room_id in ({_ROOMS})",
    f"delete from chat_room_member where room_id in ({_ROOMS}) or agent_id in ({_AGENTS})",
    # P2-4：非 `*agent_id*` 列的 agent 引用 / 用户侧渠道与通知数据（无 FK，主体删前清）。
    # channel_binding / channel_link_code 要在删 chat_room / agent 之前算目标子查询。
    (
        "delete from channel_binding where owner_user_id = :uid"
        " or (target_kind = 'agent' and target_id in"
        " (select id::text from agent where owner_user_id = :uid))"
        " or (target_kind = 'room' and target_id in"
        " (select id::text from chat_room where owner_user_id = :uid))"
    ),
    (
        "delete from channel_link_code where user_id = :uid"
        " or (target_kind = 'agent' and target_id in"
        " (select id::text from agent where owner_user_id = :uid))"
        " or (target_kind = 'room' and target_id in"
        " (select id::text from chat_room where owner_user_id = :uid))"
    ),
    "delete from channel_identity where user_id = :uid",
    "delete from notification where recipient_user_id = :uid",
    "delete from chat_room where owner_user_id = :uid",
    f"delete from agent_conversation_events where conversation_id in ({_CONVERSATIONS})",
    f"delete from agent_conversation where agent_id in ({_AGENTS})",
    _by_agent("run_record"),
    _by_agent("agent_record"),
    # P2-5 补齐的 agent 私有数据/行为表（没有到 agent 的 FK，删 agent 前显式清）
    _by_agent("run_prompt"),
    _by_agent("agent_memory_file"),
    _by_agent("agent_output"),
    _by_agent("agent_config_request"),
    # 2026-12 新增 agent 引用表：日志评审先于日志，策略规则先于试验预算（规则版本引用预算）。
    # 策略规则级联版本/信号/门槛/影子/成交/持仓；试验预算级联生命周期事件/成交归属分片。
    _by_agent("trade_journal_review"),
    _by_agent("trade_journal"),
    _by_agent("strategy_rule"),
    _by_agent("trial_budget"),
    _by_agent("agent_capability_upgrade"),
    _by_agent("trade_rule"),
    _by_agent("leaderboard_snapshot"),
    _by_agent("news_batch_event"),
    f"delete from screen_request where agent_id in ({_AGENTS}) or user_id = :uid",
    f"delete from agent_task where from_agent_id in ({_AGENTS}) or to_agent_id in ({_AGENTS})",
    f"delete from chat_dm_read where agent_id in ({_AGENTS}) or principal_id in {_PRINCIPALS}",
    _by_agent("wake_queue"),
    _by_agent("wake_policy"),
    _by_agent("subscription_skip"),
    _by_agent("desk"),
    _by_agent("note"),
    _by_agent("agenda_item"),
    _by_agent("plan"),
    _by_agent("watch_item"),
    _by_agent("agent_model_selection"),
    _by_agent("bridge_channel"),
    f"delete from pairing_code where agent_id in ({_AGENTS}) or principal_id in {_PRINCIPALS}",
    f"delete from principal_session where agent_id in ({_AGENTS}) or principal_id in {_PRINCIPALS}",
    f"delete from risk_breaker where agent_id in ({_AGENTS}) or account_id in ({_ACCOUNTS}) or principal_id in {_PRINCIPALS}",
    # 触发单对 `capital_account` 是 NO ACTION 外键；拒单回执无 FK 但同属账户/agent 数据。
    # 都要在 `capital_account` 之前删。
    f"delete from oms_order_trigger where agent_id in ({_AGENTS}) or account_id in ({_ACCOUNTS})",
    f"delete from oms_order_reject where agent_id in ({_AGENTS}) or account_id in ({_ACCOUNTS})",
    f"delete from oms_order where agent_id in ({_AGENTS}) or account_id in ({_ACCOUNTS})",
    f"delete from oms_roll where account_id in ({_ACCOUNTS})",
    f"delete from agent_account_binding where agent_id in ({_AGENTS}) or account_id in ({_ACCOUNTS}) or owner_user_id = :uid",
    f"delete from account_equity_daily where account_id in ({_ACCOUNTS})",
    f"delete from apikey where principal_id in {_PRINCIPALS}",
    # 本金池流水 append-only 是正常业务口径；整号真删时随池/账户一起清，
    # 否则留下 principal_id/account_id 都指向已删主体的孤儿行（P2-4 既有缺口）。
    f"delete from capital_transfer where principal_id in {_PRINCIPALS} or account_id in ({_ACCOUNTS})",
    f"delete from capital_account where principal_id in {_PRINCIPALS}",
    # 2026-12-04 现场：user_capital 没有 FK，删 principal 时漏掉它就会留下孤儿行
    # （数据健康看板 fail：5 行 principal_id 在 principal 表不存在）。
    f"delete from user_capital where principal_id in {_PRINCIPALS}",
    "delete from principal where id in (select principal_id from agent where owner_user_id = :uid)",
    "delete from agent where owner_user_id = :uid",
    "delete from user_account where id = :uid",
    "delete from principal where id = :pid",
)


@dataclass(slots=True)
class SqlUserPurge:
    """`UserPurgePort` 的 SQL 实现，与 `DeleteUser` 同处一个会话（同一事务）。"""

    session: AsyncSession

    async def footprint(self, user_id: UUID, principal_id: UUID) -> UserFootprint:
        row = (
            await self.session.execute(
                text(_FOOTPRINT_SQL), {"uid": user_id, "pid": principal_id}
            )
        ).mappings().one()
        return UserFootprint(
            agents=row["agents"],
            accounts=row["accounts"],
            orders=row["orders"],
            trades=row["trades"],
            positions=row["positions"],
            ledger=row["ledger"],
            entries=row["entries"],
        )

    async def purge(self, user_id: UUID, principal_id: UUID) -> None:
        params = {"uid": user_id, "pid": principal_id}
        # 锁序约定（docs/data-model.md §约定）：先 agent 行、再 apikey / pairing_code 等
        # 子行。清库的 `_PURGE_SQL` 本来是先 `DELETE apikey`、最后 `DELETE agent`，与
        # `DeleteAgent`（agent 行 FOR UPDATE 先）反序 → ABBA 死锁。这里先按 id 升序
        # 锁住该用户名下全部 agent 行，把后续 DELETE 都变成同事务内的锁重入；
        # 多个 agent 按 id 升序取锁，也避免两个并发清库互等。
        await self.session.execute(
            text(
                "select id from agent where owner_user_id = :uid "
                "order by id for update"
            ),
            params,
        )
        for statement in _PURGE_SQL:
            await self.session.execute(text(statement), params)


__all__ = ["SqlUserPurge"]
