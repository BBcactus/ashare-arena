"""跨层可复用的 Pydantic 字段类型（HTTP 出口 / 入口）。

**为什么单独一个文件**：`app/shared/kernel/time.py` 被 domain 层 import，domain 零框架
依赖（backend/CLAUDE.md §1），所以带 pydantic 的注解不能放进 `time.py`。

**用途**：响应模型里凡是 datetime 字段，一律声明成 `BeijingDateTime`，
序列化自动走唯一出口 `to_beijing_iso`（`+08:00`），不再逐个手写 `.isoformat()`。
见 `docs/standards/time.md` §2。

    class AccountOut(BaseModel):
        as_of: BeijingDateTime

    AccountOut(as_of=datetime.now(UTC)).model_dump_json()  # "…+08:00"

出口：响应模型的 datetime 字段用 `BeijingDateTime`，序列化自动走 `to_beijing_iso`。
入口：**要参与时间比较**的请求字段（如 `due_at` / `next_at`）用 `AwareDateTime`——
naive 输入按上海墙上时间补 tzinfo，否则 `naive <= aware` 会抛 TypeError 变成 500。
纯展示/透传的时间字段仍可用普通 `datetime`。
"""
from __future__ import annotations

from datetime import datetime
from typing import Annotated

from pydantic import AfterValidator, PlainSerializer

from app.shared.kernel.time import to_beijing_iso, to_cn

#: datetime → `+08:00` ISO 字符串（None 原样保留）。
#: 用 `to_beijing_iso` 而不是 lambda，保证与所有手写出口逐字一致。
BeijingDateTime = Annotated[
    datetime, PlainSerializer(to_beijing_iso, return_type=str, when_used="json")
]

#: 入参 datetime：naive 按上海墙上时间补 tzinfo（`to_cn` 的唯一 naive 约定），
#: aware 只做同瞬转换（时刻不变）。用于会和 `now_utc()` 比较的字段，
#: 避免 `can't compare offset-naive and offset-aware datetimes` 冒成 500。
AwareDateTime = Annotated[datetime, AfterValidator(to_cn)]
