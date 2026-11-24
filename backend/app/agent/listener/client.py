
"""Listener ↔ 平台的 HTTP 客户端（只走 REST，不直连数据库）。

三条通道：
- `stream_wakes`：SSE 长连接（`GET /agent/events/stream`），唤醒即时到达；
- `claim`：轮询兜底（`POST /wakes/claim`），长连接断了不漏事件；
- `done`：收尾（`POST /agent/wake/done`），幂等。
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)

#: SSE 读超时要比服务端心跳间隔（15s）宽，否则会把正常静默当断线
SSE_READ_TIMEOUT_SECONDS = 60.0


class ArenaError(RuntimeError):
    """平台返回非 0 code 或网络不可达。"""


class ArenaClient:
    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        *,
        timeout: float = 30.0,
        listener_id: str = "",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.listener_id = listener_id or f"pid{os.getpid()}"
        self.timeout = timeout
        #: 复用连接：每轮对话几十次 POST，新建 TCP/TLS 会拖慢首字与收尾
        self._http: httpx.AsyncClient | None = None

    def _shared(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(timeout=self.timeout)
        return self._http

    async def aclose(self) -> None:
        if self._http is not None and not self._http.is_closed:
            await self._http.aclose()
        self._http = None

    @property
    def _headers(self) -> dict[str, str]:
        headers = {"accept": "application/json"}
        if self.api_key:
            headers["authorization"] = f"Bearer {self.api_key}"
        headers["x-arena-listener"] = self.listener_id
        return headers

    def _url(self, path: str) -> str:
        return f"{self.base_url}/api/v1{path}"

    def _unwrap(self, payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("code") != 0:
            raise ArenaError(str(payload.get("message") or "平台返回错误"))
        return payload.get("data") or {}

    async def start_message(self, content: str) -> int | None:
        """开一条 agent 消息（streaming 标记），返回 message_id。"""
        try:
            data = await self._post(
                "/chat/messages/agent",
                {"content": content, "meta": {"streaming": True, "seq": 0}},
            )
            fact = data.get("fact") or {}
            mid = fact.get("id") or (fact.get("message") or {}).get("id")
            return int(mid or 0) or None
        except Exception:  # noqa: BLE001 - 流式失败要能退回一次性发送
            return None

    async def chunk(self, message_id: int, delta: str) -> None:
        try:
            await self._post(f"/chat/messages/{message_id}/chunk", {"delta": delta})
        except Exception:  # noqa: BLE001 - 单个增量丢了不影响收尾
            return

    async def finish_message(self, message_id: int) -> None:
        try:
            await self._post(f"/chat/messages/{message_id}/finish", {})
        except Exception:  # noqa: BLE001 - 收尾失败不影响主流程
            return

    async def turn_events(
        self, batch_id: str, events: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """把一批 turn 事件写回平台（`source_event_id` 幂等，重发不重复写）。"""
        return await self._post(
            f"/turns/{quote(str(batch_id), safe='')}/events", {"events": events}
        )

    async def turn_state(self, batch_id: str) -> dict[str, bool]:
        """这一轮的状态：是否被要求中断（`cancelled`）+ 是否已有终态事件（`finished`）。

        `finished` 用来做「重投幂等跳过」：同一个 batch 已经写出 done/error，就说明
        上一轮已经收尾，重投进来的唤醒不该再跑一遍 CLI（item 168 的重投环）。
        查询失败一律返回 `{"cancelled": False, "finished": False}`——一次查询抖动
        不能让本该执行的唤醒被跳过，也不能让它因为查不到 cancel 就永远不中断。
        """
        try:
            response = await self._shared().get(
                self._url(f"/turns/{quote(str(batch_id), safe='')}/cancel"),
                headers=self._headers,
            )
            response.raise_for_status()
            fact = self._unwrap(response.json()).get("fact") or {}
            return {
                "cancelled": bool(fact.get("cancelled")),
                "finished": bool(fact.get("finished")),
            }
        except Exception:  # noqa: BLE001 - 查询失败当成「没要求中断、还没结束」，下一拍再试
            return {"cancelled": False, "finished": False}

    async def turn_cancel_requested(self, batch_id: str) -> bool:
        """本轮是否被用户要求中断（listener 流式中每秒问一次）。"""
        return (await self.turn_state(batch_id))["cancelled"]

    async def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        response = await self._shared().post(
            self._url(path), json=body, headers=self._headers
        )
        response.raise_for_status()
        return self._unwrap(response.json())

    async def cli_session(self, cli: str) -> str:
        """问平台要上一轮的 CLI 会话号（拿不到就空串 = 走全量 prompt）。"""
        try:
            response = await self._shared().get(
                self._url("/cli-session"), params={"cli": cli}, headers=self._headers
            )
            response.raise_for_status()
            fact = self._unwrap(response.json()).get("fact") or {}
            return str(fact.get("session_id") or "")
        except Exception:  # noqa: BLE001 - 续用只是优化，失败退回全量
            return ""

    async def set_cli_session(self, cli: str, session_id: str) -> None:
        """记下 CLI 会话号（空串 = 清除），供下一轮 `--resume`。"""
        try:
            await self._put("/cli-session", {"cli": cli, "session_id": session_id})
        except Exception:  # noqa: BLE001 - 记不住只是下一轮慢一点
            logger.warning("写 cli_session 失败（cli=%s）", cli)

    async def _put(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        response = await self._shared().put(
            self._url(path), json=body, headers=self._headers
        )
        response.raise_for_status()
        return self._unwrap(response.json())

    async def heartbeat(
        self,
        active_runs: Sequence[int] = (),
        run_tokens: Mapping[int, int] | None = None,
    ) -> dict | None:
        """打一次在线心跳（失败静默：在线只是观测，不影响干活）。

        顺带自报版本与能力：用户在「我的 agent」上就能看到跑的是哪一版、缺哪些功能，
        不用登到机器上翻日志。`active_runs` 是本机正在跑的 `run_id`，服务端据此
        给 run 打存活时间戳——不传（`--once` 自检）就当没有在跑的。

        `run_tokens`（`{run_id: 本轮累计 token}`，item 111 / S3）只报**正在跑的**那几条：
        一轮 20 分钟的研究在收尾前也要能看到进度。老平台不认这个字段，多传无副作用。
        """
        from app.agent.listener import CAPABILITIES, __version__

        body: dict[str, Any] = {
            "endpoint": self.base_url,
            "version": __version__,
            "capabilities": list(CAPABILITIES),
            "active_runs": sorted(active_runs),
        }
        progress = {
            int(run_id): int(tokens)
            for run_id, tokens in (run_tokens or {}).items()
            if int(tokens) > 0
        }
        if progress:
            body["run_tokens"] = {str(run_id): tokens for run_id, tokens in progress.items()}

        try:
            return await self._post("/agent/heartbeat", body)
        except Exception:  # noqa: BLE001 - 心跳失败不该打断唤醒循环
            return None

    async def download_package(self) -> bytes | None:
        """下载运行包（自更新用）。失败返回 None，不抛异常。"""
        try:
            response = await self._shared().get(
                self._url("/listener/package"), headers=self._headers
            )
            response.raise_for_status()
            return response.content
        except Exception:  # noqa: BLE001 - 更新失败只是这次不更，下次心跳再试
            return None

    async def say(self, content: str) -> dict | None:
        """往会话里发一条 agent 消息（listener 上线/下线都该让用户看得见）。"""
        try:
            return await self._post("/chat/messages/agent", {"content": content})
        except Exception:  # noqa: BLE001 - 报话失败不影响干活
            return None

    async def room_reply(
        self, room_id: int, content: str, *, batch_id: str | None = None
    ) -> dict[str, Any] | None:
        """把群聊一轮的回复写回房间（同一 batch 重发不重复落库）。"""
        try:
            return await self._post(
                f"/agent/rooms/{int(room_id)}/messages",
                {"content": content[:4000], "batch_id": batch_id},
            )
        except Exception:  # noqa: BLE001 - 群聊回灌失败不该拖垮整轮
            return None

    async def claim(self, *, agent_id: int | None = None, limit: int = 5) -> list[dict]:
        """取走待投递的唤醒项（幂等：同一 wake 不会被两个 listener 同时拿到）。"""
        params: dict[str, Any] = {"limit": limit}
        if agent_id is not None:
            params["agent_id"] = agent_id
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(
                self._url("/wakes/claim"), params=params, headers=self._headers
            )
            response.raise_for_status()
            data = self._unwrap(response.json())
        return list(data.get("items") or [])

    async def done(
        self,
        *,
        session_id: str,
        outcome: str,
        summary: str = "",
        next_at: str | None = None,
        token_used: int = 0,
        usage: Mapping[str, int | str] | None = None,
    ) -> dict[str, Any]:
        """收尾一轮。

        `usage` 是 `TokenUsage.wire()` 的输出（见 `listener/usage.py`）：拿到用量时带
        input/output/cache_read/cache_write 四个计数，**没拿到时只带 `usage_source`**，
        服务端据此把这一轮记成「未计量」并按估算记账——不能传 0 假装零消耗。
        """
        body: dict[str, Any] = {
            "session_id": session_id,
            "outcome": outcome,
            "summary": summary,
            "next_at": next_at,
            "token_used": token_used,
        }
        if usage:
            body.update(usage)
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(
                self._url("/agent/wake/done"), json=body, headers=self._headers
            )
            response.raise_for_status()
            return self._unwrap(response.json())

    async def pending_directives(
        self, *, after_id: int | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        """未处理的用户指令（离线队列）：这一轮要把它们合并成一份 prompt。

        读失败返回空列表——合并是优化，不能让它挡掉唤醒本身（回落到单条 payload）。
        """
        params: dict[str, Any] = {"limit": limit}
        if after_id is not None:
            params["after_id"] = after_id
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.get(
                    self._url("/chat/pending"), params=params, headers=self._headers
                )
                response.raise_for_status()
                data = self._unwrap(response.json())
            return list((data.get("fact") or {}).get("items") or [])
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            logger.warning("读未处理指令失败（按单条执行）：%s", exc)
            return []

    async def desk(self) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.get(self._url("/desk"), headers=self._headers)
                response.raise_for_status()
                return self._unwrap(response.json()).get("fact") or {}
        except (httpx.HTTPError, ArenaError) as exc:  # 上下文包缺失不该挡住唤醒
            logger.warning("读 desk 失败：%s", exc)
            return {}

    async def recent_events(self, limit: int = 10) -> list[dict[str, Any]]:
        """最近事件：合并投递后一次唤醒可能代表一批事件，读回来补全上下文。"""
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.get(
                    self._url("/events"),
                    params={"limit": limit},
                    headers=self._headers,
                )
                response.raise_for_status()
                return list(self._unwrap(response.json()).get("events") or [])
        except (httpx.HTTPError, KeyError, ValueError):
            return []

    async def notes(self, limit: int = 3) -> list[dict[str, Any]]:
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.get(
                    self._url("/notes"),
                    params={"limit": limit},
                    headers=self._headers,
                )
                response.raise_for_status()
                fact = self._unwrap(response.json()).get("fact") or {}
                return list(fact.get("items") or [])
        except (httpx.HTTPError, ArenaError) as exc:
            logger.warning("读 notes 失败：%s", exc)
            return []

    async def me(self) -> dict[str, Any]:
        """`GET /agent/me` 的 data 是扁平的（agent_id/name/mandate/auto_level…）。"""
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.get(self._url("/agent/me"), headers=self._headers)
            response.raise_for_status()
            return self._unwrap(response.json())

    async def stream_wakes(self, *, agent_id: int) -> AsyncIterator[dict[str, Any]]:
        """SSE 长连接：服务端推一条唤醒就 yield 一次；断线由调用方退避重连。"""
        timeout = httpx.Timeout(self.timeout, read=SSE_READ_TIMEOUT_SECONDS)
        async with httpx.AsyncClient(timeout=timeout) as client, client.stream(
            "GET",
            self._url("/agent/events/stream"),
            params={"agent_id": agent_id},
            headers=self._headers,
        ) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                text = line.strip()
                if not text or text.startswith((":", "event:")):
                    continue
                if not text.startswith("data:"):
                    continue
                raw = text[len("data:") :].strip()
                try:
                    yield json.loads(raw)
                except json.JSONDecodeError:
                    logger.warning("SSE 载荷不是 JSON：%s", raw[:200])
