"""agent 清理的端口与三张表清单。

删除 agent 走两条路（见 `identity.application.agents.DeleteAgent`）：

- **没有历史**（下列三张清单都没行）→ 硬删：`agent` 行物理删除，名字可再用；
- **有历史** → 软删：`agent.deleted_at` 置位、状态 `disabled`，历史原样保留。

清单分三类，只有前两类影响分流判定：

- `HISTORY_TABLES`：agent 的决策与产出（**存在即软删**；含 prompt 快照、记忆文件、
  产出、任务板、配置申请、触发单/拒单回执、排行快照、选股请求）；
- `OWNED_TABLES`：只属于该 agent 的私有配置（role / playbook / trade_rule；硬删时
  清掉；不参与分流，因为它们是配置而不是行为记录）；
- `RUNTIME_TABLES`：可以重建的运行时状态（凭据、绑定、唤醒队列、已读游标、资讯批
  成员），**两条路都清**。

`audit_log` 与 `event` 故意不在任何清单里：它们是 append-only 的审计与事件流，
删除 agent 之后仍要能回答"谁在什么时候做了什么"。`agent_playbook_link` 不在清单里：
它的 `agent_id` 外键 `ON DELETE CASCADE`，硬删 `agent` 行时由数据库级联清掉
（软删保留关联，与 role/playbook 同口径）。

**扫描口径（P2-5）**：全库 `*agent_id*` 列（含 `from_agent_id`/`to_agent_id`）都应
落在上面三类或显式例外里；`tests/test_agent_purge_coverage_db.py` 拿真实
`information_schema` 反向对账，新增 agent 私有表忘了登记会红。例外只有：

- `agent` 自身（被删主体）；
- `capital_account.owner_agent_id`（账户归属，走 `open_exposure` 拦截与归档/删号
  的账户生命周期，不在 agent 行删除里物理清）；
- `channel_app.agent_id`（企微自建应用的 AgentId 文本，不是本平台的 agent 引用）；
- `agent_playbook_link.agent_id`（FK `ON DELETE CASCADE` 级联，不入清单）。

**非 `*agent_id*` 列的 agent 引用（P2-4）**：`information_schema` 的列扫描看不见
它们，单独按两种口径处理：

- **按目标清理（运行时/短期数据）**：`channel_binding` 与 `channel_link_code` 的
  `target_kind='agent' AND target_id=str(agent)` 行由 `SqlAgentPurge.purge_runtime`
  与 `SqlUserPurge` 显式删除（路由指向已删/停用 agent 就是死引用）。它们不参与
  `open_exposure`（不是资产，单独一条绑定不拦删），也不进 `HISTORY_TABLES`（重建成本
  为零）；删除幂等、与 agent 行同一事务。
- **保留为历史文本（`RETAINED_AGENT_TEXT_REFERENCES`）**：群聊 `chat_room_message`
  （`sender_id` / `mentions` / `recalled_by`，以及单聊 `chat_message.recalled_by`）
  与 `notification.payload` 中内嵌的 `agent_id` / `agent_name` 是历史快照，删单个
  agent 不清——消息是房间/会话资产，通知是收件用户（`recipient_user_id`）的站内信
  数据。`SqlUserPurge` 删号时删掉用户名下房间的消息（这会带走自己房间里的消息）
  与该用户收到的 `notification`/`channel_identity`、以及本金池 `capital_transfer`；
  他人房间里的消息保留，`sender_id` 为历史 id。
- `oms_ledger` / `audit_log` / `event` 仍按 append-only 保留：有账务/比赛记录时
  `DeleteUser` 由 footprint 拦下，只能停用。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

#: 不按行删除、保留历史 id 的文本/JSON agent 引用（P2-4 口径，见模块 docstring）。
RETAINED_AGENT_TEXT_REFERENCES: dict[str, str] = {
    "chat_room_message.sender_id": "群聊消息是房间资产；删号随自己名下房间删，他人房间保留历史 id",
    "chat_room_message.mentions": "同上：服务端解析的 @ 列表是历史快照",
    "chat_room_message.recalled_by": "撤回人历史文本（agent:<id>）",
    "chat_message.recalled_by": "撤回人历史文本（agent:<id>）",
    "notification.payload": (
        "站内信属收件用户（recipient_user_id）；payload 里的 agent_id/agent_name 是"
        "历史快照，随用户删号清"
    ),
    "audit_log": "append-only 审计",
    "event": "append-only 事件流",
}

# 决策与产出：存在任何一行，这次删除就必须走软删。
HISTORY_TABLES: tuple[str, ...] = (
    "agent_record",
    "run_record",
    "oms_order",
    "note",
    "plan",
    "watch_item",
    "contest_entry",
    "agenda_item",
    "desk",
    "chat_message",
    "chat_room_member",
    "agent_conversation",
    "risk_breaker",
    # ---- P2-5 补齐：此前遗漏的 agent 私有数据/行为记录（都没有到 agent 的 FK）----
    "run_prompt",  # prompt 快照（只增不改；硬删会悬空 agent_id）
    "agent_memory_file",  # 记忆文件服务端快照
    "agent_output",  # 产出（日记 / 复盘 / 研究）索引与正文
    "agent_commitment",  # 跨轮承诺：承诺与履约证据是 agent 的行为记录
    "agent_utterance_action",  # 话语→动作台账：承诺/判断/触发/自我要求的历史记录
    "agent_task",  # 任务板（from_agent_id / to_agent_id 双向引用）
    "agent_config_request",  # 配置变更申请：模型注明硬删时也要留档 → 走软删保留
    "oms_order_trigger",  # 触发单意图（未触发不是委托，但仍是 agent 的行为记录）
    "oms_order_reject",  # 被拒下单尝试（append-only 回执）
    "leaderboard_snapshot",  # 每日排行快照
    "contest_ecosystem_snapshot",  # 比赛生态评估快照（按 agent 记录）
    "agent_style_snapshot",  # 风格指纹评估快照（按 agent 记录）
    "screen_request",  # 选股请求（用户 ↔ agent 交互记录）
    # 主动记忆第二片：摘要水位与条目（派生自对话，但水位丢了会重复摘要/丢区间）
    "agent_session_digest",
    "agent_session_digest_item",
    # ---- 2026-12 新增：交易日志 / 试验预算 / 声明式策略规则（item 631–642）----
    "trade_journal",  # agent 盘后复盘（交易记录/决策产出）
    "trade_journal_review",  # 对交易日志的复盘评审（挂在日志下，日志在则评审同在）
    "trial_budget",  # 试验预算：基线快照 + append-only 生命周期事件 + 成交归属分片
    "strategy_rule",  # 策略规则聚合根；删除会级联版本/信号/门槛/影子/成交/持仓记录
)

#: 历史表的归属列（该 agent 的引用列）；默认 `agent_id`，协作任务板是双向引用。
#: `inspect` / 删号清库按这些列判「有没有这个 agent 的行」。
HISTORY_OWNER_COLUMNS: dict[str, tuple[str, ...]] = {
    "agent_task": ("from_agent_id", "to_agent_id"),
}


def history_owner_columns(table_name: str) -> tuple[str, ...]:
    """返回该历史表用于归属判定的列名（默认 `agent_id`）。"""
    return HISTORY_OWNER_COLUMNS.get(table_name, ("agent_id",))


# agent 私有的配置：role / playbook / trade_rule 的 `agent_id` 为 NULL 表示预设/公共，
# 不能碰。
OWNED_TABLES: tuple[str, ...] = ("role", "playbook", "trade_rule")

# 运行时状态：重建成本为零，硬删软删都清。默认按 `agent_id` 定位。
RUNTIME_TABLES: tuple[str, ...] = (
    "pairing_code",
    "apikey",
    "agent_account_binding",
    "bridge_channel",
    "wake_policy",
    "subscription_skip",
    "wake_queue",
    "news_batch_event",
    "principal_session",
    "chat_dm_read",
    "chat_queue_item",
    # 只读工具授权是可重建配置，随 agent 硬删清掉
    "agent_readonly_tool",
    # ACP 自定义模型选择是可重建配置（下一轮握手可重新广告），随 agent 硬删/软删清掉
    "agent_model_selection",
    # 平台能力（skill/listener）版本观测与告知投递台账：心跳首次观测即写基线行，
    # 属可重建的运行态观测（不是 agent 决策/产出）；软删/硬删都清，避免悬空 agent_id。
    "agent_capability_upgrade",
    # 上下文投递账本：同一 session 记忆/场景段是否已投递，可随 agent 删后重建
    "agent_context_delivery",
    "autonomy_experiment_assignment",  # A/B 分组可由实验负责人重建
)

# 少数运行时表没有 `agent_id`，只能经 agent 的 principal 间接归属（item 151）。
# `apikey` 是唯一一张：`agent.principal_id` 有唯一约束（一个 agent 一个 principal），
# 所以按 principal 删等价于按 agent 删，不会波及别人的 key。早先按 `apikey.agent_id`
# 删，列不存在直接 ProgrammingError → DELETE 接口 500。
PRINCIPAL_KEYED_TABLES: tuple[str, ...] = ("apikey",)

# 按 `agent_id` 直接定位的那部分运行时表。
AGENT_KEYED_RUNTIME_TABLES: tuple[str, ...] = tuple(
    name for name in RUNTIME_TABLES if name not in PRINCIPAL_KEYED_TABLES
)


@dataclass(frozen=True, slots=True)
class AgentPurgeReport:
    """删除预览：`counts` 只列非零表，`has_history` 决定删除走哪条路。"""

    has_history: bool
    counts: dict[str, int]

    def to_payload(self) -> dict[str, Any]:
        return {"has_history": self.has_history, "counts": dict(self.counts)}


@dataclass(frozen=True, slots=True)
class AgentExposure:
    """删除前的在途盘点：这个 agent 还能不能立刻删。

    agent 能动的资金账户有三类，漏一类就会漏拦：自己名下的比赛账户
    （`capital_account.owner_agent_id`）、绑定给它且在用的账户
    （`agent_account_binding` 未撤销）、挂在它自己 principal 下的账户
    （`capital_account.principal_id`）。只要这些账户上还有
    **非零持仓**或**未完成委托**，删除就必须拒绝——不拒绝的后果是账户失去操作者，
    钱和票留在库里没人能平，而清除绑定行会让它连归属都找不到。

    语义与真实券商销户一致：**先平仓、撤单，再删**。
    """

    account_count: int
    position_count: int
    open_order_count: int

    @property
    def blocked(self) -> bool:
        return self.position_count > 0 or self.open_order_count > 0

    def to_payload(self) -> dict[str, Any]:
        return {
            "blocked": self.blocked,
            "account_count": self.account_count,
            "position_count": self.position_count,
            "open_order_count": self.open_order_count,
        }


class AgentPurgePort(Protocol):
    async def inspect(self, agent_id: UUID) -> AgentPurgeReport: ...
    async def open_exposure(self, agent_id: UUID, principal_id: UUID) -> AgentExposure: ...
    async def purge_runtime(self, agent_id: UUID, principal_id: UUID) -> int: ...
    async def purge_owned(self, agent_id: UUID) -> int: ...
    async def hard_delete(self, agent_id: UUID) -> None: ...
