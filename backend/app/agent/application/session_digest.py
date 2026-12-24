"""会话摘录用例：登记区间、低优先后台摘要、查看与重试。

契约见 `docs/design/agent-proactive-memory.md` §8：

- **换会话不等待摘要**：交接只调 `EnqueueSessionDigest`（一条 UPDATE），真正的生成由
  `RunSessionDigests` 在调度器里低优先跑；失败不回滚交接。
- **只摘新增区间**：cutoff 在 `claim` 时冻结成 `pending_to_seq`，区间固定为
  `(last_seq, cutoff]`；跑的时候新登记的消息留给下一轮，不丢。
- **幂等/乱序**：`dedupe_key = session_digest:{agent}:{line}:{start}:{end}` 唯一；同区间
  重投只返回旧条目，已有更远摘要时新结果标 `outdated`、不回退水位。
- **失败可重试**：失败保留水位与 `pending_to_seq`，记原因与退避时间；Admin 可手动重试。
- **空区间跳过**：没有可见 user/agent 消息就只前移水位、计一次 skipped，不写空文件。
- **不是执行/唤醒**：这里不投事件、不唤醒 agent、不调模型、不写 MEMORY.md；摘要是派生材料。
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol
from uuid import UUID

from app.agent.application.memory_files import ReadMemoryFile
from app.agent.domain.ports import AgentRepositoryPort
from app.agent.domain.session_digest import (
    DEFAULT_CONTINUOUS_MIN_MESSAGES,
    DIGEST_GENERATOR,
    MAX_DIGEST_MESSAGES,
    DigestMessage,
    DigestRecord,
    DigestState,
    build_structural_digest,
    digest_dedupe_key,
    digest_line_of,
    digest_path,
    digest_token_budget,
    line_slug,
    one_line,
)
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import NotFound
from app.shared.kernel.time import now_cn, to_beijing_iso

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
BASE_BACKOFF_SECONDS = 60
MAX_BACKOFF_SECONDS = 1800


class SessionDigestRepository(Protocol):
    async def get_state(self, agent_id: UUID, line: str) -> DigestState | None: ...
    async def latest_seq(self, *, agent_id: UUID, line: str) -> int: ...
    async def latest_provider_context_tokens(self, agent_id: UUID) -> int | None: ...
    async def list_states(self, agent_id: UUID) -> list[DigestState]: ...
    async def list_all_states(self, *, limit: int = 50) -> list[DigestState]: ...
    async def mark_pending(
        self,
        *,
        agent_id: UUID,
        line: str,
        room_id: int | None,
        visibility: str,
        cutoff_seq: int,
        now: datetime,
    ) -> DigestState: ...
    async def list_due(self, now: datetime, *, limit: int = 20) -> list[DigestState]: ...
    async def claim(
        self, agent_id: UUID, line: str, now: datetime, *, lease_seconds: int = 90
    ) -> DigestState | None: ...
    async def count_visible(
        self, *, agent_id: UUID, line: str, start_seq: int, end_seq: int
    ) -> int: ...
    async def visible_messages(
        self,
        *,
        agent_id: UUID,
        line: str,
        start_seq: int,
        end_seq: int,
        limit: int = 400,
    ) -> list[Any]: ...
    async def mark_skipped(
        self, *, agent_id: UUID, line: str, cutoff_seq: int, now: datetime
    ) -> None: ...
    async def mark_failed(
        self,
        *,
        agent_id: UUID,
        line: str,
        error: str,
        now: datetime,
        retry_at: datetime,
    ) -> None: ...
    async def finish(
        self,
        *,
        agent_id: UUID,
        line: str,
        room_id: int | None,
        visibility: str,
        start_seq: int,
        end_seq: int,
        path: str,
        content: str,
        generator: str,
        dedupe_key: str,
        now: datetime,
    ) -> tuple[DigestRecord, bool]: ...
    async def list_items(
        self,
        agent_id: UUID,
        *,
        line: str | None = None,
        status: str | None = None,
        limit: int = 30,
        offset: int = 0,
    ) -> list[DigestRecord]: ...
    async def get_item(self, agent_id: UUID, path: str) -> DigestRecord | None: ...
    async def retry_now(self, agent_id: UUID, line: str, now: datetime) -> bool: ...
    async def room_visible_to_agent(
        self, *, room_id: int, agent_id: UUID, owner_user_id: UUID
    ) -> bool: ...
    async def redact_private_message(
        self, *, agent_id: UUID, seq: int, now: datetime
    ) -> int: ...
    async def redact_room_message(
        self, *, room_id: int, seq: int, now: datetime
    ) -> int: ...
    async def revoke_line(
        self, *, agent_id: UUID, line: str, now: datetime
    ) -> int: ...


def state_dict(state: DigestState) -> dict:
    return {
        "agent_id": str(state.agent_id),
        "line": state.line,
        "room_id": state.room_id,
        "visibility": state.visibility,
        "state": state.state,
        "last_seq": state.last_seq,
        "pending_to_seq": state.pending_to_seq,
        "attempts": state.attempts,
        "next_attempt_at": state.next_attempt_at.isoformat() if state.next_attempt_at else None,
        "last_error": one_line(state.last_error or "", 200) or None,
        "last_digest_path": state.last_digest_path,
        "last_digest_at": state.last_digest_at.isoformat() if state.last_digest_at else None,
        "skipped_count": state.skipped_count,
        "failure_count": state.failure_count,
        "superseded_count": state.superseded_count,
    }


def record_dict(record: DigestRecord) -> dict:
    return {
        "path": record.path,
        "line": record.line,
        "room_id": record.room_id,
        "visibility": record.visibility,
        "start_seq": record.start_seq,
        "end_seq": record.end_seq,
        "status": record.status,
        "generator": record.generator,
        "created_at": record.created_at.isoformat(),
    }


@dataclass(slots=True)
class EnqueueSessionDigest:
    """登记「这条线到 `cutoff_seq` 为止需要摘要」。只写状态，不生成、不等待。"""

    repo: SessionDigestRepository

    async def execute(
        self,
        *,
        agent_id: UUID,
        line: str = "",
        room_id: int | None = None,
        visibility: str = "private",
        cutoff_seq: int,
        now: datetime | None = None,
    ) -> DigestState | None:
        moment = now or now_cn()
        if cutoff_seq <= 0:
            return None
        current = await self.repo.get_state(agent_id, line)
        if current is not None and cutoff_seq <= current.last_seq:
            return current
        return await self.repo.mark_pending(
            agent_id=agent_id,
            line=line,
            room_id=room_id,
            visibility=visibility,
            cutoff_seq=cutoff_seq,
            now=moment,
        )


@dataclass(slots=True)
class EnqueueContinuousDigest:
    """连续复用会话的中途登记：累计新增可见消息到阈值就登记一次增量摘要。

    和 `EnqueueSessionDigest` 的分工：切会话/轮换是**事件边界**必须登记；continuous
    续用没有切换点，默认一条线可以一直跑下去——中段如果从不登记，摘要只停在很久
    以前，召回能看到的只有更早的交接点。这里在每次普通唤醒的边界上看一眼水位与
    新增可见消息数，达到 `min_messages` 才调 `EnqueueSessionDigest`（只登记，真正
    生成仍是后台 `RunSessionDigests` 的事，失败退避/幂等/水位全沿用现有表）。

    约束：
    - 不强制切换会话、不限制会话长度、不阻塞本轮 prompt（调用方 try 包住）；
    - 阈值是触发节奏（`min_messages<=0` 关闭），不是硬性配额；
    - 已有 pending 且覆盖到最新 `cutoff` 时不重复写；水位由 worker 推进，若上次摘要
      失败（state=failed 且仍有 pending），不在这里重试——交给 worker 的退避/Admin。
    """

    repo: SessionDigestRepository

    async def execute(
        self,
        *,
        agent_id: UUID,
        line: str = "",
        room_id: int | None = None,
        visibility: str = "private",
        min_messages: int = DEFAULT_CONTINUOUS_MIN_MESSAGES,
        now: datetime | None = None,
    ) -> DigestState | None:
        if min_messages <= 0:
            return None
        moment = now or now_cn()
        cutoff = await self.repo.latest_seq(agent_id=agent_id, line=line)
        if cutoff <= 0:
            return None
        state = await self.repo.get_state(agent_id, line)
        last_seq = state.last_seq if state is not None else 0
        if cutoff <= last_seq:
            return state
        if state is not None and state.pending_to_seq is not None and state.pending_to_seq >= cutoff:
            return state
        count = await self.repo.count_visible(
            agent_id=agent_id, line=line, start_seq=last_seq, end_seq=cutoff
        )
        if count < min_messages:
            return state
        return await EnqueueSessionDigest(self.repo).execute(
            agent_id=agent_id,
            line=line,
            room_id=room_id,
            visibility=visibility,
            cutoff_seq=cutoff,
            now=moment,
        )


@dataclass(slots=True)
class RunSessionDigests:
    """调度器里的摘要 worker：捡到期的线，逐条开事务生成，失败退避、不阻塞别的线。"""

    repo_factory: Callable[[Any], SessionDigestRepository]
    session_factory: Any = session_scope
    clock: Any = now_cn
    max_lines: int = 10
    lease_seconds: int = 90

    async def execute(self) -> dict:
        moment = self.clock()
        async with self.session_factory() as session:
            due = await self.repo_factory(session).list_due(
                moment, limit=self.max_lines
            )
        stats = {"due": len(due), "written": 0, "skipped": 0, "failed": 0, "superseded": 0, "busy": 0}
        for state in due:
            outcome = await self._run_line(state.agent_id, state.line, moment)
            stats[outcome] = stats.get(outcome, 0) + 1
        return stats

    async def _run_line(self, agent_id: UUID, line: str, moment: datetime) -> str:
        claimed: DigestState | None = None
        try:
            async with self.session_factory() as session:
                repo = self.repo_factory(session)
                claimed = await repo.claim(
                    agent_id, line, moment, lease_seconds=self.lease_seconds
                )
                if claimed is None:
                    return "busy"
                cutoff = claimed.pending_to_seq or claimed.last_seq
                start = claimed.last_seq
                messages = await repo.visible_messages(
                    agent_id=agent_id,
                    line=line,
                    start_seq=start,
                    end_seq=cutoff,
                    limit=MAX_DIGEST_MESSAGES,
                )
                if not messages:
                    await repo.mark_skipped(
                        agent_id=agent_id, line=line, cutoff_seq=cutoff, now=moment
                    )
                    return "skipped"
                # 水位只推进到**这一页实际处理到的最后一条可见消息**。长区间留给下一轮
                # 继续分页；否则只读了前 400 条却把 cutoff 记成已摘要，后面的消息永远漏掉。
                end = messages[-1].seq
                # 摘要预算按运行时实报的 provider 上下文窗口推导；没观测到就交回默认 768，
                # 不按 agent/cli 猜窗口。**已知边界（item 170 P2-4）**：目前实际上几乎总是
                # 768——只有 ACP `usage_update` 会写 `run_record.context_size`，CLI 路径
                # 不上报窗口；把 provider 窗口真正接进来另开切片，这里只登记现状。
                provider_context_tokens = await repo.latest_provider_context_tokens(agent_id)
                content = build_structural_digest(
                    [
                        DigestMessage(
                            seq=m.seq,
                            role=m.role,
                            content=m.content,
                            created_at=m.created_at,
                            recalled=m.recalled,
                        )
                        for m in messages
                    ],
                    line=line,
                    visibility=claimed.visibility,
                    start_seq=start + 1,
                    end_seq=end,
                    generated_at=moment,
                    generator=DIGEST_GENERATOR,
                    provider_context_tokens=provider_context_tokens,
                )
                path = digest_path(messages[0].created_at, line, start + 1, end)
                _, stale = await repo.finish(
                    agent_id=agent_id,
                    line=line,
                    room_id=claimed.room_id,
                    visibility=claimed.visibility,
                    start_seq=start + 1,
                    end_seq=end,
                    path=path,
                    content=content,
                    generator=DIGEST_GENERATOR,
                    dedupe_key=digest_dedupe_key(agent_id, line, start + 1, end),
                    now=moment,
                )
                logger.info(
                    "session digest %s agent=%s line=%s range=%d-%d provider_context_tokens=%s budget_tokens=%d",
                    "superseded" if stale else "written",
                    agent_id,
                    line_slug(line),
                    start + 1,
                    end,
                    provider_context_tokens,
                    digest_token_budget(provider_context_tokens),
                )
                return "superseded" if stale else "written"
        except Exception as exc:  # noqa: BLE001 - 单线失败只记状态，不拖垮整轮
            logger.warning("session digest failed agent=%s line=%s: %s", agent_id, line_slug(line), exc)
            retry_at = self._retry_at(moment, claimed.attempts if claimed else 0)
            try:
                async with self.session_factory() as session:
                    await self.repo_factory(session).mark_failed(
                        agent_id=agent_id,
                        line=line,
                        error=f"{type(exc).__name__}: {exc}",
                        now=moment,
                        retry_at=retry_at,
                    )
                    await session.commit()
            except Exception:  # pragma: no cover - 状态都写不进去时只留日志
                logger.exception("session digest failure state not persisted")
            return "failed"

    @staticmethod
    def _retry_at(moment: datetime, attempts: int) -> datetime:
        delay = min(MAX_BACKOFF_SECONDS, BASE_BACKOFF_SECONDS * (2 ** min(attempts, 5)))
        return moment + timedelta(seconds=delay)


@dataclass(slots=True)
class ReadSessionDigest:
    """读取一份摘要：优先物理快照；迟到/被替代条目没有文件时回退到条目正文。"""

    repo: SessionDigestRepository
    files: AgentRepositoryPort
    owner_user_id: UUID | None = None

    async def execute(self, agent_id: UUID, path: str) -> dict:
        record = await self.repo.get_item(agent_id, path)
        line = record.line if record is not None else None
        if line is None:
            try:
                file_probe = await ReadMemoryFile(self.files).execute(agent_id, path)
            except NotFound:
                file_probe = None
            if file_probe is not None:
                line = digest_line_of(file_probe["content"])
        if (
            self.owner_user_id is not None
            and line is not None
            and line.startswith("room:")
        ):
            try:
                room_id = int(line.split(":", 1)[1])
            except ValueError:
                raise NotFound("尚无该文件的服务端快照", code="memory.not_found") from None
            if not await self.repo.room_visible_to_agent(
                room_id=room_id, agent_id=agent_id, owner_user_id=self.owner_user_id
            ):
                raise NotFound("尚无该文件的服务端快照", code="memory.not_found")
        try:
            file = await ReadMemoryFile(self.files).execute(agent_id, path)
            source = "server"
        except NotFound:
            if record is None:
                raise
            raw = record.content.encode("utf-8")
            file = {
                "path": record.path,
                "content": record.content,
                "sha256": hashlib.sha256(raw).hexdigest(),
                "version": 0,
                "size": len(raw),
                "updated_at": to_beijing_iso(record.created_at),
            }
            source = "digest"
        return {
            **file,
            "source": source,
            "digest": None
            if record is None
            else {
                "path": record.path,
                "line": record.line,
                "start_seq": record.start_seq,
                "end_seq": record.end_seq,
                "status": record.status,
                "generator": record.generator,
                "created_at": record.created_at.isoformat(),
            },
        }


@dataclass(slots=True)
class ListSessionDigests:
    """用户端/Agent 查看摘要：水位 + 条目（不含正文，正文按 path 另取）。"""

    repo: SessionDigestRepository

    async def execute(
        self,
        agent_id: UUID,
        *,
        line: str | None = None,
        limit: int = 20,
        owner_user_id: UUID | None = None,
        enforce_room_access: bool = False,
    ) -> dict:
        states = await self.repo.list_states(agent_id)
        items = await self.repo.list_items(agent_id, line=line, limit=limit)
        if enforce_room_access:
            states = [
                state
                for state in states
                if await self._visible(state.line, agent_id, owner_user_id)
            ]
            items = [
                item
                for item in items
                if await self._visible(item.line, agent_id, owner_user_id)
            ]
        return {
            "lines": [state_dict(state) for state in states],
            "items": [record_dict(item) for item in items],
            "count": len(items),
        }

    async def _visible(
        self, line: str, agent_id: UUID, owner_user_id: UUID | None
    ) -> bool:
        if not line.startswith("room:"):
            return True
        if owner_user_id is None:
            return False
        try:
            room_id = int(line.split(":", 1)[1])
        except ValueError:
            return False
        return await self.repo.room_visible_to_agent(
            room_id=room_id, agent_id=agent_id, owner_user_id=owner_user_id
        )


@dataclass(slots=True)
class DigestHealth:
    """Admin：最近会话线的摘要健康（失败原因/跳过/被替代计数），不含私聊正文。"""

    repo: SessionDigestRepository

    async def execute(self, *, limit: int = 50) -> dict:
        states = await self.repo.list_all_states(limit=limit)
        problem = [s for s in states if s.state == "failed" or s.last_error]
        return {
            "lines": [state_dict(state) for state in states],
            "count": len(states),
            "failed": len(problem),
            "pending": len([s for s in states if s.state == "pending"]),
            "running": len([s for s in states if s.state == "running"]),
        }


@dataclass(slots=True)
class RetrySessionDigest:
    """手动重试一条线：清退避/租约，让下一轮 worker 立刻能捡起来。"""

    repo: SessionDigestRepository

    async def execute(self, agent_id: UUID, line: str, *, now: datetime | None = None) -> bool:
        return await self.repo.retry_now(agent_id, line, now or now_cn())
