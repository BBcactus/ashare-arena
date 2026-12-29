"""3 秒行情流的 seq 水位持久化（本地小 JSON 文件，原子替换写）。

设计取舍：不加表（设计稿 §4.10），也不用 `config` 表（跨领域写 + 审计/乐观锁，
不适合每 3 秒写一次的水位）。文件只存 `{trade_date, seq}`；换交易日时旧水位自然
失效（load 返回 None），由 `QuoteStreamSequencer` 显式记 `seq_reset` gap。
读/写异常向上抛，由用例层转成 `seq_persist_failed` gap，不吞错、不阻塞采集。
"""
from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path

import anyio


class FileQuoteStreamSeqStore:
    """实现 `QuoteStreamSeqStorePort`：每交易日一个 `seq` 水位文件。"""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)

    @property
    def path(self) -> Path:
        return self._path

    async def load(self, trade_date: date) -> int | None:
        return await anyio.to_thread.run_sync(self._load_sync, trade_date)

    async def save(self, trade_date: date, seq: int) -> None:
        await anyio.to_thread.run_sync(self._save_sync, trade_date, seq)

    def _load_sync(self, trade_date: date) -> int | None:
        if not self._path.exists():
            return None
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"读取 seq 水位失败: {self._path}") from exc
        if not isinstance(payload, dict):
            raise TypeError(f"seq 水位文件格式非法: {self._path}")
        if payload.get("trade_date") != trade_date.isoformat():
            return None
        seq = payload.get("seq")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
            raise RuntimeError(f"seq 水位值非法: {seq!r}")
        return seq

    def _save_sync(self, trade_date: date, seq: int) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"trade_date": trade_date.isoformat(), "seq": int(seq)}
        tmp = self._path.with_name(f"{self._path.name}.tmp.{os.getpid()}")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self._path)
