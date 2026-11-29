"""会话重建键里「比赛签名」那一半（item 273 S1）。

为什么放在 shared 而不是 prompt.py：签名由**服务端**算
（`GET /api/v1/agent/environment/rebuild-key`），由 listener 组装进 `rebuild_key`。
放 listener 的 `prompt.py` 会让 identity 反向 import agent 的客户端代码；放 identity 又
让 listener 依赖服务端基础设施。它本身是纯函数（无 I/O、无框架），所以落共享内核。

签名只覆盖「比赛段」渲染的参赛事实：报名、退赛、结算、换比赛账户、规则快照升版会变；
净值 / 名次 / 资金**不进签名**（实时查询，不是 system 快照），赛事**改名**也不进（只改
展示文案，不值得为它扔掉一次前缀缓存）。空列表返回空串——「没参赛」本身是一个稳定状态。
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

#: 比赛签名覆盖的字段（改动这里等于改重建判据，必须同步 `PROMPT_BUILD_VERSION` 的语义）。
COMPETITION_SIGNATURE_FIELDS = ("contest_id", "account_id", "account_name", "prompt_version")


def competition_signature(contests: Sequence[Mapping[str, Any]]) -> str:
    """参赛关系签名：sha256(排序后的参赛行)[:12]；无有效参赛返回空串。"""
    rows: list[dict[str, Any]] = []
    for item in contests or []:
        if not isinstance(item, Mapping) or not item.get("contest_id"):
            continue
        rows.append(
            {
                "contest_id": int(item.get("contest_id") or 0),
                "account_id": str(item["account_id"]) if item.get("account_id") else None,
                "account_name": str(item.get("account_name") or ""),
                "prompt_version": item.get("prompt_version"),
            }
        )
    if not rows:
        return ""
    rows.sort(key=lambda row: (row["contest_id"], row["account_id"] or ""))
    payload = json.dumps(rows, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]
