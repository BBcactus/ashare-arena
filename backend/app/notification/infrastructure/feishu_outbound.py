"""飞书出站适配器（设计 §4.9）：tenant_access_token 缓存 + 消息发送 + 卡片降级。

**这是全项目唯一发飞书出站 HTTP 的地方**（入站在 `feishu_callback.py` 只验签/解密）。
调用方向：`application/outbound.py` 的 dispatcher → 本模块的 `FeishuReplySender`，
且一定发生在业务事务提交之后（dispatcher 负责事务分段）。

凭证经 `resolve()` 解析（database 优先、env 兜底），不进日志。token 进程内短缓存：飞书
`expire` 是秒级有效期，提前 5 分钟刷新，避免边界过期。多进程部署时每个进程
各自持有 token（飞书允许同一 app 多 token），不引入 Redis 依赖。

卡片结构见 `notification/domain/delivery.py::build_reply_card`；卡片被飞书
schema 拒绝时降级成纯文本只发最终回复，仍算一次成功（`degraded=True` 进审计），
不把整条回复丢掉。
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urljoin

import httpx

from app.core.config import settings
from app.notification.application.channel_apps import resolve
from app.notification.application.outbound import (
    DeliveryResult,
    register_delivery_handler,
)
from app.notification.domain.channels import FEISHU_CHANNEL
from app.notification.domain.delivery import build_reply_card, card_fallback_text
from app.shared.events.domain.models import DeliveryItem
from app.shared.infra.db import session_scope
from app.shared.kernel.time import now_utc

logger = logging.getLogger(__name__)

__all__ = [
    "FeishuApiError",
    "FeishuClient",
    "FeishuNotConfigured",
    "FeishuReplySender",
    "notification_text",
]

#: token 提前刷新窗口（秒）
TOKEN_REFRESH_MARGIN_SECONDS = 300
#: 单次 HTTP 超时：dispatcher 每 3 秒一轮，卡住 10 秒就会压住下一轮
DEFAULT_TIMEOUT_SECONDS = 10.0
#: 飞书把「消息内容/卡片结构被拒」放在 230xxx（im 域参数类错误）。
#: 其他区间（token/权限/频控）不降级——降级也发不出去，只会掩盖根因。
_MESSAGE_CONTENT_ERROR_RANGE = (230000, 240000)


class FeishuNotConfigured(RuntimeError):
    """app_id / app_secret 未配置：出站整条链路不可用。"""


class FeishuApiError(RuntimeError):
    """飞书 OpenAPI 返回非 0 code 或传输层失败。"""

    def __init__(self, *, code: int, message: str, status_code: int | None) -> None:
        super().__init__(f"feishu code={code} status={status_code}: {message}")
        self.code = code
        self.message = message
        self.status_code = status_code

    @property
    def is_card_rejection(self) -> bool:
        """是否值得降级成纯文本重发（卡片 schema / 内容被拒）。"""
        if self.status_code in (400, 422):
            return True
        low, high = _MESSAGE_CONTENT_ERROR_RANGE
        return low <= self.code < high


class FeishuClient:
    """飞书 OpenAPI 的最小出站客户端（只做 token + 发消息）。"""

    def __init__(
        self,
        *,
        app_id: str,
        app_secret: str,
        base_url: str,
        http_client: httpx.AsyncClient | None = None,
        clock: Any = now_utc,
    ) -> None:
        self._app_id = app_id
        self._app_secret = app_secret
        self._base_url = base_url.rstrip("/") + "/"
        self._http = http_client or httpx.AsyncClient(timeout=DEFAULT_TIMEOUT_SECONDS)
        self._clock = clock
        self._token: str | None = None
        self._token_expires_at: datetime | None = None
        self._token_lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def tenant_access_token(self) -> str:
        """取 tenant_access_token（进程内缓存到过期前 5 分钟）。"""
        now = self._clock()
        if self._token and self._token_expires_at and now < self._token_expires_at:
            return self._token
        async with self._token_lock:
            # 双重检查：等锁期间别的协程可能已刷新
            if self._token and self._token_expires_at and now < self._token_expires_at:
                return self._token
            data = await self._post(
                "open-apis/auth/v3/tenant_access_token/internal",
                json={"app_id": self._app_id, "app_secret": self._app_secret},
            )
            token = str(data.get("tenant_access_token") or "")
            if not token:
                raise FeishuApiError(
                    code=int(data.get("code") or -1),
                    message="tenant_access_token 为空",
                    status_code=None,
                )
            expire = int(data.get("expire") or 7200)
            ttl = max(60, expire - TOKEN_REFRESH_MARGIN_SECONDS)
            self._token = token
            self._token_expires_at = now + timedelta(seconds=ttl)
            return token

    async def send_card(
        self,
        *,
        receive_id: str,
        receive_id_type: str,
        card: dict[str, Any],
    ) -> str:
        return await self._send_message(
            receive_id=receive_id,
            receive_id_type=receive_id_type,
            msg_type="interactive",
            content=json.dumps(card, ensure_ascii=False),
        )

    async def send_text(
        self, *, receive_id: str, receive_id_type: str, text: str
    ) -> str:
        return await self._send_message(
            receive_id=receive_id,
            receive_id_type=receive_id_type,
            msg_type="text",
            content=json.dumps({"text": text}, ensure_ascii=False),
        )

    async def _send_message(
        self,
        *,
        receive_id: str,
        receive_id_type: str,
        msg_type: str,
        content: str,
    ) -> str:
        token = await self.tenant_access_token()
        data = await self._post(
            "open-apis/im/v1/messages",
            params={"receive_id_type": receive_id_type},
            json={"receive_id": receive_id, "msg_type": msg_type, "content": content},
            headers={"Authorization": f"Bearer {token}"},
        )
        message_id = str((data.get("data") or {}).get("message_id") or "")
        if not message_id:
            raise FeishuApiError(
                code=int(data.get("code") or -1),
                message="飞书返回缺少 message_id",
                status_code=None,
            )
        return message_id

    async def _post(
        self,
        path: str,
        *,
        json: dict[str, Any],
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        url = urljoin(self._base_url, path)
        try:
            response = await self._http.post(
                url, json=json, params=params, headers=headers
            )
        except httpx.HTTPError as exc:
            # 传输层失败没有飞书 code：交给 dispatcher 按重试处理
            raise FeishuApiError(
                code=-1, message=f"transport: {exc}", status_code=None
            ) from exc
        try:
            data = response.json()
        except ValueError:
            data = {}
        code = int(data.get("code") or 0) if isinstance(data, dict) else 0
        if response.status_code >= 400 or code != 0:
            raise FeishuApiError(
                code=code or -1,
                message=str(data.get("msg") or response.text[:200]),
                status_code=response.status_code,
            )
        return data if isinstance(data, dict) else {}


def notification_text(payload: dict[str, Any]) -> str | None:
    """通知投递行（`payload={title, body}`）→ 一条飞书文本消息。

    通知不是回复：没有折叠面板，也不用卡片，直接用 `text` 消息。只缺标题或
    正文时发有的那一半；两者都空返回 `None`，由调用方按「载荷不认识」失败，
    不往飞书发一条空消息。
    """
    title = str(payload.get("title") or "").strip()
    body = str(payload.get("body") or "").strip()
    if title and body:
        return f"{title}\n\n{body}"
    return title or body or None


class FeishuReplySender:
    """`event_delivery` 的 feishu handler：回复发卡片（被拒降级文本），通知发文本。"""

    def __init__(
        self,
        *,
        client: FeishuClient | None = None,
        clock: Any = now_utc,
    ) -> None:
        self._client = client
        self._clock = clock
        #: 按 (app_id, secret) 缓存客户端：凭据没变就复用 tenant token，
        #: 页面改凭据后下一次投递自动换新客户端。
        self._cached_client: FeishuClient | None = None
        self._cached_key: tuple[str, str] | None = None

    async def _client_or_raise(self) -> FeishuClient:
        if self._client is not None:
            return self._client
        async with session_scope() as session:
            app = await resolve(session, FEISHU_CHANNEL, config=settings)
        if not app.configured or not app.enabled:
            raise FeishuNotConfigured("飞书出站凭据未配置或未启用")
        key = (app.app_id, app.secret)
        if self._cached_client is None or self._cached_key != key:
            self._cached_client = FeishuClient(
                app_id=app.app_id,
                app_secret=app.secret,
                base_url=settings.feishu_api_base,
                clock=self._clock,
            )
            self._cached_key = key
        return self._cached_client

    async def __call__(self, item: DeliveryItem) -> DeliveryResult:
        payload = item.payload or {}
        card = payload.get("card")
        if isinstance(card, dict):
            return await self._send_reply_card(item, payload, card)
        text = notification_text(payload)
        if text is None:
            return DeliveryResult.failure("投递载荷既无 card 快照，也不是通知文本")
        return await self._send_notification_text(item, payload, text)

    async def _send_notification_text(
        self, item: DeliveryItem, payload: dict[str, Any], text: str
    ) -> DeliveryResult:
        """通知文本：失败直接回 `failure`，退避重试由 dispatcher 统一处理。"""
        client = await self._client_or_raise()
        receive_id_type = str(payload.get("receive_id_type") or "open_id")
        try:
            message_id = await client.send_text(
                receive_id=item.consumer_id,
                receive_id_type=receive_id_type,
                text=text,
            )
        except FeishuApiError as exc:
            return DeliveryResult.failure(str(exc))
        return DeliveryResult.success(message_id)

    async def _send_reply_card(
        self, item: DeliveryItem, payload: dict[str, Any], card: dict[str, Any]
    ) -> DeliveryResult:
        """agent 回复卡片：被拒（schema 不兼容）时降级纯文本。"""
        receive_id_type = str(payload.get("receive_id_type") or "chat_id")
        receive_id = item.consumer_id
        client = await self._client_or_raise()

        try:
            message_id = await client.send_card(
                receive_id=receive_id,
                receive_id_type=receive_id_type,
                card=build_reply_card(card),
            )
            return DeliveryResult.success(message_id)
        except FeishuApiError as exc:
            if not exc.is_card_rejection:
                return DeliveryResult.failure(str(exc))
            logger.warning(
                "飞书卡片被拒，降级纯文本 delivery=%s code=%s msg=%s",
                item.id,
                exc.code,
                exc.message,
            )
            try:
                message_id = await client.send_text(
                    receive_id=receive_id,
                    receive_id_type=receive_id_type,
                    text=card_fallback_text(card),
                )
            except FeishuApiError as fallback_exc:
                return DeliveryResult.failure(
                    f"卡片被拒（{exc}），纯文本降级也失败（{fallback_exc}）"
                )
            return DeliveryResult.success(
                message_id, degraded=True, note=f"card rejected: {exc.code}"
            )


# import 即注册（main.py 显式 import 本模块）。测试可再注册假 handler 覆盖。
_default_sender = FeishuReplySender()
register_delivery_handler(FEISHU_CHANNEL, _default_sender)
