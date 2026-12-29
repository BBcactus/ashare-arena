
"""Listener ↔ 平台的 HTTP 客户端（只走 REST，不直连数据库）。

三条通道：
- `stream_wakes`：SSE 长连接（`GET /agent/events/stream`），唤醒即时到达；
- `claim`：轮询兜底（`POST /wakes/claim`），长连接断了不漏事件；
- `done`：收尾（`POST /agent/wake/done`），幂等。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from app.agent.listener.updater import is_valid_version

logger = logging.getLogger(__name__)

#: SSE 读超时要比服务端心跳间隔（15s）宽，否则会把正常静默当断线
SSE_READ_TIMEOUT_SECONDS = 60.0
#: 技能包下载上限：正常包几百 KB，超过这个数说明下到了错误页面/代理，直接拒绝
MAX_SKILL_ZIP_BYTES = 8 * 1024 * 1024
#: 运行包上限：正常包几 MB；超过说明响应不是运行包（或服务端异常），不落盘
MAX_PACKAGE_BYTES = 64 * 1024 * 1024

#: 「这轮回执已经过期」的服务端应答：新平台是 200 + `run_expired`；旧平台还是
#: 409 `wake.run_replaced` / 422「此回执的运行编号已失效」。文案只给旧平台兜底，
#: 主干判据是错误码。
EXPIRED_DONE_CODES = frozenset({"wake.run_replaced"})
EXPIRED_DONE_MARKERS = ("运行编号已失效",)


def _expired_done_response(response: httpx.Response) -> bool:
    """旧平台把过期回执当错误回：认出它，按「已丢弃」处理而不是抛异常。

    错误信封是 `{code: <HTTP 状态码>, message, data: {code: "wake.run_replaced", ...}}`
    （`shared/kernel/envelope.py`）：机器码在 `data.code`，顶层是数字。422 那条没带
    机器码，只能按文案认。
    """
    if response.status_code not in (409, 422):
        return False
    try:
        payload = response.json()
    except ValueError:
        return False
    if not isinstance(payload, dict):
        return False
    data = payload.get("data")
    data = data if isinstance(data, dict) else {}
    codes = {str(payload.get("code") or ""), str(data.get("code") or "")}
    if codes & EXPIRED_DONE_CODES:
        return True
    message = " ".join(
        str(part)
        for part in (
            payload.get("message"),
            payload.get("detail"),
            data.get("message"),
            data.get("detail"),
        )
        if part
    )
    return any(marker in message for marker in EXPIRED_DONE_MARKERS)


class ArenaError(RuntimeError):
    """平台返回非 0 code 或网络不可达。"""


class MemoryFileConflict(ArenaError):
    """上传记忆快照撞版本（409）：`current` 是服务端当前那份（含正文）。

    调用方必须把 `current.content` 另存成本地 `*.server.md`，本地版本保留——
    「冲突保留两份」是 owner 定的口径，任何一边都不自动覆盖。
    """

    def __init__(self, message: str, *, current: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.current: dict[str, Any] = current or {}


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

    async def set_cli_session(
        self, cli: str, session_id: str, *, batch_id: str = ""
    ) -> None:
        """记下 CLI 会话号（空串 = 清除），供下一轮 `--resume`。

        `batch_id` 只让服务端把 ACP 记录对回产生它的那轮消息（`/resume` 历史摘要用），
        旧服务端不认识这个字段会忽略，不影响写入。
        """
        body: dict[str, Any] = {"cli": cli, "session_id": session_id}
        if batch_id:
            body["batch_id"] = batch_id
        try:
            await self._put("/cli-session", body)
        except Exception:  # noqa: BLE001 - 记不住只是下一轮慢一点
            logger.warning("写 cli_session 失败（cli=%s）", cli)

    async def set_cli_session_cas(
        self,
        cli: str,
        session_id: str,
        *,
        expected: str,
        batch_id: str = "",
    ) -> bool:
        """带 CAS 的 ACP 记录写回：只有服务端当前值仍是 `expected` 才写入。

        返回 False 表示记录已被并发更新（通常是新的 `session_rotate` 请求），
        调用方必须重读、合并后再试，不能把新请求覆盖掉。网络失败也返回 False：
        本轮写不进去只是下一轮重新加载，丢请求会让用户以为换过了会话。
        """
        body: dict[str, Any] = {
            "cli": cli,
            "session_id": session_id,
            "expected": expected,
        }
        if batch_id:
            body["batch_id"] = batch_id
        try:
            fact = (await self._put("/cli-session", body)).get("fact") or {}
        except Exception:  # noqa: BLE001 - 写回失败由调用方决定是否重试
            logger.warning("CAS 写 cli_session 失败（cli=%s）", cli)
            return False
        return bool(fact.get("applied", True))

    async def _put(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        response = await self._shared().put(
            self._url(path), json=body, headers=self._headers
        )
        response.raise_for_status()
        return self._unwrap(response.json())

    async def session_policy(self) -> dict[str, Any]:
        """读服务端下发的会话策略；失败返回空 dict（按默认 `continuous` 跑）。

        策略是优化，不是安全边界：拿不到时不能因此拒绝唤醒，也不能伪造「已重建」。
        """
        try:
            response = await self._shared().get(
                self._url("/agent/session-policy"), headers=self._headers
            )
            response.raise_for_status()
            fact = self._unwrap(response.json()).get("fact") or {}
            return fact if isinstance(fact, dict) else {}
        except Exception:  # noqa: BLE001 - 服务端不可达时退回默认策略
            logger.warning("读取 session_policy 失败，按默认策略继续")
            return {}

    async def model_selection(self) -> dict[str, Any]:
        """读服务端保存的 ACP 模型选择；读不到返回空 dict（不发猜值）。"""
        try:
            response = await self._shared().get(
                self._url("/agent/model-selection"), headers=self._headers
            )
            response.raise_for_status()
            fact = self._unwrap(response.json()).get("fact") or {}
            return fact if isinstance(fact, dict) else {}
        except Exception:  # noqa: BLE001 - 读取失败不阻止唤醒，但绝不猜模型
            logger.warning("读取模型选择失败，本轮不发送 model config option")
            return {}

    async def report_model_options(
        self,
        *,
        config_options: list[dict[str, Any]],
        observed: bool,
        transport: str = "",
        cli: str = "",
        source: str = "turn_session",
        at: float | None = None,
    ) -> None:
        """上报握手观测到的 configOptions（含来源与观测时间）；失败只记日志，不影响轮次。"""
        body: dict[str, Any] = {
            "config_options": config_options,
            "observed": bool(observed),
            "transport": transport,
            "cli": cli,
            "source": source,
        }
        if at is not None:
            body["at"] = float(at)
        try:
            await self._post("/agent/model-selection/observed", body)
        except Exception:  # noqa: BLE001 - 观测是解释性事实
            logger.warning("上报模型选项观测失败（observed=%s）", observed)

    async def report_session_switch(
        self,
        *,
        reason: str,
        mode: str = "",
        transport: str = "",
        session_id: str = "",
    ) -> None:
        """上报最近一次换会话原因（短句）；失败只记日志，不影响轮次。"""
        try:
            await self._post(
                "/agent/session/switch",
                {
                    "reason": reason,
                    "mode": mode,
                    "transport": transport,
                    "session_id": session_id,
                },
            )
        except Exception:  # noqa: BLE001 - 只是解释性信息
            logger.warning("上报 session switch 失败（reason=%s）", reason)

    async def consume_session_rotate(
        self, *, request_id: str = "", requested_at: float = 0.0, line: str = ""
    ) -> dict[str, Any]:
        """消费轮换标记（成功换会话后调用）；失败返回空 dict，下一轮会再尝试。"""
        try:
            response = await self._shared().post(
                self._url("/agent/session/rotate/consume"),
                json={"request_id": request_id, "requested_at": requested_at, "line": line},
                headers=self._headers,
            )
            response.raise_for_status()
            fact = self._unwrap(response.json()).get("fact") or {}
            return fact if isinstance(fact, dict) else {}
        except Exception:  # noqa: BLE001 - 消费失败不是轮次失败
            logger.warning("消费 session rotate 失败（request_id=%s）", request_id)
            return {}

    async def room_messages(
        self, room_id: int, *, limit: int = 8, before_id: int | None = None
    ) -> list[dict[str, Any]]:
        """取当前房间会话线最近几条消息（交接卡用；只返回本房间可见消息）。"""
        try:
            params: dict[str, Any] = {"limit": max(1, min(int(limit), 50))}
            if before_id is not None:
                params["before_id"] = int(before_id)
            response = await self._shared().get(
                self._url(f"/agent/rooms/{int(room_id)}/messages"),
                params=params,
                headers=self._headers,
            )
            response.raise_for_status()
            fact = self._unwrap(response.json()).get("fact") or {}
            items = fact.get("items") if isinstance(fact, dict) else None
            return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []
        except Exception:  # noqa: BLE001 - 交接取不到就只给元数据，不能让轮次失败
            logger.warning("读取房间 %s 消息失败（交接卡只给元数据）", room_id)
            return []

    # -- 记忆文件快照（item 243 S4，`docs/agent-memory.md` §3）-------------

    async def memory_files(self, agent_id: str) -> list[dict[str, Any]] | None:
        """拉服务端记忆快照（含正文）。失败返回 `None`：本轮沿用本地文件，绝不清空。"""
        try:
            response = await self._shared().get(
                self._url(f"/agents/{agent_id}/memory/files"),
                headers=self._headers,
            )
            response.raise_for_status()
            fact = self._unwrap(response.json()).get("fact") or {}
            items = fact.get("items")
            return list(items) if isinstance(items, list) else []
        except Exception as exc:  # noqa: BLE001 - 同步失败不能挡住唤醒
            logger.warning("拉记忆清单失败（agent=%s）：%s", agent_id, exc)
            return None

    async def upload_memory_file(
        self, agent_id: str, *, path: str, content: str, base_version: int
    ) -> dict[str, Any]:
        """上传一份记忆快照；409 抛 `MemoryFileConflict`（带服务端当前正文）。"""
        response = await self._shared().post(
            self._url(f"/agents/{agent_id}/memory/files"),
            json={"path": path, "content": content, "base_version": int(base_version)},
            headers=self._headers,
        )
        if response.status_code == 409:
            try:
                payload: dict[str, Any] = response.json()
            except ValueError:
                payload = {}
            detail = (payload.get("data") or {}).get("detail") or {}
            raise MemoryFileConflict(
                str(payload.get("message") or "记忆版本冲突"),
                current=detail.get("current") or {},
            )
        response.raise_for_status()
        return dict(self._unwrap(response.json()).get("fact") or {})

    async def delete_memory_file(self, agent_id: str, *, path: str) -> dict[str, Any]:
        """删一份服务端快照（幂等）；失败抛给调用方，不影响本轮其余文件。"""
        response = await self._shared().delete(
            self._url(f"/agents/{agent_id}/memory/files"),
            params={"path": path},
            headers=self._headers,
        )
        response.raise_for_status()
        return dict(self._unwrap(response.json()).get("fact") or {})

    async def chat_messages(self, limit: int = 8) -> list[dict[str, Any]]:
        """读最近几条会话消息（升序）；拿不到返回空列表。

        只给轮换交接摘要用：数据从服务端 REST 拿，listener 不读本地库/文件。
        """
        try:
            response = await self._shared().get(
                self._url("/chat/messages"),
                # 服务端 `/chat/messages` 的 limit 上限是 50（item 223），超了就是 400
                params={"limit": max(1, min(int(limit), 50))},
                headers=self._headers,
            )
            response.raise_for_status()
            fact = self._unwrap(response.json()).get("fact") or {}
            return list(fact.get("items") or [])
        except Exception:  # noqa: BLE001 - 摘要拿不全只是少一段背景，不许拖垮轮次
            logger.warning("读最近会话消息失败（limit=%s）", limit)
            return []

    async def report_prompt(
        self,
        body: dict[str, Any],
        *,
        timeout: float = 3.0,
        retries: int = 1,
    ) -> dict[str, Any] | None:
        """上报本轮实际使用的 prompt（`docs/prompt-management.md` §6）。

        **不走共享 client**：它是 30s 超时，prompt 上报必须在 spawn 之前完成，绝不能让
        「审计」把「干活」拖住。失败重试一次（间隔 1s）后抛给调用方，由 daemon 记
        warning 继续跑——这里不吞异常，测试才能看见失败路径。
        """
        last: Exception | None = None
        for index in range(max(0, retries) + 1):
            try:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    response = await client.post(
                        self._url("/agent/prompts"), json=body, headers=self._headers
                    )
                    response.raise_for_status()
                    return self._unwrap(response.json())
            except Exception as exc:  # noqa: BLE001 - 网络/服务端错误一视同仁，交给调用方降级
                last = exc
                if index < retries:
                    await asyncio.sleep(1)
        assert last is not None
        raise last

    async def heartbeat(
        self,
        active_runs: Sequence[int] = (),
        run_tokens: Mapping[int, int] | None = None,
        skill_version: str = "",
        *,
        model_catalog_preflight: bool = False,
        model_catalog_refresh_ack_at: float | None = None,
        local_state: Mapping[str, object] | None = None,
    ) -> dict | None:
        """打一次在线心跳（失败静默：在线只是观测，不影响干活）。

        顺带自报版本与能力：用户在「我的 agent」上就能看到跑的是哪一版、缺哪些功能，
        不用登到机器上翻日志。`active_runs` 是本机正在跑的 `run_id`，服务端据此
        给 run 打存活时间戳——不传（`--once` 自检）就当没有在跑的。

        `run_tokens`（`{run_id: 本轮累计 token}`，item 111 / S3）只报**正在跑的**那几条：
        一轮 20 分钟的研究在收尾前也要能看到进度。老平台不认这个字段，多传无副作用。

        `skill_version`（item 199）是本机技能包版本，服务端拿它比对当前包并给出
        「skill 落后」提示；读不到 manifest 时传空串，服务端按「不知道」处理。

        `model_catalog_preflight`（item 551）为真时追加 `model_catalog_preflight` 能力位
        （只有实际启用预检的 cli/策略才声明，服务端据此决定是否给刷新入口）；
        `model_catalog_refresh_ack_at` 回报已处理到的手动刷新请求时间戳，响应里会带
        当前待处理的 `model_catalog_refresh_at`。
        """
        from app.agent.listener import CAPABILITIES, __version__

        capabilities = list(CAPABILITIES)
        if model_catalog_preflight:
            from app.agent.domain.model_selection import PREFLIGHT_CAPABILITY

            capabilities.append(PREFLIGHT_CAPABILITY)
        body: dict[str, Any] = {
            "endpoint": self.base_url,
            "version": __version__,
            "capabilities": capabilities,
            "active_runs": sorted(active_runs),
        }
        if skill_version:
            body["skill_version"] = skill_version
        if model_catalog_refresh_ack_at is not None:
            body["model_catalog_refresh_ack_at"] = float(model_catalog_refresh_ack_at)
        if local_state is not None:
            # item 621：本机只读摘要（未解记忆冲突路径 + `tools/` 自建工具清单）；老平台
            # 认不出该字段直接忽略，不上报时服务端保留上一次已知值。
            body["local_state"] = dict(local_state)
        progress = {
            int(run_id): int(tokens)
            for run_id, tokens in (run_tokens or {}).items()
            if int(tokens) > 0
        }
        if progress:
            body["run_tokens"] = {str(run_id): tokens for run_id, tokens in progress.items()}

        try:
            return await self._post("/agent/heartbeat", body)
        except Exception as exc:  # noqa: BLE001 - 心跳失败不该打断唤醒循环
            # 原因留给 DEBUG，是否对外可见由调用方（daemon 心跳循环）决定：失败第一次打
            # warning、恢复打 info（item 569），连续失败每 10 次补一条，避免刷屏也不失声。
            logger.debug("心跳请求失败：%r", exc)
            return None

    async def _fetch_package_manifest(self) -> dict[str, Any] | None:
        """取 `/listener/package/manifest`；旧平台没有这个端点（404）返回 None。"""
        try:
            response = await self._shared().get(
                self._url("/listener/package/manifest"),
                headers={**self._headers, "cache-control": "no-store"},
            )
        except Exception:  # noqa: BLE001 - 取不到清单就是这次不更新
            return None
        if response.status_code == 404:
            return None
        try:
            response.raise_for_status()
            return self._unwrap(response.json())
        except (httpx.HTTPError, ValueError, ArenaError):
            return None

    async def download_package(self, *, expected_version: str = "") -> bytes | None:
        """下载运行包并按清单校验 version / size / sha256；任何不符都返回 None。

        为什么不能只信响应体：自更新会把 zip 解到 `pkg/<version>/` 再切换启动目录，
        下载链路被中间人换包（或代理返回错误页）等于在用户机器上执行任意代码。
        这里先取清单，再下载，再用同一份字节重算 sha256，三者一致才交给 updater；
        失败只记 warning，保持当前版本继续跑，下次心跳再试。
        """
        manifest = await self._fetch_package_manifest()
        if not manifest:
            logger.warning("拿不到运行包清单（/listener/package/manifest），拒绝自动更新")
            return None
        version = str(manifest.get("version") or "").strip()
        sha = str(manifest.get("sha256") or "").strip().lower()
        size = manifest.get("size")
        if not is_valid_version(version):
            logger.warning("运行包清单版本号非法：%r，拒绝自动更新", version)
            return None
        if expected_version and version != expected_version:
            logger.warning(
                "运行包清单版本 %s 与心跳下发的 %s 不一致，拒绝自动更新",
                version,
                expected_version,
            )
            return None
        if not re.fullmatch(r"[0-9a-f]{64}", sha):
            logger.warning("运行包清单 sha256 格式异常，拒绝自动更新")
            return None
        if not isinstance(size, int) or isinstance(size, bool) or not (0 < size <= MAX_PACKAGE_BYTES):
            logger.warning("运行包清单 size 非法：%r，拒绝自动更新", size)
            return None
        try:
            response = await self._shared().get(
                self._url("/listener/package"),
                headers={**self._headers, "accept": "application/zip, application/octet-stream"},
            )
            response.raise_for_status()
        except Exception:  # noqa: BLE001 - 更新失败只是这次不更，下次心跳再试
            return None
        data = response.content
        if len(data) != size:
            logger.warning(
                "运行包大小与清单不一致（清单 %d，实际 %d），拒绝自动更新",
                size,
                len(data),
            )
            return None
        actual = hashlib.sha256(data).hexdigest()
        if actual != sha:
            logger.warning(
                "运行包 sha256 与清单不一致（清单 %s，实际 %s），拒绝自动更新",
                sha[:12],
                actual[:12],
            )
            return None
        header_sha = (response.headers.get("x-package-sha256") or "").strip().lower()
        header_version = (response.headers.get("x-listener-version") or "").strip()
        if header_sha and header_sha != sha:
            logger.warning("运行包响应头 sha256 与清单不一致，拒绝自动更新")
            return None
        if header_version and header_version != version:
            logger.warning("运行包响应头版本与清单不一致，拒绝自动更新")
            return None
        return data

    async def bootstrap(self) -> dict[str, Any] | None:
        """服务端下发的启动自检包：版本 / 技能包地址与哈希 / MCP 挂载。

        向后兼容的两边都在这儿：老平台没有这个接口 → 404 → 返回 None，listener 静默
        跳过技能包同步，唤醒与对话完全不受影响；新版 listener 也不会因为平台旧而报错。
        """
        try:
            response = await self._shared().get(
                self._url("/agent/bootstrap"), headers=self._headers
            )
        except Exception:  # noqa: BLE001 - 网络抖动按「这次不同步」处理
            return None
        if response.status_code == 404:
            return None
        try:
            response.raise_for_status()
            return self._unwrap(response.json())
        except (httpx.HTTPError, ValueError, ArenaError):
            logger.debug("bootstrap 不可用：%s", response.status_code)
            return None

    def _skill_zip_url(self, url: str) -> str | None:
        """把服务端给的技能包地址收敛到「本机 base + 同一路径」。

        `skill_zip_url` 由服务端按 `PUBLIC_BASE_URL` 拼（公网入口，如
        `http://<公网IP>:18080`），而 listener 常用局域网地址直连平台，两边域名天然不一致：
        原来「必须以 base_url 开头」的硬比对会把技能包同步永久卡死（2026-12-22 现场）。

        安全边界保持不变：**只接受平台 API 路径**（`/api/v1/skill.zip`），host 一律替换成
        本机 `base_url` 再下载，绝不带着 apikey 去访问第三方域名。
        """
        base = self.base_url + "/"
        if url.startswith(base):
            return url
        try:
            parsed_path = urlsplit(url).path or ""
        except (ValueError, TypeError) as exc:
            # 畸形 URL（如未闭合的 IPv6 方括号 `http://[/api/v1/skill.zip`）会让
            # urlsplit 抛 ValueError：按「拿不到目标」处理（记 warning、返回 None），
            # 不让异常冲出 `fetch_skill_zip` 的「失败返回 None」契约（调用方靠 None 退避）。
            logger.warning(
                "技能包地址无法解析，拒绝下载：%s（%s）",
                url,
                exc.__class__.__name__,
            )
            return None
        path = quote(parsed_path, safe="/%")
        if not path.startswith("/api/v1/"):
            logger.warning("技能包地址不是平台 API 路径，拒绝下载：%s", url)
            return None
        rewritten = base + path.lstrip("/")
        logger.info("技能包地址不在本机 base 下（%s），改用 %s 下载", url, rewritten)
        return rewritten

    async def fetch_skill_zip(self, url: str) -> bytes | None:
        """按 bootstrap 给的地址下载技能包；失败返回 None（调用方退避重试）。"""
        target = self._skill_zip_url(url)
        if target is None:
            return None
        try:
            response = await self._shared().get(target, headers=self._headers)
            response.raise_for_status()
        except Exception:  # noqa: BLE001 - 下载失败由调用方退避重试
            return None
        if len(response.content) > MAX_SKILL_ZIP_BYTES:
            logger.warning(
                "技能包异常大（%d 字节 > %d），拒绝安装",
                len(response.content),
                MAX_SKILL_ZIP_BYTES,
            )
            return None
        return response.content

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
                {"content": content, "batch_id": batch_id},
            )
        except Exception:  # noqa: BLE001 - 群聊回灌失败不该拖垮整轮
            return None

    async def issued_prompt(self, run_id: int, inputs: dict) -> dict:
        for attempt in range(3):
            try:
                snapshot = await self._post(f"/agent/runs/{run_id}/prompt", inputs)
                if (snapshot.get("run_id") != run_id or not snapshot.get("snapshot_id")
                        or not isinstance(snapshot.get("system"), str)
                        or "event_cursor" not in snapshot
                        or not isinstance(snapshot.get("rebuild_key"), str)
                        or not all(isinstance(snapshot.get(k), bool) for k in ("local_tools_allowed", "allow_web"))
                        or not all(isinstance(snapshot.get(v), dict)
                                   and all(isinstance(snapshot[v].get(k), str) for k in ("inline", "user"))
                                   for v in ("full", "resume"))):
                    raise ArenaError("平台返回的 prompt 快照格式错误")
                return snapshot
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code < 500 or attempt == 2:
                    raise
            except httpx.TransportError:
                if attempt == 2:
                    raise
            await asyncio.sleep(0.5 * (attempt + 1))
        raise ArenaError("无法获取 prompt 快照")

    async def report_delivery(self, run_id: int, body: dict) -> dict:
        return await self._post(f"/agent/runs/{run_id}/prompt/delivery", body)

    async def claim(self, *, agent_id: str | None = None, limit: int = 5) -> list[dict]:
        """取走待投递的唤醒项（幂等：同一 wake 不会被两个 listener 同时拿到）。"""
        params: dict[str, Any] = {"limit": limit}
        if agent_id is not None:
            params["agent_id"] = agent_id
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(
                self._url("/wakes/claim"), params=params,
                headers={**self._headers, "x-arena-event-receipts": "1", "x-arena-prompt-snapshot": "1"}
            )
            response.raise_for_status()
            data = self._unwrap(response.json())
        return [{**item, "requires_snapshot": True} for item in data.get("items") or []]

    async def done(
        self,
        *,
        session_id: str,
        outcome: str,
        summary: str = "",
        next_at: str | None = None,
        token_used: int = 0,
        run_id: int | None = None,
        expected_run_id: int | None = None,
        usage: Mapping[str, int | str] | None = None,
        attempt_executed: bool = True,
        failed: bool = False,
        failure_code: str = "",
        prompt_submitted: bool = False,
    ) -> dict[str, Any]:
        """收尾一轮。

        `usage` 是 `TokenUsage.wire()` 的输出（见 `listener/usage.py`）：拿到用量时带
        input/output/cache_read/cache_write 四个计数，**没拿到时只带 `usage_source`**，
        服务端据此把这一轮记成「未计量」并按估算记账——不能传 0 假装零消耗。

        `attempt_executed=False` = 上游根本没让这一轮跑起来（认证失败 / CLI 不存在）：
        服务端关掉 run 记真实原因、把 wake 按租约放回队列且**不消耗尝试额度**，
        所以这种收尾不能带 `run_id`（带了就等于宣告「跑过并交回执」）。

        过期回执（run 已被超时代关、平台开了新一轮）服务端按 run_id 幂等拒绝：
        新平台回 200 + `run_expired`，旧平台回 409/422。两种情况都归一成
        `{"run_closed": False, "run_expired": True}` 返回，**不上抛**——这一轮的
        结论已经没人要了，报错只会让旧包在日志里刷屏；也绝不能让本地误以为收尾
        成功而去写对话（那会替新一轮发言）。
        """
        body: dict[str, Any] = {
            "session_id": session_id,
            "outcome": outcome,
            "summary": summary,
            "next_at": next_at,
            "token_used": token_used,
        }
        if expected_run_id is not None:
            body["expected_run_id"] = expected_run_id
        if run_id is not None:
            body.update(run_id=run_id, finish_attempt=True)
        if not attempt_executed:
            body["attempt_executed"] = False
        if failed:
            # 显式失败：服务端把 RunRecord 落成 state=failed + failure_reason（含类别），
            # 不再停留在旧版 CompleteWake 的 state=ok / failure_reason=NULL。
            body["failed"] = True
            if failure_code:
                body["failure_code"] = failure_code
        if prompt_submitted:
            # 批次缺逐事件回执时，服务端据此禁止 FailWake 自动重投（结果不确定）。
            body["prompt_submitted"] = True
        if usage:
            body.update(usage)
        response = await self._shared().post(
            self._url("/agent/wake/done"), json=body, headers=self._headers
        )
        if _expired_done_response(response):
            logger.info("wake.done 回执已过期，丢弃（不重试）：%s", session_id)
            return {"run_closed": False, "run_expired": True, "idempotent": True}
        response.raise_for_status()
        fact = self._unwrap(response.json())
        if fact.get("run_expired"):
            logger.info("wake.done 回执已过期，丢弃（不重试）：%s", session_id)
        return fact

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

    async def recent_events(self, limit: int = 10) -> list[dict[str, Any]] | None:
        """最近事件（S4 起 prompt 不再贴内容，只用来算「自上次唤醒新增 N 条」）。

        返回 `None` 表示这次没拉到（HTTP 错误/结构不对）——调用方要说「用 event_list 查」，
        不能把「不知道」写成「0 条」。
        """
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
            return None

    async def me(self) -> dict[str, Any]:
        """`GET /agent/me` 的 data 是扁平的（agent_id/name/mandate/auto_level…）。"""
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.get(self._url("/agent/me"), headers=self._headers)
            response.raise_for_status()
            return self._unwrap(response.json())

    async def environment(self) -> dict[str, Any]:
        """`GET /agent/environment`：owner / 账户 / 本金池 / 比赛 / 订阅快照。

        只在**渲染 system 段**时有意义（owner、competition、subscriptions 三段）。
        读失败返回空 dict：那三段不渲染，其余段照旧——老服务端没有这个端点，
        升级 listener 不能因此唤起失败。
        """
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.get(
                    self._url("/agent/environment"), headers=self._headers
                )
                response.raise_for_status()
                data = self._unwrap(response.json())
            return data if isinstance(data, dict) else {}
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            logger.warning("读环境快照失败（环境段不渲染）：%s", exc)
            return {}

    async def rebuild_key(self) -> dict[str, Any]:
        """`GET /agent/environment/rebuild-key`：每轮拉一次比赛签名（轻查询）。

        失败返回空 dict（签名按「没有参赛」算）：本轮可能多想一次「配置变了」，
        代价只是重建一次会话，比拿旧 system 段跑要好。
        """
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.get(
                    self._url("/agent/environment/rebuild-key"), headers=self._headers
                )
                response.raise_for_status()
                data = self._unwrap(response.json())
            return data if isinstance(data, dict) else {}
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            logger.warning("读重建键失败（本轮按无参赛算）：%s", exc)
            return {}

    async def stream_wakes(self, *, agent_id: str) -> AsyncIterator[dict[str, Any]]:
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
