"""chat 原生指令：`/new`、`/resume` 与 ACP 会话历史（item 202）。

会话记录格式由 listener 侧的 `session_reuse.encode_record` 定义（紧凑 JSON
`s/d/t/r/n/u/c/ra/rr`）。服务端**不解业务语义**，只做三件事：

1. 把 listener 每轮写回的记录另存一份到 `acp:<cli>:history`（环形，最多
   `HISTORY_LIMIT` 条，最新在前）；
2. `/resume` 把选中的那条**原样**写回 `acp:<cli>`，下一轮 listener 仍走
   现有的复用闸与 `session/load`，本模块不重复实现任何复用判断；
3. `/new` 把当前记录归档进历史后清空 `acp:<cli>` 与 CLI 裸键 `<cli>`；
4. agent 主动请求轮换时只写记录里的 `ra`/`rr`（`RequestSessionRotate`），真正
   换新会话由 listener 在下一个轮次边界执行，服务端不碰进行中的轮次。

历史里只存原始记录字符串（外加产生它的 `batch_id`），不复制时间/轮数/吞吐，
避免与记录格式漂移。脏数据（非 JSON、缺 `s`/`d`）一律当没有，读历史时自愈
丢弃，不影响 `/new`。

为什么放 `cli_sessions` 而不是新表：一条历史记录 ≈ 120 字符，10 条 ≈ 1.2KB，
和现有会话号同生命周期、同事务、同清理入口；新表要迁移、要级联、要仓储，
收益只有"可查询"，而这里的需求是"列最近 10 条给人选"。
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from app.agent.application.session_settings import NEW_SESSION_REASON
from app.agent.domain.ports import AgentRepositoryPort, ConversationRepositoryPort

#: 每个 `(agent, cli)` 保留的历史条数。够看清"最近做过什么"，又不会把 JSONB 撑大。
HISTORY_LIMIT = 10
#: ACP 会话记录键前缀，与 listener `session_reuse.session_key` 保持一致。
ACP_KEY_PREFIX = "acp:"
#: 有 ACP 适配器的 CLI（`listener/acp/transport.py` 的 `ACP_CLI_NAMES`）。
ACP_REUSE_CLIS = frozenset({"claude", "codex"})
#: 一轮最长 15 分钟（平台唤醒的 claim 超时），加 2 分钟收尾宽限。
#: 最近一个 batch 没写 `done/error` 且落在这段时间内，视为"本轮还在跑"。
ACTIVE_TURN_SECONDS = 17 * 60
#: 历史摘要取用户首条消息的前 N 个字符。
SUMMARY_CHARS = 60
#: 轮换原因在记录里的上限，与 listener `session_reuse.ROTATE_REASON_MAX` 对齐。
ROTATE_REASON_CHARS = 24
#: 服务端 `cli_sessions` 值字段上限（`docs/agent-listener.md` §13.8.1）。
CLI_SESSION_CHARS = 200


def acp_key(cli: str) -> str:
    return f"{ACP_KEY_PREFIX}{cli}"


def session_store_key(cli: str, line: str = "") -> str:
    """会话记录落库键：默认线 `acp:<cli>`，群聊线 `acp:<cli>:room:<id>`。"""
    base = acp_key(cli)
    return f"{base}:{line}" if line else base


def history_key(cli: str) -> str:
    return f"{ACP_KEY_PREFIX}{cli}:history"


def normalize_line(line: object) -> str:
    """只接受空串或 `room:<正整数>`；其它值一律拒绝（防止拼任意 cli_session 键）。"""
    text = str(line or "").strip()
    if not text:
        return ""
    prefix, _, rest = text.partition(":")
    if prefix != "room" or not rest.isdigit() or int(rest) <= 0:
        return "__invalid__"
    return f"room:{int(rest)}"


def _positive_int(value: object) -> int:
    """脏数据（bool / 负数 / 字符串）一律按 0，不让历史列表崩。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _timestamp(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return 0.0
    return float(value)


def _short_str(value: object, *, limit: int = 200) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _iso(seconds: float) -> str:
    if seconds <= 0:
        return ""
    return datetime.fromtimestamp(seconds, tz=UTC).isoformat()


def decode_session(raw: object) -> dict[str, Any] | None:
    """解一条 listener 记录；格式不对、缺会话号或 workdir 都返回 None。"""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    session_id = data.get("s")
    workdir = data.get("d")
    if not isinstance(session_id, str) or not session_id:
        return None
    if not isinstance(workdir, str) or not workdir:
        return None
    return {
        "raw": raw,
        "session_id": session_id,
        "workdir": workdir,
        "ended_at": _timestamp(data.get("t")),
        "stop_reason": _short_str(data.get("r"), limit=32),
        "turns": _positive_int(data.get("n")),
        "context_tokens": _positive_int(data.get("u")),
        "total_tokens": _positive_int(data.get("c")),
        "rotate_requested_at": _timestamp(data.get("ra")),
        "rotate_reason": _short_str(data.get("rr"), limit=200),
        "rotate_request_id": _short_str(data.get("rq"), limit=16),
    }


def _strip_rotate_flags(raw: str) -> str:
    """去掉**待处理的**轮换标记（`ra`/`rr`）；`rq` 保留为「最近已应用请求 id」。

    历史记录里原样带着归档时的轮换请求；`/resume` 写回时若不剥掉，下一轮会立刻再轮换
    一次。保留 `rq` 是为了同一请求的重复投递仍被识别为 duplicate（幂等不复活）。
    """
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return raw
    if not isinstance(data, dict):
        return raw
    for key in ("ra", "rr"):
        data.pop(key, None)
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def decode_history(raw: object) -> list[dict[str, Any]]:
    """解 `acp:<cli>:history`；任何一条坏记录只丢它自己。"""
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        items = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(items, list):
        return []
    decoded: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        record = decode_session(item.get("raw"))
        if record is None:
            continue
        batch_id = item.get("b")
        record["batch_id"] = batch_id if isinstance(batch_id, str) else ""
        decoded.append(record)
    return decoded


def encode_history(items: list[dict[str, Any]]) -> str:
    return json.dumps(
        [{"raw": item["raw"], "b": item.get("batch_id", "")} for item in items],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def upsert_history(
    raw: object,
    record_raw: str,
    *,
    batch_id: str = "",
    limit: int = HISTORY_LIMIT,
) -> str:
    """把一条记录放到历史最前；同 session_id 去重，超过上限淘汰最旧。

    幂等：同一轮重复写只移动位置，不产生重复条目。坏输入原样返回，绝不让
    一次收尾写失败连带丢掉整段历史。
    """
    if decode_session(record_raw) is None:
        return raw if isinstance(raw, str) else ""
    session_id = str(json.loads(record_raw)["s"])
    previous = decode_history(raw)
    # 同一会话再次归档时别把原来的 batch_id 抹掉：/new 归档时可能拿不到产生它的那轮
    stored_batch = batch_id or next(
        (item["batch_id"] for item in previous if item["session_id"] == session_id), ""
    )
    items = [item for item in previous if item["session_id"] != session_id]
    items.insert(0, {"raw": record_raw, "batch_id": stored_batch})
    return encode_history(items[: max(0, limit)])


def _summary(text: str) -> str:
    flat = " ".join(text.split())
    if len(flat) <= SUMMARY_CHARS:
        return flat
    return f"{flat[:SUMMARY_CHARS]}…"


@dataclass(frozen=True, slots=True)
class ChatCommand:
    """服务端解析后的斜杠指令；`kind=unknown` 带拒绝原因。"""

    kind: Literal["new", "resume", "unknown"]
    name: str = ""
    arg: str = ""
    reason: str = ""


def parse_chat_command(text: str) -> ChatCommand:
    """只认 `/new` 与 `/resume [序号|id]`，其余一律拒绝（不透传给 CLI）。"""
    stripped = text.strip()
    if not stripped.startswith("/"):
        return ChatCommand("unknown", reason="不是斜杠指令")
    parts = stripped[1:].split(None, 1)
    name = parts[0].lower() if parts else ""
    arg = parts[1].strip() if len(parts) > 1 else ""
    if name == "new":
        if arg:
            return ChatCommand("unknown", name=name, arg=arg, reason="/new 不接受参数")
        return ChatCommand("new", name=name)
    if name == "resume":
        if arg and len(arg.split()) > 1:
            return ChatCommand(
                "unknown", name=name, arg=arg, reason="/resume 只接受一个序号或会话 id"
            )
        return ChatCommand("resume", name=name, arg=arg)
    if not name:
        return ChatCommand("unknown", reason="指令为空")
    return ChatCommand("unknown", name=name, reason=f"不支持的指令 /{name}")


async def _running_batch(
    conversations: ConversationRepositoryPort, *, agent_id: UUID
) -> dict[str, Any] | None:
    """最近一个未收尾且仍在活跃窗口内的 batch；超时视为监听端已失联，不拦用户。"""
    latest = await conversations.latest_open_batch(agent_id=agent_id)
    if latest is None:
        return None
    last_at = latest.get("last_at")
    now = datetime.now(tz=UTC)
    if last_at is not None:
        # 驱动/容器可能是 naive 时间；按 UTC 解释，别让比较直接抛 TypeError
        if last_at.tzinfo is None:
            last_at = last_at.replace(tzinfo=UTC)
        if (now - last_at).total_seconds() > ACTIVE_TURN_SECONDS:
            return None
    return latest


class ListAcpSessions:
    """`/resume` 无参：列出最近的历史会话（时间 / 轮数 / 吞吐 / 首条摘要）。"""

    def __init__(
        self, conversations: ConversationRepositoryPort, chat: AgentRepositoryPort
    ) -> None:
        self.conversations = conversations
        self.chat = chat

    async def execute(self, *, agent_id: UUID, cli: str | None) -> dict[str, Any]:
        supported = bool(cli) and cli in ACP_REUSE_CLIS
        enabled = (
            await self.conversations.get_acp_reuse_enabled(agent_id=agent_id)
            if cli
            else True
        )
        current = None
        items: list[dict[str, Any]] = []
        if cli:
            current = decode_session(
                await self.conversations.get_cli_session(
                    agent_id=agent_id, cli=acp_key(cli)
                )
            )
            history = decode_history(
                await self.conversations.get_cli_session(
                    agent_id=agent_id, cli=history_key(cli)
                )
            )
            for index, record in enumerate(history[:HISTORY_LIMIT], start=1):
                summary = ""
                if record.get("batch_id"):
                    text = await self.chat.user_text_for_batch(
                        agent_id=agent_id, batch_id=str(record["batch_id"])
                    )
                    summary = _summary(text)
                items.append(
                    {
                        "index": index,
                        "session_id": record["session_id"],
                        "ended_at": _iso(float(record["ended_at"])),
                        "turns": record["turns"],
                        "total_tokens": record["total_tokens"],
                        "context_tokens": record["context_tokens"],
                        "summary": summary,
                        "current": bool(
                            current and current["session_id"] == record["session_id"]
                        ),
                    }
                )
        return {
            "command": "resume",
            "list": True,
            "supported": supported,
            "enabled": enabled,
            "cli": cli or "",
            "limit": HISTORY_LIMIT,
            "items": items,
            "message": (
                ""
                if supported
                else "当前执行端没有 ACP 会话（仅 claude / codex 支持）"
            ),
        }


class ResumeAcpSession:
    """`/resume <序号|id>`：把选中记录原样写回 `acp:<cli>`，下一轮走 session/load。"""

    def __init__(self, conversations: ConversationRepositoryPort) -> None:
        self.conversations = conversations

    async def execute(
        self, *, agent_id: UUID, cli: str | None, target: str
    ) -> dict[str, Any]:
        if not cli or cli not in ACP_REUSE_CLIS:
            return {
                "command": "resume",
                "applied": False,
                "reason": "当前执行端没有 ACP 会话（仅 claude / codex 支持）",
            }
        running = await _running_batch(self.conversations, agent_id=agent_id)
        if running is not None:
            return {
                "command": "resume",
                "applied": False,
                "reason": "本轮回复仍在进行，先中断再切换会话",
            }
        history = decode_history(
            await self.conversations.get_cli_session(
                agent_id=agent_id, cli=history_key(cli)
            )
        )
        if not history:
            return {
                "command": "resume",
                "applied": False,
                "reason": "暂无历史会话",
            }
        selected: dict[str, Any] | None = None
        if target.isdigit():
            index = int(target)
            if 1 <= index <= len(history):
                selected = history[index - 1]
            else:
                return {
                    "command": "resume",
                    "applied": False,
                    "reason": f"没有第 {index} 条历史会话（共 {len(history)} 条）",
                }
        else:
            matched = [
                item
                for item in history
                if item["session_id"] == target
                or item["session_id"].startswith(target)
            ]
            if len(matched) == 1:
                selected = matched[0]
            elif not matched:
                return {
                    "command": "resume",
                    "applied": False,
                    "reason": "没有匹配的历史会话",
                }
            else:
                return {
                    "command": "resume",
                    "applied": False,
                    "reason": "匹配到多个会话，请输入更长的 id",
                }
        assert selected is not None
        # 历史记录可能带着归档时的轮换标记（`/new`、轮换都会进历史）。原样写回会让
        # `/resume` 下一轮立刻又轮换一次，用户想要的「回到那条会话」变成「再换一条」。
        raw = _strip_rotate_flags(selected["raw"])
        await self.conversations.set_cli_session(
            agent_id=agent_id, cli=acp_key(cli), session_id=raw
        )
        return {
            "command": "resume",
            "applied": True,
            "session_id": selected["session_id"],
            "turns": selected["turns"],
            "message": "已切回该会话，下一轮接着它继续",
        }


class ResetAcpSession:
    """`/new`：归档当前记录 → 清 `acp:<cli>` 与 CLI 裸键 `<cli>`。"""

    def __init__(self, conversations: ConversationRepositoryPort) -> None:
        self.conversations = conversations

    async def execute(self, *, agent_id: UUID, cli: str | None) -> dict[str, Any]:
        if not cli:
            return {
                "command": "new",
                "applied": False,
                "reason": "agent 未绑定执行端，无法确定要清理哪个会话",
            }
        running = await _running_batch(self.conversations, agent_id=agent_id)
        if running is not None:
            return {
                "command": "new",
                "applied": False,
                "reason": "本轮回复仍在进行，先中断再开新会话",
            }
        current_raw = await self.conversations.get_cli_session(
            agent_id=agent_id, cli=acp_key(cli)
        )
        current = decode_session(current_raw)
        archived = False
        if current is not None and current["turns"] >= 1:
            batch_id = await self.conversations.latest_batch_id(agent_id=agent_id)
            history = await self.conversations.get_cli_session(
                agent_id=agent_id, cli=history_key(cli)
            )
            await self.conversations.set_cli_session(
                agent_id=agent_id,
                cli=history_key(cli),
                session_id=upsert_history(
                    history,
                    current_raw,
                    batch_id=batch_id,
                    limit=HISTORY_LIMIT,
                ),
            )
            archived = True
        await self.conversations.set_cli_session(
            agent_id=agent_id, cli=acp_key(cli), session_id=""
        )
        # CLI 传输的 `--resume` 键与 ACP 分开存，但 `/new` 对用户是同一个语义；
        # 同时清掉默认线的重建指纹与空闲/策略元数据（新会话不能继承旧策略时钟）。
        for key in (cli, f"rk:{cli}", f"rm:{cli}"):
            await self.conversations.set_cli_session(
                agent_id=agent_id, cli=key, session_id=""
            )
        # 一次性标记：下一轮 prompt 据此知道「这是显式换过的会话」，登记摘要并解释
        # 快照的 session_decision。不靠 listener 的 rotation_reason：记录已被清空，
        # 下一轮没有候选记录，listener 无从判断换过会话。
        await self.conversations.set_session_last_switch(
            agent_id=agent_id,
            info={
                "at": round(time.time(), 3),
                "reason": NEW_SESSION_REASON,
                "mode": "new",
                "transport": "",
                "session_id": "",
                "line": "",
            },
        )
        return {
            "command": "new",
            "applied": True,
            "archived": archived,
            "message": "已切换新会话，下一轮从空白上下文开始",
        }


class GetAcpReuse:
    """详情页开关读取；`ARENA_ACP_REUSE` 是 listener 本机覆盖，不改这个值。

    `current` 是当前 `acp:<cli>` 记录的只读快照（轮数 / 累计吞吐 / 是否请求轮换），
    给「我的 agent」详情展示用——与开关同一个接口，不再单开一个只读端点。
    """

    def __init__(self, conversations: ConversationRepositoryPort) -> None:
        self.conversations = conversations

    async def execute(self, *, agent_id: UUID, cli: str | None) -> dict[str, Any]:
        supported = bool(cli) and cli in ACP_REUSE_CLIS
        current = None
        if supported:
            raw = await self.conversations.get_cli_session(
                agent_id=agent_id, cli=acp_key(cli or "")
            )
            record = decode_session(raw)
            if record is not None:
                current = {
                    "session_id": record["session_id"],
                    "turns": record["turns"],
                    "context_tokens": record["context_tokens"],
                    "total_tokens": record["total_tokens"],
                    "rotate_requested": record["rotate_requested_at"] > 0,
                    "rotate_requested_at": _iso(record["rotate_requested_at"]),
                    "rotate_reason": record["rotate_reason"],
                    "ended_at": _iso(record["ended_at"]),
                    "stop_reason": record["stop_reason"],
                }
        return {
            "enabled": await self.conversations.get_acp_reuse_enabled(agent_id=agent_id),
            "supported": supported,
            "cli": cli or "",
            "retention": HISTORY_LIMIT,
            "current": current,
        }


class RequestSessionRotate:
    """agent 请求「下一个轮次边界换新会话」（MCP `session_rotate` 落点）。

    只写 `ra`/`rr`/`rq` 三个字段，**不清理会话、不投事件、不打断当前轮**：真正执行在
    listener 的 `rotate_verdict`（每轮 `active.run()` 之前的复用闸）。非 ACP 传输
    没有「会话」可换，返回 `applied=false` 并说明，不制造假成功。

    `request_id` 是幂等键：重复投递同一次请求（listener 超时重试、agent 重发）不会再
    写一遍；不同 id 的新请求覆盖旧请求（以最新的原因为准）。请求消费由 listener 在
    成功换会话后调用 `ConsumeSessionRotate` 清掉，重启后不会重播旧指令。
    """

    def __init__(self, conversations: ConversationRepositoryPort) -> None:
        self.conversations = conversations

    async def execute(
        self,
        *,
        agent_id: UUID,
        cli: str | None,
        reason: str = "",
        request_id: str = "",
        line: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        if not cli:
            return {"applied": False, "reason": "agent 未绑定执行端，无法轮换会话"}
        if cli not in ACP_REUSE_CLIS:
            return {
                "applied": False,
                "reason": f"非 ACP 传输（cli={cli}），没有可轮换的 ACP 会话",
            }
        normalized_line = normalize_line(line)
        if normalized_line == "__invalid__":
            return {"applied": False, "reason": "会话线格式非法"}
        # 真实传输以最近一次提示词上报为准：CLI 传输没有 ACP 会话可换，不能假成功。
        latest_transport = getattr(self.conversations, "latest_prompt_transport", None)
        if callable(latest_transport):
            transport = await latest_transport(agent_id=agent_id)
            if transport == "cli":
                return {
                    "applied": False,
                    "reason": "当前按 CLI 传输运行，没有可轮换的 ACP 会话",
                }
        if not await self.conversations.get_acp_reuse_enabled(agent_id=agent_id):
            return {
                "applied": False,
                "reason": "ACP 会话复用已关闭，下一轮本来就是新会话",
            }
        key = session_store_key(cli, normalized_line)
        raw = await self.conversations.get_cli_session(agent_id=agent_id, cli=key)
        record = decode_session(raw)
        if record is None:
            return {
                "applied": False,
                "reason": "没有可轮换的会话记录（下一轮本来就是新会话）",
            }
        token = " ".join(str(request_id or "").split())[:16]
        # 幂等：同一个 request_id 即使已经消费（ra 已清、rq 留作最后应用 id）也算重复，
        # 不能因为消费后记录里没有 ra 就重新激活一次轮换。
        if token and record.get("rotate_request_id") == token:
            return {
                "applied": True,
                "duplicate": True,
                "line": normalized_line,
                "request_id": token,
                "session_id": record["session_id"],
                "turns": record["turns"],
                "total_tokens": record["total_tokens"],
                "rotate_requested_at": _iso(record["rotate_requested_at"]),
                "rotate_reason": record["rotate_reason"],
                "message": (
                    "同一请求已登记/已应用；下一个轮次边界只生效一次"
                    if record["rotate_requested_at"] <= 0
                    else "同一请求已登记过；下一个轮次边界换新会话"
                ),
            }
        data = json.loads(record["raw"])
        text = " ".join(str(reason or "").split())[:ROTATE_REASON_CHARS]
        stamp = time.time() if now is None else float(now)
        data["ra"] = round(stamp, 3)
        data["rr"] = text
        if token:
            data["rq"] = token
        encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        if len(encoded) > CLI_SESSION_CHARS:
            data["rr"] = ""
            encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        if len(encoded) > CLI_SESSION_CHARS and token:
            # 原因/会话号太长时幂等键截短，但必须保留——否则重复投递会再切一次
            data["rq"] = token[:8]
            encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        if len(encoded) > CLI_SESSION_CHARS:
            return {"applied": False, "reason": "会话记录过长，无法写入轮换标记"}
        await self.conversations.set_cli_session(
            agent_id=agent_id, cli=key, session_id=encoded
        )
        return {
            "applied": True,
            "duplicate": False,
            "line": normalized_line,
            "request_id": token,
            "session_id": record["session_id"],
            "turns": record["turns"],
            "total_tokens": record["total_tokens"],
            "rotate_requested_at": _iso(stamp),
            "rotate_reason": text,
            "message": "已登记；下一个轮次边界换新会话，当前轮不中断",
        }


class ConsumeSessionRotate:
    """listener 成功换会话后清掉**待处理**标记 `ra`/`rr`（CAS），保留 `rq` 供幂等。

    - 只清当前记录仍等于目标请求的那一份：若期间来了更新的请求（不同 id 或不同时间），
      返回 `consumed=false` 并保留新请求；
    - `rq` 不清：作为「最近已应用的请求 id」，之后同一请求的重复投递返回 duplicate
      而不会再切一次；新的不同 id 请求会覆盖它并重新登记。
    """

    def __init__(self, conversations: ConversationRepositoryPort) -> None:
        self.conversations = conversations

    async def execute(
        self,
        *,
        agent_id: UUID,
        cli: str | None,
        request_id: str = "",
        requested_at: float = 0.0,
        line: str = "",
    ) -> dict[str, Any]:
        if not cli or cli not in ACP_REUSE_CLIS:
            return {"consumed": False, "reason": "非 ACP 传输"}
        normalized_line = normalize_line(line)
        if normalized_line == "__invalid__":
            return {"consumed": False, "reason": "会话线格式非法"}
        key = session_store_key(cli, normalized_line)
        raw = await self.conversations.get_cli_session(agent_id=agent_id, cli=key)
        record = decode_session(raw)
        if record is None:
            return {"consumed": False, "reason": "没有会话记录"}
        if record["rotate_requested_at"] <= 0:
            return {"consumed": False, "reason": "没有待消费的轮换请求"}
        token = " ".join(str(request_id or "").split())[:16]
        if token and record.get("rotate_request_id") and record.get("rotate_request_id") != token:
            return {"consumed": False, "reason": "记录里是另一个更新请求，保留"}
        if requested_at > 0 and abs(record["rotate_requested_at"] - float(requested_at)) > 0.001:
            return {"consumed": False, "reason": "记录已被更新，保留"}
        data = json.loads(record["raw"])
        data.pop("ra", None)
        data.pop("rr", None)
        # `rq` 保留为最近已应用请求 id（幂等记忆），不随消费清掉
        cleared = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        # 比较与写入必须在一条 SQL 里完成：先读后写会让并发到达的新请求被旧值覆盖。
        written = await self.conversations.compare_and_set_cli_session(
            agent_id=agent_id,
            cli=key,
            expected=record["raw"],
            session_id=cleared,
        )
        if not written:
            return {"consumed": False, "reason": "记录已被并发更新，保留新请求"}
        return {
            "consumed": True,
            "line": normalized_line,
            "session_id": record["session_id"],
            "request_id": record.get("rotate_request_id") or token,
        }


class SetAcpReuse:
    def __init__(self, conversations: ConversationRepositoryPort) -> None:
        self.conversations = conversations

    async def execute(self, *, agent_id: UUID, enabled: bool) -> dict[str, Any]:
        await self.conversations.set_acp_reuse_enabled(agent_id=agent_id, enabled=enabled)
        return {"enabled": enabled}
