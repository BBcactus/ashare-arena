"""`ReportPrompt`：listener 每轮上报实际使用的 prompt（`docs/prompt-management.md` §6）。

设计要点：
- **服务端说了算**：sha256 / 字符数服务端重算，sections 区间服务端校验；客户端上报的
  派生值一律忽略。
- **幂等**：重复上报（网络重试）不报错，返回 `created=False` + 已有 id。
- **不阻断**：用例本身抛领域异常只影响这次上报；listener 侧 catch 后继续 spawn。
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from app.agent.domain.prompt import (
    SYSTEM_CHANNELS,
    VARIANTS,
    PromptSnapshot,
    PromptStorePort,
    normalize_content,
    trim_sections,
    validate_sections,
)
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import now_utc, to_utc

#: 元数据字段长度上限：审计表不是正文仓库，过长的自由文本没有查询价值
_MAX_META_CHARS = 200


def _text(value: Any, *, limit: int = _MAX_META_CHARS) -> str:
    return str(value or "")[:limit]


def _optional_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@dataclass(slots=True)
class ReportPrompt:
    store: PromptStorePort
    #: 允许测试注入固定时钟；生产用 `now_utc()`
    clock: Callable[[], datetime] = now_utc

    async def execute(
        self,
        *,
        agent_id: UUID,
        session_id: str,
        variant: str,
        content: str,
        attempt: int = 0,
        run_id: int | None = None,
        batch_id: str = "",
        used: bool = False,
        rotated: bool = False,
        transport: str = "",
        cli: str = "",
        listener_version: str = "",
        origin: str = "",
        access: str = "held",
        trigger_event_id: int | None = None,
        sections: list[dict[str, Any]] | None = None,
        session: dict[str, Any] | None = None,
        reported_at: datetime | None = None,
        system_channel: str | None = None,
        system_chars: int | None = None,
        context_session_id: str | None = None,
    ) -> dict[str, Any]:
        session_id = str(session_id or "").strip()
        if not session_id:
            raise InvalidArgument("session_id 不能为空", detail={"field": "session_id"})
        if len(session_id) > _MAX_META_CHARS:
            raise InvalidArgument("session_id 过长", detail={"field": "session_id"})
        if variant not in VARIANTS:
            raise InvalidArgument(
                "variant 只能是 full / resume",
                detail={"field": "variant", "value": variant},
            )
        if attempt < 0:
            raise InvalidArgument("attempt 不能为负", detail={"field": "attempt"})
        if attempt > 32767:
            raise InvalidArgument("attempt 超出范围", detail={"field": "attempt"})
        if not isinstance(content, str):
            raise InvalidArgument("content 必须是字符串", detail={"field": "content"})
        # system 通道（item 227）：空/缺省 = 老 listener 没上报，落 NULL 而不是编一个
        # inline 进去（历史行真值未知）；给了就必须是四条已知通道之一。
        channel = _text(system_channel, limit=32) or None
        if channel is not None and channel not in SYSTEM_CHANNELS:
            raise InvalidArgument(
                "system_channel 只能是 inline / cli_flag / acp_session_new / reused",
                detail={"field": "system_channel", "value": channel},
            )
        static_chars = _optional_int(system_chars)
        if static_chars is not None and static_chars < 0:
            raise InvalidArgument(
                "system_chars 不能为负", detail={"field": "system_chars"}
            )
        # CLI 会话号（item 243 S1b）：空/缺省 = 本轮没建也没续会话（或老 listener
        # 没上报），落 NULL 让读侧显示「未分组」——**不回填、不按 prefix 猜**。
        context_session = _text(context_session_id) or None

        cleaned, digest, chars, truncated, scrub_spans = normalize_content(content)
        spans, sections_ok = validate_sections(
            sections, limit=len(cleaned), scrub_spans=scrub_spans
        )
        spans = trim_sections(spans, chars)
        moment = to_utc(reported_at) if reported_at is not None else to_utc(self.clock())
        snapshot = PromptSnapshot(
            agent_id=agent_id,
            session_id=session_id,
            variant=variant,
            attempt=int(attempt),
            content=cleaned,
            content_sha256=digest,
            content_chars=chars,
            truncated=truncated,
            sections=tuple(spans),
            sections_ok=sections_ok,
            reported_at=moment,
            run_id=_optional_int(run_id),
            batch_id=_text(batch_id),
            used=bool(used),
            rotated=bool(rotated),
            transport=_text(transport, limit=32),
            cli=_text(cli, limit=64),
            listener_version=_text(listener_version, limit=32),
            origin=_text(origin),
            access="full" if access == "full" else "held",
            trigger_event_id=_optional_int(trigger_event_id),
            session=session if isinstance(session, dict) else {},
            system_channel=channel,
            system_chars=static_chars,
            context_session_id=context_session,
        )
        row_id, created = await self.store.insert_if_absent(snapshot)
        return {
            "id": row_id,
            "created": created,
            "sections_ok": sections_ok,
            "truncated": truncated,
            "content_chars": chars,
        }
