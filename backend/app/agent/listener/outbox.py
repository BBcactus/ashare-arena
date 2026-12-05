"""turn 事件的本地 outbox：断连期间先落盘，连上后按序幂等补发。

**为什么要有这一层**：`TurnWriter._send` 原来在服务端不可达时只记一条 warning 就把事件
丢了（`except Exception: # noqa: BLE001 - 事件流写失败不该打断 CLI 执行`）。后果是服务端
重启/断网的那几分钟里，agent 已经把活干完（甚至已经下单），但平台侧那一轮永远停在
「思考中」或者干脆没有结果。outbox 把「发不出去」变成「晚点发出去」：事件先落
sqlite，后台协程按 `id` 升序补发。

**三条不变量**（改动时别破）：

1. **批内保序**：同一个 `batch_id` 的事件严格按入队顺序补发。正文是增量拼接
   （`delta`/`text`），乱序等于把句子打散。所以一旦某条失败，同批后面的行一起等。
2. **幂等**：`source_event_id` 在服务端有唯一约束
   （`uq_conversation_event_source`，见 `backend/app/agent/infrastructure/models.py`），
   `append_events` 用 `ON CONFLICT DO NOTHING`，重复提交返回 **HTTP 200 + `fact.count`
   变小**（不是 409、也没有 `created:false`）——所以「已存在 = 成功」不需要额外协议，
   补发成功就删行。
3. **不悄悄丢**：超过上限时丢最旧的，丢弃条数记在 `outbox_meta.dropped` 里，下一次
   补发成功后补一条 `progress` 明说「离线事件过多，已丢弃 N 条」。

**边界**（别扩范围）：这一层只管「已经认领的回合不丢结果」。断连期间服务端推不过来
新的唤醒，那得等连上；`chat` 消息、`skill` 上报等其它 POST 仍走原来的静默兜底。

并发假设：listener 有单实例锁（`daemon.FileLock`），一个 workdir 只有一个写者，
所以 `sqlite3` 的同步调用直接放在协程里（单条 INSERT 是毫秒级）。真有两个进程共用一个
workdir（配置错误），sqlite 自己的文件锁 + `timeout=5` 也能兜住，只是会互相补发对方的
batch——所以 workdir 必须按 agent 隔离（`installer` 已经是这么做的）。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.agent.listener.client import ArenaError

logger = logging.getLogger(__name__)

#: 上限：先到者为准。5000 条大约是一整天连续断连的量，20MB 兜住大 payload。
DEFAULT_MAX_ROWS = 5000
DEFAULT_MAX_BYTES = 20 * 1024 * 1024
#: 一次补发请求最多带多少条（服务端 `TurnEventsBody.events` 的 `max_length=200`）
FLUSH_BATCH_SIZE = 200
#: 补发轮询间隔；失败退避 1s → 2 → 4 → … 封顶 60s（别把刚起来的服务端打爆）
FLUSH_INTERVAL_SECONDS = 2.0
BACKOFF_BASE_SECONDS = 1.0
BACKOFF_MAX_SECONDS = 60.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    source_event_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    sent_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_outbox_batch_source
    ON outbox (batch_id, source_event_id);
CREATE TABLE IF NOT EXISTS outbox_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _describe(exc: BaseException) -> str:
    """异常摘要：Windows 上连接被防火墙丢包时 `str(exc)` 是空串，得补上类型名。"""
    return f"{type(exc).__name__}: {exc}".strip().rstrip(":") or repr(exc)


@dataclass(frozen=True)
class OutboxRow:
    """outbox 里的一行：能原样还原成 `POST /turns/{batch}/events` 的一条事件。"""

    id: int
    batch_id: str
    conversation_id: str
    kind: str
    payload: dict[str, Any]
    source_event_id: str
    created_at: str
    attempts: int
    last_error: str

    def as_event(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "payload": self.payload,
            "source_event_id": self.source_event_id,
        }


def _to_row(item: sqlite3.Row) -> OutboxRow:
    try:
        payload = json.loads(item["payload_json"] or "{}")
    except json.JSONDecodeError:  # 库被外部改坏：留着原文，别让一行脏数据卡死整条补发
        payload = {"raw": str(item["payload_json"])}
    return OutboxRow(
        id=int(item["id"]),
        batch_id=str(item["batch_id"]),
        conversation_id=str(item["conversation_id"] or ""),
        kind=str(item["kind"]),
        payload=payload if isinstance(payload, dict) else {"value": payload},
        source_event_id=str(item["source_event_id"]),
        created_at=str(item["created_at"] or ""),
        attempts=int(item["attempts"] or 0),
        last_error=str(item["last_error"] or ""),
    )


class Outbox:
    """磁盘上的 turn 事件队列（`sqlite3` 标准库，无新依赖）。

    **懒连接**：从没断连过的进程不该在磁盘上留下空库，所以只有真正要写（或库已存在
    要读）时才建连接。
    """

    def __init__(
        self,
        path: Path | str,
        *,
        max_rows: int = DEFAULT_MAX_ROWS,
        max_bytes: int = DEFAULT_MAX_BYTES,
    ) -> None:
        self.path = Path(path)
        self.max_rows = max_rows
        self.max_bytes = max_bytes
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    # -- 连接与清理 -----------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None：每条语句自己提交，进程一崩已入队的行也还在
        conn = sqlite3.connect(str(self.path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        # WAL + NORMAL：扛得住进程崩溃/重启（断电极端场景最多丢最后几条，这一层要的是
        # 「重连后能补发」，不是金融级持久化——真正的账务在服务端事务里）
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(_SCHEMA)
        return conn

    def _open(self, *, create: bool) -> sqlite3.Connection | None:
        if self._conn is not None:
            return self._conn
        if not create and not self.path.exists():
            return None
        self._conn = self._connect()
        return self._conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                with contextlib.suppress(sqlite3.Error):
                    self._conn.close()
                self._conn = None

    # -- 写 -------------------------------------------------------------

    def enqueue(
        self,
        batch_id: str,
        *,
        kind: str,
        payload: dict[str, Any],
        source_event_id: str,
        conversation_id: str = "",
    ) -> bool:
        """入队一条事件；`(batch_id, source_event_id)` 重复时是 no-op。

        返回是否真的写了新行。写不进去只记日志（不能因为兜底链路失败把 CLI 带下去）。
        """
        payload_json = json.dumps(payload, ensure_ascii=False, default=str)
        with self._lock:
            conn = self._open(create=True)
            if conn is None:  # pragma: no cover - create=True 不会走到
                return False
            try:
                conn.execute(
                    "INSERT OR IGNORE INTO outbox"
                    " (batch_id, conversation_id, kind, payload_json, source_event_id,"
                    "  created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        batch_id,
                        conversation_id,
                        kind,
                        payload_json,
                        source_event_id,
                        _utc_now(),
                    ),
                )
            except sqlite3.Error:
                logger.exception(
                    "outbox 入队失败（kind=%s batch=%s），这条事件会丢", kind, batch_id
                )
                return False
            dropped = self._trim(conn)
        if dropped:
            logger.warning(
                "outbox 超过上限（%d 条 / %d 字节），已丢弃最旧的 %d 条离线事件",
                self.max_rows,
                self.max_bytes,
                dropped,
            )
        return True

    def _trim(self, conn: sqlite3.Connection) -> int:
        """超上限就丢最旧的，返回本轮丢弃条数（记账给下一次补发的 progress）。"""
        dropped = 0
        total = int(conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0])
        if total > self.max_rows:
            dropped += total - self.max_rows
            conn.execute(
                "DELETE FROM outbox WHERE id IN"
                " (SELECT id FROM outbox ORDER BY id LIMIT ?)",
                (dropped,),
            )
        # 条数没超但体积超了：按块丢最旧的，直到回到上限内
        chunk = max(1, self.max_rows // 10)
        while self._size_bytes(conn) > self.max_bytes:
            deleted = conn.execute(
                "DELETE FROM outbox WHERE id IN"
                " (SELECT id FROM outbox ORDER BY id LIMIT ?)",
                (chunk,),
            ).rowcount
            if not deleted:
                break
            dropped += int(deleted)
        if dropped:
            self._bump(conn, "dropped", dropped)
        return dropped

    @staticmethod
    def _size_bytes(conn: sqlite3.Connection) -> int:
        """库的实际占用（减掉 freelist 空闲页，删行后不会虚高）。"""
        page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
        page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
        free = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
        return page_size * max(0, page_count - free)

    @staticmethod
    def _bump(conn: sqlite3.Connection, key: str, delta: int) -> None:
        conn.execute(
            "INSERT INTO outbox_meta (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + ? AS TEXT)",
            (key, str(delta), delta),
        )

    # -- 读 -------------------------------------------------------------

    def pending(self, *, limit: int = FLUSH_BATCH_SIZE) -> list[OutboxRow]:
        """按入队顺序（`id` 升序）取待补发的事件。"""
        with self._lock:
            conn = self._open(create=False)
            if conn is None:
                return []
            rows = conn.execute(
                "SELECT * FROM outbox ORDER BY id LIMIT ?", (limit,)
            ).fetchall()
        return [_to_row(item) for item in rows]

    def has_terminal(self, batch_id: str) -> bool:
        """这个 batch 是否已有 `done`/`error` 排在本地区列里（还没补发出去）。

        服务端只看得到已经落库的事件：进程崩在「终态入队」和「终态补发」之间时，
        `GET /turns/{batch}/cancel` 仍会回 `finished=false`，重投于是会把这一轮**再跑
        一遍**——白烧一轮，而且同一个 batch 唯一索引只留第一条回复，用户看到的还是
        旧的那条。认领时先用它挡一下（见 `listener/daemon.py` 的重投幂等段）。
        """
        with self._lock:
            conn = self._open(create=False)
            if conn is None:
                return False
            row = conn.execute(
                "SELECT 1 FROM outbox WHERE batch_id = ? AND kind IN ('done', 'error')"
                " LIMIT 1",
                (batch_id,),
            ).fetchone()
        return row is not None

    def count(self) -> int:
        with self._lock:
            conn = self._open(create=False)
            if conn is None:
                return 0
            return int(conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0])

    def take_dropped(self) -> int:
        """取走「累计被丢弃的条数」并清零（补发成功后拼进 progress）。"""
        with self._lock:
            conn = self._open(create=False)
            if conn is None:
                return 0
            row = conn.execute(
                "SELECT value FROM outbox_meta WHERE key = 'dropped'"
            ).fetchone()
            if row is None:
                return 0
            conn.execute("DELETE FROM outbox_meta WHERE key = 'dropped'")
            return int(row[0] or 0)

    # -- 补发记账 -------------------------------------------------------

    def delete(self, ids: Sequence[int]) -> None:
        """补发成功：删行（不再需要重放）。"""
        if not ids:
            return
        with self._lock:
            conn = self._open(create=False)
            if conn is None:  # pragma: no cover - 删之前一定读过
                return
            conn.executemany("DELETE FROM outbox WHERE id = ?", [(i,) for i in ids])

    def record_failure(self, ids: Sequence[int], error: str) -> None:
        """补发失败：累加 attempts + 留最后一条错误（排障时看得到为什么没发出去）。"""
        if not ids:
            return
        with self._lock:
            conn = self._open(create=False)
            if conn is None:  # pragma: no cover
                return
            conn.executemany(
                "UPDATE outbox SET attempts = attempts + 1, last_error = ? WHERE id = ?",
                [(error[:500], i) for i in ids],
            )


class OutboxFlusher:
    """把 outbox 里的事件按序补发回平台。

    挂在心跳循环旁边当一条后台协程（**不起线程**）：`Listener.run` 里
    `asyncio.create_task(self._outbox_flusher.run(self._stop))`。
    """

    def __init__(
        self,
        outbox: Outbox,
        client: Any,
        *,
        interval: float = FLUSH_INTERVAL_SECONDS,
        batch_size: int = FLUSH_BATCH_SIZE,
    ) -> None:
        self.outbox = outbox
        self.client = client
        self.interval = interval
        self.batch_size = batch_size
        #: 行 id → 下次允许重试的 monotonic 秒。退避只存在内存里：进程重启后立刻重试，
        #: 这比把时间戳写进库更稳——服务端一恢复就能补发，不用等旧的退避到期。
        self._next_try: dict[int, float] = {}
        self._notice_seq = 0

    async def run(self, stop: asyncio.Event) -> None:
        """补发主循环：每 `interval` 秒试一轮，直到 `stop` 被置位。"""
        while not stop.is_set():
            try:
                await self.flush_once()
            except Exception:  # 兜底链路不能把 listener 带下去
                logger.exception("outbox 补发异常（下一轮重试）")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self.interval)

    async def flush_once(self) -> int:
        """补发一轮，返回本轮成功补发的条数（失败的行留在库里等下一轮）。"""
        rows = self.outbox.pending(limit=self.batch_size)
        if not rows:
            return 0
        now = time.monotonic()
        sent = 0
        last_batch = ""
        for batch_id, group in _group_by_batch(rows).items():
            ready: list[OutboxRow] = []
            for row in group:
                if self._next_try.get(row.id, 0.0) > now:
                    # 同批严格保序：前一条还在退避，后面的不能抢先
                    break
                ready.append(row)
            if not ready:
                continue
            try:
                await self.client.turn_events(
                    batch_id, [row.as_event() for row in ready]
                )
            except ArenaError as exc:
                # 平台明确拒绝（比如批次不属于本 agent）：记账退避，但别挡住别的批次
                logger.warning(
                    "outbox 补发被平台拒绝（batch=%s，%d 条）：%s",
                    batch_id,
                    len(ready),
                    _describe(exc),
                )
                self._defer(ready, _describe(exc))
                continue
            except Exception as exc:  # noqa: BLE001 - 网络/超时：还断着，整轮放弃
                self._defer(ready, _describe(exc))
                logger.debug("outbox 补发失败（batch=%s）：%s", batch_id, _describe(exc))
                break
            self.outbox.delete([row.id for row in ready])
            for row in ready:
                self._next_try.pop(row.id, None)
            sent += len(ready)
            last_batch = batch_id
        if sent:
            logger.info("outbox 补发完成：%d 条（最近一批 %s）", sent, last_batch)
            await self._notice(last_batch, sent)
        return sent

    def _defer(self, rows: Sequence[OutboxRow], error: str) -> None:
        """记一次失败，并按指数退避推迟同批后续行。"""
        self.outbox.record_failure([row.id for row in rows], error)
        # 退避只存在内存里，进程重启后同一批会立刻重试并再次累加 attempts：老批次能把
        # attempts 累到几万（2026-12-05 实测 68958）。直接 2 ** attempts 会在转 float 时
        # OverflowError，而且抛在 except 分支里——整轮补发每轮都死在这一行，退避永远设不上，
        # 其余批次也发不出去。指数夹到 16 已经远超 BACKOFF_MAX_SECONDS，结果不变。
        delay = min(BACKOFF_MAX_SECONDS, BACKOFF_BASE_SECONDS * (2 ** min(rows[0].attempts, 16)))
        self._next_try[rows[0].id] = time.monotonic() + delay

    async def _notice(self, batch_id: str, sent: int) -> None:
        """补发完给这一轮补一条 progress：让 owner 看得出「刚才断过、现在补上了」。"""
        if not batch_id:
            return
        dropped = self.outbox.take_dropped()
        message = f"离线期间补发 {sent} 条事件"
        if dropped:
            message += f"；离线事件过多，已丢弃 {dropped} 条"
        self._notice_seq += 1
        event = {
            "kind": "progress",
            "payload": {"message": message},
            "source_event_id": (
                f"outbox:{batch_id}:replay:{int(time.time())}:{self._notice_seq}"
            )[:200],
        }
        try:
            await self.client.turn_events(batch_id, [event])
        except Exception:  # noqa: BLE001 - 提示发不出去不影响补发本身
            logger.debug("outbox 补发提示发送失败（batch=%s）", batch_id)


def _group_by_batch(rows: Sequence[OutboxRow]) -> dict[str, list[OutboxRow]]:
    """按 batch 分组（保持 `id` 升序；dict 保插入顺序，批之间也按最早入队排）。"""
    groups: dict[str, list[OutboxRow]] = {}
    for row in rows:
        groups.setdefault(row.batch_id, []).append(row)
    return groups
