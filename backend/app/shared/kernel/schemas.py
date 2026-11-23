"""跨层可复用的 Pydantic 字段类型（HTTP 出口专用）。

**为什么单独一个文件**：`app/shared/kernel/time.py` 被 domain 层 import，domain 零框架
依赖（backend/CLAUDE.md §1），所以带 pydantic 的注解不能放进 `time.py`。

**用途**：响应模型里凡是 datetime 字段，一律声明成 `BeijingDateTime`，
序列化自动走唯一出口 `to_beijing_iso`（`+08:00`），不再逐个手写 `.isoformat()`。
见 `docs/standards/time.md` §2。

    class AccountOut(BaseModel):
        as_of: BeijingDateTime

    AccountOut(as_of=datetime.now(UTC)).model_dump_json()  # "…+08:00"

注意：**只用于响应模型**；请求体仍用普通 `datetime`（入参按客户端给的时区解析）。
"""
from __future__ import annotations

from datetime import datetime
from typing import Annotated

from pydantic import PlainSerializer

from app.shared.kernel.time import to_beijing_iso

#: datetime → `+08:00` ISO 字符串（None 原样保留）。
#: 用 `to_beijing_iso` 而不是 lambda，保证与所有手写出口逐字一致。
BeijingDateTime = Annotated[
    datetime, PlainSerializer(to_beijing_iso, return_type=str, when_used="json")
]
