"""外部 IM 入站回调（S2：飞书）。`docs/design/event-driven-channels-feishu.md` §3.2。

链路只有一条：飞书回调 → **验签/解密**（`FeishuCallbackAdapter`）→ **归一化**
（`InboundMessage`）→ **判定该投给谁**（`HandleFeishuInbound`）→ **复用现有用例**
（`SendDirective` / `SendRoomMessage`）→ 审计。不新建事件类型、不另写投递链路。

安全边界（设计 §3.3）：`feishu:` 前缀进 `access_for_origin` 的 FULL 白名单，
**本文件是全仓唯一构造 `feishu:` origin 的地方**（`feishu_origin()` 的返回值直接
来自验签 + 绑定 + `trusted` 三重校验后的身份映射），由
`tests/test_feishu_inbound.py` 的字面量扫描兜住。
"""
from __future__ import annotations

import logging
from collections.abc import Mapping

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.agent.application.chat import SendDirective
from app.agent.application.rooms import SendRoomMessage
from app.agent.infrastructure.room_repository import SqlRoomRepository
from app.agent.infrastructure.sql_repository import (
    SqlAgentRepository,
    SqlConversationRepository,
)
from app.core.config import settings
from app.notification.application.channel_apps import ResolvedApp, resolve
from app.notification.application.channel_identities import PairByLinkCode
from app.notification.application.feishu_inbound import HandleFeishuInbound
from app.notification.domain.channels import (
    FEISHU_CHANNEL,
    INBOUND_ACTION_DIRECTIVE,
    INBOUND_ACTION_IGNORE,
    ChannelNotConfigured,
    InboundMessage,
    InboundPlan,
    InboundRejected,
)
from app.notification.infrastructure.channel_repository import SqlChannelRepository
from app.notification.infrastructure.feishu_callback import (
    FeishuAppConfig,
    FeishuCallbackAdapter,
    FeishuChallenge,
    FeishuIgnored,
)
from app.notification.infrastructure.feishu_outbound import FeishuClient
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.events.application.publish import PublishEvent
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.trace import new_trace_id

router = APIRouter(prefix="/api/v1", tags=["channel"])

logger = logging.getLogger(__name__)

async def _resolve_app():
    """当前生效凭据（database 优先、env 兜底）；不完整/未启用 → 503。"""
    async with session_scope() as session:
        app = await resolve(session, FEISHU_CHANNEL, config=settings)
    if not app.configured or not app.enabled:
        raise ChannelNotConfigured("飞书回调凭据未配置或未启用")
    return app


async def _adapter() -> FeishuCallbackAdapter:
    """当前生效凭据 → 验签适配器。

    每次回调都解析一次：页面改凭据后立即生效，不依赖重启。凭据不全（含主密钥
    缺失）回 503 `channel.not_configured`，不接无法验签的请求。
    """
    app = await _resolve_app()
    return FeishuCallbackAdapter(
        FeishuAppConfig(
            app_id=app.app_id,
            verification_token=app.verification_token,
            encrypt_key=app.encrypt_key,
            signature_tolerance_seconds=settings.feishu_signature_tolerance_seconds,
        )
    )


@router.post("/channels/feishu/events")
async def feishu_events(request: Request):
    """飞书事件回调（URL 校验 + `im.message.receive_v1`）。

    用**原始 body** 验签（重新 `json.dumps` 过一遍会改空白，签名必然对不上），
    所以这里不用 pydantic 的请求体模型。
    """
    raw_body = await request.body()
    headers: Mapping[str, str] = request.headers
    trace_id = request.headers.get("x-trace-id") or new_trace_id()

    app = await _resolve_app()
    decoded = FeishuCallbackAdapter(
        FeishuAppConfig(
            app_id=app.app_id,
            verification_token=app.verification_token,
            encrypt_key=app.encrypt_key,
            signature_tolerance_seconds=settings.feishu_signature_tolerance_seconds,
        )
    ).receive(raw_body=raw_body, headers=headers)
    if isinstance(decoded, FeishuChallenge):
        # 配置回调地址时的一次性握手：原样回，不落库、不发事件
        return JSONResponse({"challenge": decoded.challenge})
    if isinstance(decoded, FeishuIgnored):
        if decoded.reason == "attachment_unsupported":
            # 明确「收到了但不支持」，不静默丢（设计 §3.5）
            async with session_scope() as session:
                await audit_record(
                    session,
                    AuditRecord(
                        actor_type="system",
                        actor_id=FEISHU_CHANNEL,
                        action="channel.attachment_unsupported",
                        result="rejected",
                        subject_type="system",
                        trace_id=trace_id,
                        detail={"reason": decoded.reason},
                    ),
                )
        return api_ok({"status": "ignored", "reason": decoded.reason})

    return await _dispatch(decoded, trace_id=trace_id, app=app)


