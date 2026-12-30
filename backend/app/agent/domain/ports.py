"""编排领域仓储端口（domain 层，零框架依赖）。"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Protocol
from uuid import UUID

from app.agent.domain.calendar import CalendarEntry, DayStats, EquityPoint
from app.agent.domain.chat_queue import ChatQueueAgentState, ChatQueueItem
from app.agent.domain.commitment import Commitment
from app.agent.domain.memory_files import MemoryFile
from app.agent.domain.models import (
    DIGEST_WINDOW_SECONDS,
    REPLY_MODE_MENTION,
    ActiveTurn,
    AgendaItem,
    AgendaKind,
    AgendaStatus,
    AgentConversation,
    AgentTask,
    AgentTaskStatus,
    ChatAttachment,
    ChatMessage,
    ChatRole,
    ChatRoom,
    ConversationEvent,
    ConversationEventKind,
    Desk,
    Note,
    Plan,
    PlanStatus,
    PlanStatusChange,
    RoomAttachment,
    RoomMessage,
    RoomSender,
    WatchItem,
    WatchOnTrigger,
    WatchSource,
)
from app.agent.domain.outputs import AgentOutput
from app.agent.domain.watch import (
    WatchPoolBatch,
    WatchQuote,
    WatchSealPoint,
    WatchSectorSnapshot,
    WatchStreamSnapshot,
    WatchSubject,
)

#: batch 归属判定的三种结果，见 `ConversationRepositoryPort.batch_scope`。
#: 不写成 bool 是因为「在别人名下」和「库里已无凭据」要分开处理：前者越权该拒，
#: 后者是轮次轮换/尚未落事件的正常时序，应当幂等忽略。
BatchScope = Literal["owned", "foreign", "expired"]


class AgentRosterPort(Protocol):
    """平台节律用例要的只读名单：在用且未软删的 agent。

    identity 域的 `SqlIdentityRepository.list_active_agents()` 结构化实现它；agent 域
    不 import identity，只依赖这一句「谁还在用」。
    """

    async def list_active_agents(self) -> list[tuple[UUID, str]]: ...


class AgentRepositoryPort(Protocol):
    # -- desk -------------------------------------------------------------

    async def get_desk(self, agent_id: UUID) -> Desk | None: ...

    async def upsert_desk(
        self,
        *,
        agent_id: UUID,
        thesis: str | None = None,
        watchlist: list[str] | None = None,
        open_questions: list[str] | None = None,
        constraints: dict | None = None,
        last_review: date | None = None,
    ) -> Desk: ...

    # -- commitment -------------------------------------------------------

    async def create_commitment(
        self,
        *,
        commitment_id: str,
        agent_id: UUID,
        owner_user_id: UUID | None,
        room_id: int | None,
        title: str,
        cadence: str,
        cadence_weekday: int | None = None,
        due_at: datetime,
        execution_window_seconds: int,
        required_tools: Sequence[str] = (),
        required_artifacts: Sequence[str] = (),
        data_window_start: datetime | None = None,
        data_window_end: datetime | None = None,
        source_message_id: int | None = None,
        reply_message_id: int | None = None,
        created_by: str = "agent",
    ) -> Commitment: ...

    async def get_commitment(self, commitment_id: str) -> Commitment | None: ...

    async def list_commitments(
        self, *, agent_id: UUID, limit: int = 50
    ) -> list[Commitment]: ...

    async def link_commitment_reply(
        self, commitment_id: str, *, reply_message_id: int
    ) -> None: ...

    async def cancel_commitment(
        self, commitment_id: str, *, canceled_at: datetime
    ) -> None: ...

    async def supersede_commitment(
        self,
        commitment_id: str,
        *,
        superseded_by: str,
        superseded_at: datetime,
    ) -> None: ...

    async def list_readonly_tool_names(self, agent_id: UUID) -> list[str]: ...

    async def grant_readonly_tool(
        self,
        *,
        agent_id: UUID,
        owner_user_id: UUID | None,
        name: str,
        label: str = "",
    ) -> None: ...

    async def revoke_readonly_tool(
        self, agent_id: UUID, name: str, *, revoked_at: datetime
    ) -> None: ...

    # -- agenda -----------------------------------------------------------

    async def create_agenda(
        self,
        *,
        agent_id: UUID,
        kind: AgendaKind | str,
        question: str,
        due_at: datetime,
        priority: int = 2,
        created_by: str = "agent",
        body: str | None = None,
        commitment_id: str | None = None,
    ) -> AgendaItem: ...

    async def find_commitment_agenda(
        self, *, commitment_id: str, due_at: datetime
    ) -> AgendaItem | None: ...

    async def ensure_commitment_agenda(
        self,
        *,
        agent_id: UUID,
        commitment_id: str,
        kind: AgendaKind | str,
        question: str,
        due_at: datetime,
        priority: int = 2,
        created_by: str = "agent",
        body: str | None = None,
    ) -> AgendaItem: ...

    async def mark_agenda_dispatched(
        self,
        agenda_id: int,
        *,
        trigger_event_id: int,
        dispatched_at: datetime,
    ) -> None: ...

    async def get_agenda(self, agenda_id: int) -> AgendaItem | None: ...

    async def list_agenda(
        self,
        *,
        agent_id: UUID,
        status: AgendaStatus | str | None = None,
        limit: int = 50,
    ) -> list[AgendaItem]: ...

    async def count_agenda(
        self, *, agent_id: UUID, status: AgendaStatus | str | None = None
    ) -> int: ...

    async def count_pending_agenda(self, agent_id: UUID) -> int: ...

    async def update_agenda(
        self,
        agenda_id: int,
        *,
        status: AgendaStatus | str | None = None,
        result_note_id: int | None = None,
        auto_closed_at: datetime | None = None,
    ) -> None: ...

    async def due_agenda(self, now: datetime) -> list[AgendaItem]: ...

    async def overdue_agenda(
        self,
        *,
        due_before: datetime,
        last_reminded_before: datetime,
        max_reminders: int,
        limit: int = 100,
    ) -> list[AgendaItem]: ...

    async def record_overdue_reminder(
        self,
        agenda_id: int,
        *,
        expected_count: int,
        reminded_at: datetime,
    ) -> bool: ...

    async def unfulfilled_commitment_agenda(
        self,
        *,
        now: datetime,
        lookback_start: datetime,
        limit: int = 200,
    ) -> list[AgendaItem]:
        """绑定未取消/未替代承诺、已过执行窗（due_at+execution_window）的议程行。"""
        ...

    async def delete_agenda(self, agenda_id: int) -> None: ...

    # -- note -------------------------------------------------------------

    async def create_note(
        self,
        *,
        agent_id: UUID,
        subject: str,
        claim: str,
        evidence: str,
        confidence: float,
        as_of: datetime,
    ) -> Note: ...

    async def get_note(self, note_id: int) -> Note | None: ...

    async def list_notes(
        self, *, agent_id: UUID, subject: str | None = None, limit: int = 50
    ) -> list[Note]: ...

    async def page_notes(
        self, agent_id: UUID, *, offset: int, limit: int
    ) -> tuple[list[Note], int]:
        """`(当前页, 全量条数)`——前端「日记」分页要真 total，不做窗口内自欺。"""
        ...

    async def count_notes(self, agent_id: UUID) -> int: ...

    # -- plan -------------------------------------------------------------

    async def create_plan(
        self,
        *,
        plan_id: str,
        agent_id: UUID,
        thesis: str,
        evidence: str,
        triggers: dict,
        sizing: dict,
        stop: dict,
        invalidations: list,
        expiry: datetime | None,
        status: PlanStatus | str,
    ) -> Plan: ...

    async def get_plan(self, plan_id: str) -> Plan | None: ...

    async def list_plans(
        self,
        *,
        agent_id: UUID,
        status: PlanStatus | str | None = None,
        limit: int = 50,
    ) -> list[Plan]: ...

    async def update_plan(self, plan_id: str, fields: dict) -> Plan | None: ...

    async def expire_plans(self, now: datetime) -> int: ...

    async def list_plan_status_changes(
        self, plan_ids: Sequence[str], *, limit_per_plan: int = 50
    ) -> list[PlanStatusChange]: ...

    # -- memory files（本地文件的服务端快照，docs/agent-memory.md §3）---------

    async def list_memory_files(self, agent_id: UUID) -> list[MemoryFile]: ...

    async def get_memory_file(self, agent_id: UUID, path: str) -> MemoryFile | None: ...

    async def memory_files_size(
        self, agent_id: UUID, *, exclude_path: str | None = None
    ) -> int:
        """该 agent 记忆快照的字节总量（`exclude_path` 用于「覆盖写」时先减掉旧版）。"""
        ...

    async def write_memory_file(
        self,
        *,
        agent_id: UUID,
        path: str,
        content: str,
        sha256: str,
        size: int,
        base_version: int,
    ) -> tuple[MemoryFile | None, str]:
        """带乐观锁的写入，返回 `(服务端当前行, 结果)`。

        结果四档：`created` / `updated` / `unchanged`（内容与 sha 都没变，不升版本）/
        `conflict`（`base_version` 对不上，**未写入**，返回的行是服务端当前版）。
        """
        ...

    async def delete_memory_file(self, agent_id: UUID, path: str) -> bool:
        """物理删除一份服务端快照，返回是否删到了行（不存在返回 `False`，幂等）。

        本地文件是事实：本地删了/归档走了，服务端这份快照就不该再在下次唤醒补回来。
        """
        ...

    # -- outputs（agent 产出的服务端索引 + 正文快照，agent-capabilities.md §3.7）--

    async def list_outputs(
        self,
        *,
        agent_id: UUID,
        kind: str | None = None,
        since: datetime | None = None,
        q: str | None = None,
        limit: int = 50,
    ) -> list[AgentOutput]: ...

    async def get_output(self, *, agent_id: UUID, ref: str) -> AgentOutput | None:
        """`ref` 是纯数字按 `id` 取，否则按 `slug` 取（都要限定 `agent_id`）。"""
        ...

    async def write_output(
        self,
        *,
        agent_id: UUID,
        kind: str,
        title: str,
        slug: str,
        content_md: str,
        content_sha256: str,
        content_path: str | None,
        source_path: str | None,
        visibility: str,
        room_id: int | None,
        as_of: datetime,
        trace_id: str | None,
        size_bytes: int,
        run_id: int | None = None,
    ) -> tuple[AgentOutput | None, str]:
        """按 `(agent_id, slug)` upsert，返回 `(行, created|updated|unchanged)`。

        正文未变时不升 `version`，但元数据（标题/可见性/`as_of`）仍更新；软删除的行复活。
        """
        ...

    async def set_output_content_path(
        self, *, output_id: int, content_path: str | None
    ) -> None:
        """大正文落盘后回填相对路径（与写入同一事务）。"""
        ...

    async def delete_output(self, *, agent_id: UUID, slug: str) -> bool:
        """软删除；返回是否真的删掉了（幂等：已删/不存在返回 False）。"""
        ...

    # -- chat -------------------------------------------------------------

    async def create_chat_message(
        self,
        *,
        agent_id: UUID,
        role: ChatRole | str,
        content: str,
        trace_id: str | None = None,
        batch_id: str | None = None,
        client_message_id: str | None = None,
        meta: dict | None = None,
    ) -> ChatMessage: ...

    async def ensure_chat_message(
        self,
        *,
        agent_id: UUID,
        role: ChatRole | str,
        content: str,
        batch_id: str | None = None,
        client_message_id: str | None = None,
        trace_id: str | None = None,
        meta: dict | None = None,
    ) -> tuple[ChatMessage, bool]:
        """幂等落库：同一 client_message_id / (agent_id, batch_id) 只产生一条；返回 (消息, 是否新建)。"""
        ...

    async def list_chat_messages(
        self,
        *,
        agent_id: UUID,
        after_id: int | None = None,
        before_id: int | None = None,
        limit: int = 50,
    ) -> list[ChatMessage]: ...

    async def user_text_for_batch(self, *, agent_id: UUID, batch_id: str) -> str:
        """该 batch 里用户的第一条消息正文（`/resume` 历史摘要用，不做全表扫）。"""
        ...

    async def list_pending_directives(
        self, *, agent_id: UUID, after_id: int | None = None, limit: int = 50
    ) -> list[ChatMessage]:
        """还没被处理的用户指令：同 `batch_id` 尚无 agent 回复。

        listener 唤醒时用它把「owner 离线期间连发的多条」合并成一轮 prompt
        （`docs/agent-bridge.md` §4 离线队列）；`after_id` 只取触发这次唤醒的那条
        消息及其之后的，已经合并过一轮的旧消息（id 更小）不会再被重复发送。
        """
        ...

    async def latest_running_turn(self, agent_id: UUID) -> ActiveTurn | None:
        """该 agent 当前正在跑的一轮（`run_record.state=running` 里最近的一条）。

        只读投影：`run.id` 用来派生规则唤醒的 batch（`turn-run-{run_id}`），
        唤醒事件载荷里的 `batch_id`（人工指令）优先。没有在跑的轮次就返回 `None`。
        `turn_index` 是本轮在**同一对话**里的序号（1 起算，失败/超时的轮照样占号）。
        """
        ...

    # -- DM 已读游标（单聊未读数，`docs/chat-ui.md` §2.2）-------------------

    async def latest_chat_messages(
        self, *, agent_ids: list[UUID]
    ) -> dict[int, ChatMessage]:
        """每个 agent 的最后一条消息（一条 `DISTINCT ON` 查完，不做 N+1）。"""
        ...

    async def unread_dm_counts(
        self, *, principal_id: UUID, agent_ids: list[UUID]
    ) -> dict[int, int]:
        """每个 agent 的未读条数：`role='agent'` 且 `id > 已读游标`（无游标视为 0）。"""
        ...

    async def set_dm_read_cursor(
        self, *, principal_id: UUID, agent_id: UUID, last_read_id: int
    ) -> int:
        """推进 DM 已读游标（只前进不后退），返回落库后的游标。"""
        ...

    # -- chat attachments（单聊附件，与房间附件同构）-------------------------

    async def add_chat_attachments(
        self, *, message_id: int, items: list[dict]
    ) -> list[ChatAttachment]: ...

    async def chat_attachments(
        self, *, message_ids: list[int]
    ) -> dict[int, list[ChatAttachment]]: ...

    async def get_chat_attachment(self, *, attachment_id: int) -> ChatAttachment | None: ...

    async def get_chat_message(self, *, message_id: int) -> ChatMessage | None: ...

    async def update_chat_message_content(
        self, *, agent_id: UUID, message_id: int, content: str
    ) -> bool:
        """同步编辑单聊用户源消息正文（与队列项编辑同事务）；返回是否命中。"""
        ...

    async def recall_chat_message(
        self,
        *,
        message_id: int,
        at: datetime,
        recalled_by: str,
        recalled_reason: str | None = None,
    ) -> None:
        """打撤回标记（正文保留）：只写 recalled_at / recalled_by / recalled_reason。"""
        ...

    async def cancel_undispatched_chat_queue_items(
        self, *, message_id: int, at: datetime
    ) -> list[int]:
        """撤回源消息时软取消它仍未派发的单聊队列项（queued/failed），返回被取消的 id。

        已 claimed（派发中）/ sent（已投递）的项不动：撤回不能假装打断正在派发的一轮；
        这条边界写进 `docs/chat-ui.md` §4.4。
        """
        ...

    # -- watchlist --------------------------------------------------------

    async def create_watch_item(
        self,
        *,
        agent_id: UUID,
        code: str,
        name: str = "",
        source: WatchSource | str = WatchSource.USER,
        note: str = "",
        conditions: list[dict] | None = None,
        on_trigger: WatchOnTrigger | str = WatchOnTrigger.EVERY,
        expires_at: datetime | None = None,
        add_price: Decimal | None = None,
        add_change_pct: Decimal | None = None,
        add_quote_at: datetime | None = None,
    ) -> WatchItem: ...

    async def list_watch_items(
        self, *, agent_id: UUID, source: WatchSource | str | None = None
    ) -> list[WatchItem]: ...

    async def list_all_watch_items(
        self,
        *,
        source: WatchSource | str | None = None,
        limit: int | None = None,
    ) -> list[WatchItem]:
        """跨 agent 取观察池（watch 评估器用；不按 agent 分组，命中后再按 agent 定向）。"""
        ...

    async def get_watch_item(
        self, *, agent_id: UUID, code: str, source: WatchSource | str
    ) -> WatchItem | None: ...

    async def delete_watch_item(
        self, *, agent_id: UUID, code: str, source: WatchSource | str | None = None
    ) -> int: ...

    async def count_watch_items(
        self, *, agent_id: UUID, source: WatchSource | str | None = None
    ) -> int: ...

    async def delete_expired_watch_items(self, *, cutoff: datetime) -> int:
        """删除 `expires_at <= cutoff` 的 watch（含个人自选）；返回删除行数。"""
        ...

    async def mark_watch_fired(self, watch_item_id: int, at: datetime) -> None:
        """把 watch 的 `expires_at` 置为 `at`：`on_trigger="once"` 命中后自过期。"""
        ...

    async def commit(self) -> None: ...


class ConversationRepositoryPort(Protocol):
    """turn 事件流仓储：序号分配、幂等写入、按 batch 回放。"""

    async def get_or_create_conversation(
        self, *, agent_id: UUID, title: str = ""
    ) -> AgentConversation: ...

    async def append_events(
        self,
        *,
        conversation_id: int,
        batch_id: str,
        events: list[tuple[ConversationEventKind | str, dict, str]],
    ) -> list[ConversationEvent]:
        """原子分配 sequence 后批量写入；`source_event_id` 重复的条目跳过（序号留洞）。"""
        ...

    async def list_events(
        self,
        *,
        conversation_id: int,
        batch_id: str,
        after_sequence: int | None = None,
        limit: int = 500,
    ) -> list[ConversationEvent]: ...

    async def batch_text(self, *, conversation_id: int, batch_id: str) -> str:
        """按 sequence 拼接 delta（`reset` 覆盖已有内容），done 没带全文时兜底。"""
        ...

    async def has_event_kind(
        self, *, conversation_id: int, batch_id: str, kind: ConversationEventKind | str
    ) -> bool:
        """该 batch 里是否已有某一类事件（`cancel` 幂等 / 中断确认都靠它）。"""
        ...

    async def has_terminal_event(self, *, conversation_id: int, batch_id: str) -> bool:
        """该 batch 是否已出现终态事件（done/error）：决定 SSE 能否收尾。"""
        ...

    async def batch_scope(self, *, agent_id: UUID, batch_id: str) -> BatchScope:
        """该 batch 相对这个 agent 的归属：`owned` / `foreign` / `expired`。

        归属凭据有两条：事件落在这个 agent 的会话里，或 `chat_message` 里有
        `(agent_id, batch_id)` 的行（刚发出、listener 还没写事件的单聊 batch）。
        同一 batch 在别的 agent 名下还有凭据 → `foreign`（越权，调用方应拒）；
        两条都查不到 → `expired`（轮次已轮换/已清理，或平台唤醒的
        `turn-run-{run_id}` 还没写第一条事件：正常时序，调用方应幂等忽略）。
        """
        ...

    async def get_cli_session(self, *, agent_id: UUID, cli: str) -> str:
        """取该 agent 在某个 CLI 上的上一轮会话号（空 = 没有，走全量 prompt）。"""
        ...

    async def set_cli_session(self, *, agent_id: UUID, cli: str, session_id: str) -> None:
        """记录 CLI 会话号；`session_id` 为空 = 清掉（续用失败时降级）。"""
        ...

    async def compare_and_set_cli_session(
        self,
        *,
        agent_id: UUID,
        cli: str,
        expected: str,
        session_id: str,
    ) -> bool:
        """仅当该键当前值仍等于 `expected` 时写入，返回是否写入（原子 CAS）。

        轮换消费必须用它：先读记录判断、再无条件写回会让并发到达的新请求被旧值
        覆盖（`ra/rr` 丢失）。数据库层一条条件 UPDATE 完成比较与写入。
        """
        ...

    async def get_acp_reuse_enabled(self, *, agent_id: UUID) -> bool:
        """服务端配置的 ACP 会话复用开关（默认开；`ARENA_ACP_REUSE` 是本机覆盖）。"""
        ...

    async def set_acp_reuse_enabled(self, *, agent_id: UUID, enabled: bool) -> None:
        """改复用开关；关掉**不清**已存会话，重开还能接上（与 listener 本地开关口径一致）。"""
        ...

    async def get_session_settings(self, *, agent_id: UUID) -> dict:
        """会话策略 + 复用开关 + 最近一次换会话原因（只读，不 upsert 空行）。

        返回 `{policy: dict, reuse_enabled: bool, last_switch: dict | None}`；老行没有
        策略时 `policy={}`，由 listener 按 `continuous` 收口。
        """
        ...

    async def set_session_policy(self, *, agent_id: UUID, policy: dict) -> None:
        """写会话策略（用户端 Agent 管理页）；只影响下一轮，不打断当前轮。"""
        ...

    async def set_session_last_switch(
        self, *, agent_id: UUID, info: dict | None
    ) -> None:
        """记最近一次换会话原因（listener 上报，短原因，不含私聊正文）。"""
        ...

    async def latest_prompt_transport(self, *, agent_id: UUID) -> str:
        """最近一次 prompt 上报的实际传输（`acp` / `cli`）；没有记录时返回空串。"""
        ...

    async def latest_open_batch(self, *, agent_id: UUID) -> dict | None:
        """最近一个没有 done/error 的 batch：`{batch_id, last_at}`；没有则 None。"""
        ...

    async def latest_batch_id(self, *, agent_id: UUID) -> str:
        """最近一个写过事件的 batch（不论是否收尾），`/new` 归档时补摘要用。"""
        ...


class ModelSelectionRepositoryPort(Protocol):
    """逐 agent 的 ACP 模型选择与最近握手观测（独立于会话记录/session id）。"""

    async def get_model_selection(self, *, agent_id: UUID) -> dict: ...

    async def set_model_selection(self, *, agent_id: UUID, value: str) -> None: ...

    async def clear_model_selection(self, *, agent_id: UUID) -> None:
        """清除 owner 模型覆盖（``selected_value`` 回到 NULL = 跟随本地默认）；幂等。"""
        ...

    async def report_model_options(
        self,
        *,
        agent_id: UUID,
        config_options: list[dict],
        observed: bool,
        observed_at: float,
        transport: str = "",
        cli: str = "",
        source: str = "turn_session",
    ) -> bool:
        """落一次握手观测；只有 ``observed_at`` 不旧于现值才覆盖（返回是否写入）。"""
        ...

    async def listener_capabilities(self, *, agent_id: UUID) -> list[str]:
        """认领方 listener 最近一次心跳自报的能力位（只读 ``bridge_channel``）。"""
        ...

    async def request_model_refresh(
        self, *, agent_id: UUID, at: float, cooldown_seconds: float
    ) -> float | None:
        """登记一次手动预检请求（冷却内不重写）；返回实际生效的请求时间戳或 None。"""
        ...

    async def ack_model_refresh(self, *, agent_id: UUID, acked_at: float) -> None:
        """listener 回报已处理到的刷新请求时间戳（幂等单调）。"""
        ...


class RoomRepositoryPort(Protocol):
    """群聊房间：房间 + 成员 + 消息（`docs/agent-lifecycle.md` §7.5、`docs/chat-ui.md` §5）。"""

    async def create_room(
        self,
        *,
        owner_user_id: UUID,
        name: str,
        agent_ids: list[UUID],
        kind: str = "group",
        reply_mode: str = REPLY_MODE_MENTION,
        digest_window_seconds: int = DIGEST_WINDOW_SECONDS,
    ) -> ChatRoom: ...

    async def list_rooms(
        self, *, owner_user_id: UUID, with_preview: bool = False
    ) -> list[ChatRoom]:
        """我的房间（`archived_at IS NULL`）；`with_preview` 时带上未读数与最后一条摘要。"""
        ...

    async def get_room(self, *, room_id: int) -> ChatRoom | None: ...

    async def update_room(
        self,
        *,
        room_id: int,
        name: str | None = None,
        archived_at: datetime | None = None,
        reply_mode: str | None = None,
        digest_window_seconds: int | None = None,
    ) -> None:
        """改名 / 软删（解散）/ 改回复模式与 digest 档位。"""
        ...

    async def add_members(self, *, room_id: int, agent_ids: list[UUID]) -> None: ...

    async def remove_members(self, *, room_id: int, agent_ids: list[UUID]) -> None: ...

    async def list_messages(
        self,
        *,
        room_id: int,
        after_id: int | None = None,
        before_id: int | None = None,
        limit: int = 50,
    ) -> list[RoomMessage]:
        """消息（升序）。`after_id` 增量拉取；`before_id` 向上翻页（取 `before_id` 之前最近的 N 条）。"""
        ...

    async def get_message(self, *, room_id: int, message_id: int) -> RoomMessage | None:
        """取单条消息（引用校验 / 撤回用）。"""
        ...

    async def recent_messages(self, *, room_id: int, limit: int = 10) -> list[RoomMessage]:
        """最近的 N 条（旧→新），唤醒时作为群聊上下文塞进事件 payload。"""
        ...

    async def append_message(
        self,
        *,
        room_id: int,
        sender: RoomSender | str,
        sender_id: UUID | None,
        content: str,
        batch_id: str | None = None,
        meta: dict | None = None,
        dedupe_key: str | None = None,
        reply_to_id: int | None = None,
        mentions: list[UUID] | None = None,
    ) -> RoomMessage:
        """写一条房间消息；`dedupe_key` 命中已有消息时直接返回旧的那条（幂等）。

        并发下由 `(room_id, meta->>'dedupe_key')` 部分唯一索引兜底：插入撞索引时
        回查并返回已有消息。返回值的 `deduped=True` 表示**本次没有新建**——调用方
        不得再执行事件发布 / `touch_room` / 附件挂载等副作用（那次已经发生过）。
        """
        ...

    async def touch_room(
        self,
        *,
        room_id: int,
        message_id: int,
        preview: str,
        at: datetime | None = None,
    ) -> None:
        """更新房间的「最后消息时间 / 摘要」（列表排序与摘要用）。"""
        ...

    async def set_read_cursor(self, *, room_id: int, seq: int) -> None:
        """推进用户已读游标（只前进不后退）。"""
        ...

    async def recall_message(
        self,
        *,
        room_id: int,
        message_id: int,
        at: datetime,
        recalled_by: str,
        recalled_reason: str | None = None,
    ) -> None:
        """撤回一条消息（内容保留，只打 `recalled_at` / `recalled_by` / `recalled_reason`）。"""
        ...

    async def cancel_undispatched_room_queue_items(
        self, *, room_id: int, message_id: int, at: datetime
    ) -> list[int]:
        """撤回群消息时软取消各成员仍未派发的房间队列项（queued/failed），返回 id。

        已 claimed（派发中）/ sent（已投递）的项不动，与单聊同口径。
        """
        ...

    async def find_message_by_dedupe(self, *, room_id: int, dedupe_key: str) -> RoomMessage | None:
        """按 `meta.dedupe_key` 找已写过的消息（来回重放不重复落库）。"""
        ...

    async def add_attachments(
        self, *, message_id: int, items: list[dict]
    ) -> list[RoomAttachment]:
        """给一条消息挂附件（`{kind,name,size_bytes,mime,storage_key}`）并返回落库结果。"""
        ...

    async def message_attachments(
        self, *, message_ids: list[int]
    ) -> dict[int, list[RoomAttachment]]:
        """按 message_id 批量取附件（列表渲染一次查完，避免 N+1）。"""
        ...

    async def get_attachment(self, *, attachment_id: int) -> RoomAttachment | None:
        """按 id 取附件（下载鉴权用）。"""
        ...

    async def update_message_content(
        self, *, room_id: int, message_id: int, content: str
    ) -> bool:
        """同步编辑群聊用户源消息正文（与队列项编辑同事务）；返回是否命中。"""
        ...


class WatchQuotePort(Protocol):
    """watch 评估所需的行情端口：只取当前快照，不落库、不写行情。"""

    async def get_quotes(self, codes: list[str]) -> dict[str, WatchQuote]: ...


class WatchIndexPort(Protocol):
    """watch 评估所需的指数快照端口（键为 `sh`/`sz`/`cyb`/`kc50`/`bj50`/`hs300`）。

    拿不到 / 数据不是当日的指数不出现在返回里，由评估器记 gap——旧点位不能当
    「现在涨了 x%」用。
    """

    async def get_index_snapshots(self, keys: list[str]) -> dict[str, WatchSubject]: ...


class WatchBreadthPort(Protocol):
    """watch 评估所需的涨跌家数端口（全市场一只快照）。"""

    async def get_breadth(self) -> WatchSubject | None: ...


class WatchVolumeRatioPort(Protocol):
    """watch 阈值条件用的批量量比（multiple，2.0 = 2 倍；拿不到的代码不返回）。"""

    async def get_volume_ratios(self, codes: Sequence[str]) -> dict[str, Decimal]: ...


class WatchPoolPort(Protocol):
    """watch 事件条件用的涨停池 / 炸板池成员状态（按评估时刻的交易日取）。"""

    async def get_pool_states(
        self, codes: Sequence[str], *, as_of: datetime
    ) -> WatchPoolBatch: ...


class WatchSealPort(Protocol):
    """watch 封单比骤降事件用的当日封单快照时点（只读本地 `seal_snapshot`）。"""

    async def get_seal_slots(
        self, codes: Sequence[str], *, trade_date: date
    ) -> dict[str, list[WatchSealPoint]]: ...


class WatchStockFactsPort(Protocol):
    """watch 个股本地事实（reclaim_ma5 / ladder_break 用，只读本地 kline / zt_pool）。"""

    async def get_ma_closes(
        self, codes: Sequence[str], *, as_of: datetime
    ) -> dict[str, tuple[Decimal, ...]]: ...

    async def get_prev_limit_days(
        self, codes: Sequence[str], *, as_of: datetime
    ) -> dict[str, int]: ...


class WatchSectorPort(Protocol):
    """watch 板块快照（sector_flow_tick 最新与上一拍聚合）。"""

    async def get_sector_snapshots(
        self, codes: Sequence[str], *, as_of: datetime
    ) -> dict[str, WatchSectorSnapshot]: ...


class WatchStreamPort(Protocol):
    """M3 行情流信号端口：按 `(agent, watch_item, code)` 判订阅覆盖并评估 3s ring。

    纯读、同步（ring 在进程内内存）；无订阅/非交易/陈旧/缺数据都显式写 gap，
    不补 0、不伪造信号。
    """

    def snapshot(
        self,
        code: str,
        *,
        at: datetime,
        agent_id: UUID,
        watch_item_id: int | None,
        metrics: Sequence[str],
    ) -> WatchStreamSnapshot: ...


class CalendarRepositoryPort(Protocol):
    """日历聚合读端口：跨 agent 一次查齐 `[start, end)` 内的条目。

    为什么单独一个端口而不是塞进 `AgentRepositoryPort`：日历要读 `run_record`
    （shared/events 的表），而 agent 仓储不该为了一个只读聚合长出跨域查询。
    """

    async def collect_entries(
        self, *, agent_ids: list[UUID], start: datetime, end: datetime
    ) -> list[CalendarEntry]:
        """返回区间内全部条目（含 agent_name），按 `at` 升序。"""
        ...

    async def collect_stats(
        self, *, agent_ids: list[UUID], start: datetime, end: datetime
    ) -> dict[date, DayStats]:
        """按北京日期给出**全量**计数（runs/notes/plans/agenda/wakes）。

        为什么与 `collect_entries` 分开：`runs` 要数「当天全部运行账」，包括没上日历
        的 noop 唤醒；条目列表只保留值得展示的那部分，两者口径不同不能合并。
        """
        ...


class CalendarEquityPort(Protocol):
    """日历的盈亏读端口：agent → 绑定账户 → 日权益快照。

    为什么和 `CalendarRepositoryPort` 分开：条目聚合与账务快照是两套数据源，
    测试可以只假其中一边；`GetCalendar` 拿不到 equity 端口时退回「pnl 恒 null + gap」。
    """

    async def account_ids_of_agents(self, agent_ids: list[UUID]) -> list[UUID]:
        """这些 agent **当前有效**绑定的账户 id（去重、升序）；没有就是空列表。"""
        ...

    async def daily_equity(
        self, account_ids: list[UUID], *, start: date, end: date
    ) -> list[EquityPoint]:
        """`[start, end]`（含两端）的日快照，缺的日期不出现在结果里。"""
        ...


class AgentTaskRepositoryPort(Protocol):
    """agent 任务板（`docs/proposal-agent-collaboration.md` §2.4）。

    配额计数与状态推进都放在仓储里做「带条件的单条 SQL」：先用例读、再写会
    在并发派发时超发；`claim_status` 用 `WHERE status = expected` 保证只有一个人赢。
    """

    async def create_task(
        self,
        *,
        from_agent_id: UUID,
        to_agent_id: UUID,
        title: str,
        brief: str,
        depth: int,
        parent_task_id: int | None = None,
        deadline: datetime | None = None,
        trace_id: str = "",
    ) -> AgentTask: ...

    async def get_task(self, task_id: int) -> AgentTask | None:
        """按 id 取任务（含双方名字）；不存在返回 None。"""
        ...

    async def list_tasks(
        self,
        *,
        agent_id: UUID,
        box: str = "received",
        status: AgentTaskStatus | str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[AgentTask], int]:
        """`box` = received（to_agent_id）/ sent（from_agent_id）/ all（两边）。返回 (items,total)。"""
        ...

    async def list_all_tasks(
        self,
        *,
        status: AgentTaskStatus | str | None = None,
        q: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[AgentTask], int]:
        """跨 agent 全量任务（管理后台任务板，只读）。`q` 搜标题/简报。返回 (items,total)。"""
        ...

    async def claim_status(
        self,
        *,
        task_id: int,
        expected: AgentTaskStatus,
        target: AgentTaskStatus,
        decline_reason: str | None = None,
        result: str | None = None,
    ) -> AgentTask | None:
        """原子推进状态：`WHERE id=? AND status=expected`；被别人抢先返回 None。"""
        ...

    async def count_out_since(self, *, from_agent_id: UUID, since: datetime) -> int:
        """该 agent 自 `since` 以来派出的任务数（每日发件配额）。"""
        ...

    async def count_in_since(self, *, to_agent_id: UUID, since: datetime) -> int:
        """该 agent 自 `since` 以来收到的任务数（每日收件配额）。"""
        ...

    async def count_pair_since(
        self, *, from_agent_id: UUID, to_agent_id: UUID, since: datetime
    ) -> int:
        """同一对 agent 自 `since` 以来的派发数（防单点骚扰）。"""
        ...

    async def agent_exists(self, agent_id: UUID) -> bool:
        """目标 agent 是否存在且未删除（派发前置校验）。"""
        ...


class CalendarPortfolioPort(Protocol):
    """日历按所选日读取账户权益及历史持仓。"""

    async def portfolio_for_day(self, agent_ids: list[UUID], day: date) -> dict: ...


class TradingReviewPort(Protocol):
    """交易复盘的只读聚合端口：成交 → 成绩 + 持仓 + 名次 + 基准。

    为什么单独一个端口：复盘要跨 trading / competition / marketdata 三张表，
    但 agent 应用层只该拿「已经组装好的当日事实」，不该知道哪张表在哪一层。
    读失败必须转成 `gaps`（缺数据不当 0），不能抛到调度器。
    """

    async def agents_with_trades(
        self, day: date, agent_ids: list[UUID]
    ) -> list[UUID]:
        """在 `agent_ids` 中筛出当日（北京时间日界）有成交的 agent。"""
        ...

    async def review_for_agents(
        self, agent_ids: list[UUID], day: date
    ) -> list[dict]:
        """每个 agent 一条复盘事实包；`agent_id` 键是字符串，便于直接进 payload。"""
        ...

class ChatQueueRepositoryPort(Protocol):
    """持久化对话队列仓储（agent 域自有表；不跨域读别的 ORM）。"""

    async def ensure_item(self, item: ChatQueueItem) -> tuple[ChatQueueItem, bool]: ...

    async def get_item(self, item_id: int) -> ChatQueueItem | None: ...

    async def get_item_by_key(self, idempotency_key: str) -> ChatQueueItem | None: ...

    async def list_items(
        self,
        *,
        agent_id: UUID | None = None,
        scope: str | None = None,
        room_id: int | None = None,
        statuses: Sequence[str] | None = None,
        after_id: int | None = None,
        limit: int = 200,
    ) -> list[ChatQueueItem]: ...

    async def list_recoverable_agent_ids(
        self, *, now: datetime, limit: int = 200
    ) -> list[UUID]:
        """有 queued 或租约过期 claimed 项的 agent：调度器/重启恢复扫描用。"""
        ...

    async def lock_agent(self, agent_id: UUID) -> None:
        """事务级 advisory lock（阻塞）：同一 agent 的 dispatcher/recover 串行。"""
        ...

    async def try_lock_agent(self, agent_id: UUID) -> bool:
        """非阻塞尝试同一把事务级 advisory lock；已被占用返回 False。

        用于 wake.done / 定时恢复：调用方可能仍处在外层事务（含测试的事务边界），
        不能为了兜底派发阻塞请求或调度循环，抢不到就留给下一轮。
        """
        ...

    async def expire_claims(
        self, agent_id: UUID, *, now: datetime, max_attempts: int
    ) -> list[ChatQueueItem]:
        """回收租约过期的 claimed 项（恢复 queued 或达到上限置 failed）。"""
        ...

    async def agent_has_open_work(self, agent_id: UUID, *, now: datetime) -> bool:
        """是否存在真实进行中的 turn（claimed/running wake、running run、未过期 claimed 项）。

        未来/退避中的 queued wake 不算当前轮（它还没被 listener 认领）；是否 ready
        由 ``agent_delivery_state`` 统一判定。
        """
        ...

    async def agent_delivery_state(
        self, agent_id: UUID, *, now: datetime
    ) -> ChatQueueAgentState:
        """读 Agent 生命周期 + listener 心跳 + 活动 turn 快照（队列交付闸门用）。"""
        ...

    async def claim_items(
        self,
        item_ids: Sequence[int],
        *,
        now: datetime,
        lease_seconds: int,
    ) -> list[ChatQueueItem]:
        """queued → claimed（条件更新，attempts+1，写租约）。"""
        ...

    async def mark_sent(
        self,
        item_ids: Sequence[int],
        *,
        dispatch_batch_id: str,
        event_id: int,
        now: datetime,
    ) -> list[ChatQueueItem]:
        """claimed → sent（写入派发批次/事件 id）。"""
        ...

    async def mark_failed(
        self,
        item_ids: Sequence[int],
        *,
        code: str,
        message: str,
        now: datetime,
    ) -> list[ChatQueueItem]:
        """claimed/queued → failed（记录可展示错误，允许重试）。"""
        ...

    async def cancel_item(self, item_id: int, *, now: datetime) -> ChatQueueItem | None:
        """queued/failed → cancelled；不可取消返回 None。"""
        ...

    async def retry_item(self, item_id: int, *, now: datetime) -> ChatQueueItem | None:
        """failed → queued（重置 attempts/错误，保持原 id/优先级顺序）。"""
        ...

    async def update_queued_content(
        self,
        item_id: int,
        *,
        content: str,
        expected_version: int,
        now: datetime,
    ) -> ChatQueueItem | None:
        """queued 项改正文的 CAS（status=queued 且 version 匹配才更新并 version+1）。"""
        ...

    async def promote_item(
        self,
        item_id: int,
        *,
        agent_id: UUID,
        expected_version: int,
        now: datetime,
    ) -> ChatQueueItem | None:
        """queued 且未提升项打上该 agent 下一个 priority_order（CAS，事务持 agent 锁）。"""
        ...

    async def count_open_priority_items(self, agent_id: UUID) -> int:
        """该 agent 未完成（queued/claimed/failed）的优先项数量（公平性上限用）。"""
        ...

