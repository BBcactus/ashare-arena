"""龙虎榜别名/画像参考数据的启动种子（item 390）。

**为什么要种**：`lhb_seat_alias` / `lhb_alias_seat` / `lhb_alias_profile` 是人工维护的
参考数据，没有任何代码路径能从东财重建；`lhb_seat_stats` 虽可重算，但新环境没有
`lhb_record` + `lhb_seat` 原始历史。不种，新环境启动后 `dragon_tiger_get(view=seats)`
只有营业部全名、没有游资别名和 grade，`/lhb/seats` 与 `/lhb/profiles` 直接空。

数据文件 `lhb_seed.json` 与 `holidays.json` 同目录，由 `scripts/export_lhb_seed.py`
从有数据的开发库导出（三张别名表全量 + 最新一版席位画像，约 970 行）。
其中 `lhb_seat_alias` / `lhb_alias_seat` 的 `source="auto:seat_name"` 行由
`scripts/lhb_alias_coverage.py` 从营业部全名派生（展示别名兜底，非游资身份），
其余 curated 行才是人工维护的别名知识。

**幂等且不覆盖人工改动**：四张表都用 `ON CONFLICT DO NOTHING`（守卫各自的 PK）。
控制台改过的别名、画像的 `tags/style/description` 不会被重启冲回导出时的旧值；
共享开发库上跑是 no-op。

时间戳列（`created_at/updated_at/ingested_at`）不在文件里，由数据库 `server_default now()`
生成——灌进新环境的时刻才是它的 `ingested_at`。

`lhb_seat_stats` 只种导出时那一批：每日 job（`RefreshLhbSeatStats`）会写更新的一整批，
本种子不会挡住它。
"""
from __future__ import annotations

import json
import logging
from datetime import date
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlalchemy import Date, Numeric
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.marketdata.infrastructure.models import (
    LhbAliasProfile,
    LhbAliasSeat,
    LhbSeatAlias,
    LhbSeatStats,
)

logger = logging.getLogger(__name__)

SEED_PATH = Path(__file__).with_name("lhb_seed.json")

#: 表名 → (ORM 模型, ON CONFLICT 守卫的列)
_SEED_TABLES: dict[str, tuple[Any, tuple[str, ...]]] = {
    "lhb_seat_alias": (LhbSeatAlias, ("seat_code",)),
    "lhb_alias_seat": (LhbAliasSeat, ("alias", "seat_code")),
    "lhb_alias_profile": (LhbAliasProfile, ("alias",)),
    "lhb_seat_stats": (LhbSeatStats, ("seat_code", "as_of_date")),
}

#: 按依赖顺序灌：别名映射先于画像，画像先于席位评级（都无外键，仅方便排错时读日志）
_SEED_ORDER = (
    "lhb_seat_alias",
    "lhb_alias_seat",
    "lhb_alias_profile",
    "lhb_seat_stats",
)


@lru_cache(maxsize=1)
def load_lhb_seed() -> dict[str, Any]:
    """读一次数据文件（进程内缓存）；文件不存在时返回空壳，由调用方决定降级。"""
    if not SEED_PATH.exists():
        logger.warning("龙虎榜参考数据文件缺失：%s", SEED_PATH)
        return {"version": 0, "counts": {}, "tables": {}}
    with SEED_PATH.open(encoding="utf-8") as handle:
        return json.load(handle)


def _coerce_row(model: Any, row: dict[str, Any]) -> dict[str, Any]:
    """JSON 里的字符串化数值/日期转回列类型；JSONB 的 list/dict 原样传。"""
    values: dict[str, Any] = {}
    for column in model.__table__.columns:
        if column.name not in row:
            continue
        value = row[column.name]
        if value is not None:
            if isinstance(column.type, Numeric):
                value = Decimal(str(value))
            elif isinstance(column.type, Date):
                value = date.fromisoformat(value)
        values[column.name] = value
    return values


async def seed_lhb_reference(session: AsyncSession) -> dict[str, int]:
    """把导出的龙虎榜参考数据幂等灌入，返回每张表实际写入的行数（已存在的不计）。

    只 INSERT 缺失行：`ON CONFLICT DO NOTHING` 让控制台的人工改动（别名、画像
    `tags/style/description`）在重启后原样保留。
    """
    data = load_lhb_seed()
    tables = data.get("tables") or {}
    inserted: dict[str, int] = {}
    for name in _SEED_ORDER:
        rows = tables.get(name) or []
        if not rows:
            inserted[name] = 0
            continue
        model, conflict_keys = _SEED_TABLES[name]
        statement = (
            pg_insert(model)
            .values([_coerce_row(model, row) for row in rows])
            .on_conflict_do_nothing(index_elements=list(conflict_keys))
        )
        result = await session.execute(statement)
        inserted[name] = max(result.rowcount or 0, 0)
    await session.commit()
    if any(inserted.values()):
        logger.info("龙虎榜参考数据种子写入：%s", inserted)
    return inserted


__all__ = ["SEED_PATH", "load_lhb_seed", "seed_lhb_reference"]