async def _dispatch(message: InboundMessage, *, trace_id: str, app: ResolvedApp | None = None):
    paired_agent_name: str | None = None
    paired_agent_id: str | None = None
    fact: dict = {}
    async with session_scope() as session:
        repository = SqlChannelRepository(session)
        try:
            plan = await HandleFeishuInbound(
                repository, pairing=PairByLinkCode(repository)
            ).execute(message)
        except InboundRejected as exc:
            # session_scope 遇异常会 rollback；审计要留下，所以先提交再抛
            await audit_record(
                session,
                AuditRecord(
                    actor_type="system",
                    actor_id=FEISHU_CHANNEL,
                    action="channel.inbound_rejected",
                    result="rejected",
                    subject_type="system",
                    subject_id=message.chat_id,
                    trace_id=trace_id,
                    detail=dict(exc.detail or {}),
                ),
            )
            await session.commit()
            raise

        if plan.action == INBOUND_ACTION_IGNORE and plan.reason == "paired":
            # 配对成功：审计只记「谁连上了哪个 agent」，配对码本身绝不进 detail
            # （bearer secret）。回执尽力发，失败不影响已建立的绑定。
            await audit_record(
                session,
                AuditRecord(
                    actor_type="owner",
                    actor_id=str(plan.user_id),
                    action="channel.identity.link",
                    result="success",
                    subject_type="channel_identity",
                    subject_id=message.sender_external_id,
                    trace_id=trace_id,
                    detail={
                        "channel": message.channel,
                        "chat_id": message.chat_id,
                        "chat_type": message.chat_type,
                        "agent_id": str(plan.agent_id) if plan.agent_id else None,
                    },
                ),
            )
            # 回执在事务提交后再发：发送耗时不占着数据库连接，也避免飞书超时
            # 重投时第二个请求看到「码已消费」而误报无效。
            paired_agent_name = plan.content
            paired_agent_id = str(plan.agent_id) if plan.agent_id else None

        elif plan.action == INBOUND_ACTION_IGNORE:
            # 归一化后仍不构成指令（bot 已在上层丢；这里是空文本一类）
            return api_ok({"status": "ignored", "reason": plan.reason})

        else:
            fact = await _deliver(plan, message, trace_id=trace_id, session=session)
            await audit_record(
                session,
                AuditRecord(
                    actor_type="owner",
                    actor_id=str(plan.user_id),
                    action="channel.inbound",
                    result="success",
                    subject_type="chat_message",
                    subject_id=str(fact["message_id"]),
                    trace_id=trace_id,
                    detail={
                        "channel": message.channel,
                        "chat_id": message.chat_id,
                        "external_message_id": message.external_message_id,
                        "origin": plan.origin,
                        "agent_id": str(plan.agent_id) if plan.agent_id else None,
                        "room_id": plan.room_id,
                        "targets": [str(a) for a in (fact["targets"] or [])],
                        "deduped": fact["deduped"],
                    },
                ),
            )
    # 事务已提交（session_scope 正常退出）再发回执 / 组装响应
    if paired_agent_name is not None:
        await _send_paired_receipt(message, agent_name=paired_agent_name, app=app)
        return api_ok(
            {
                "status": "paired",
                "agent_id": paired_agent_id,
                "agent_name": paired_agent_name,
            }
        )
    return api_ok(
        {
            "status": "accepted",
            "message_id": fact["message_id"],
            "deduped": fact["deduped"],
            "woken_agents": fact["woken_agents"],
        }
    )


async def _send_paired_receipt(
    message: InboundMessage, *, agent_name: str, app: ResolvedApp | None
) -> None:
    """回「已连接：<agent 名>」；这是配对链路唯一的出站消息，不经过 dispatcher。"""
    if app is None or not app.secret:
        return
    client = FeishuClient(
        app_id=app.app_id,
        app_secret=app.secret,
        base_url=settings.feishu_api_base,
    )
    try:
        await client.send_text(
            receive_id=message.chat_id,
            receive_id_type="chat_id",
            text=f"已连接：{agent_name}",
        )
    except Exception:  # noqa: BLE001 — 回执失败不回滚绑定，也不暴露凭据
        logger.warning("feishu paired receipt failed chat_id=%s", message.chat_id)
    finally:
        await client.aclose()


async def _deliver(plan: InboundPlan, message: InboundMessage, *, trace_id: str, session) -> dict:
    """把计划交给现有用例，返回统一形状（id / targets / deduped / woken）。"""
    if plan.action == INBOUND_ACTION_DIRECTIVE:
        assert plan.agent_id is not None
        result = await SendDirective(
            SqlAgentRepository(session),
            PublishEvent(SqlEventStore(session)),
            conversations=SqlConversationRepository(session),
        ).execute(
            agent_id=plan.agent_id,
            content=plan.content,
            trace_id=trace_id,
            client_message_id=plan.client_message_id,
            origin=plan.origin,
            event_meta=plan.event_meta,
        )
        return {
            "message_id": result["message"]["id"],
            "targets": [plan.agent_id],
            "deduped": bool(result.get("deduped")),
            "woken_agents": result.get("woken_agents") or [],
        }

    assert plan.room_id is not None and plan.owner_user_id is not None
    assert plan.user_id is not None
    result = await SendRoomMessage(
        SqlRoomRepository(session), PublishEvent(SqlEventStore(session))
    ).execute(
        room_id=plan.room_id,
        owner_user_id=plan.owner_user_id,
        user_id=plan.user_id,
        content=plan.content,
        client_message_id=plan.client_message_id,
        target_agent_ids=(
            list(plan.target_agent_ids) if plan.target_agent_ids is not None else None
        ),
        origin=plan.origin,
        event_meta=plan.event_meta,
    )
    return {
        "message_id": result["message"]["id"],
        "targets": result.get("targets") or [],
        "deduped": bool(result.get("deduped")),
        "woken_agents": result.get("woken_agents") or [],
    }
