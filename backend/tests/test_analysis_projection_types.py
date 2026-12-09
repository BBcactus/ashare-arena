"""投影类型同步守卫：analysis 侧 `table()` 投影的列类型必须与 marketdata ORM 模型一致。

analysis 跨域只读用 `table()` 列投影（不 import 对端 ORM，见
`.claude/skills/arena-backend/reference/layering.md`），列名与类型是**手写快照**：marketdata
模型改类型/精度而投影不跟，运行时行为会悄悄漂移（`Numeric(18,2)` 精度、timestamptz、
JSONB 等）。本用例程序化对比两处投影（`repository.py` / `pattern_repository.py`）与
`app.marketdata.infrastructure.models` 的列定义，断言类型签名（类型类名 + 渲染串 +
Numeric 的 precision/scale + DateTime 的 timezone）逐列一致。纯对象比较，不连库。

投影是「最小列集」：只要求投影里的每一列都能在模型里找到且类型一致；模型多出来的列
不参与比较。投影新增列/新表时在 `PROJECTIONS` 登记并同步 `EXPECTED_PROJECTED_COLUMNS`。
"""
from __future__ import annotations

from typing import Any

from app.analysis.infrastructure import pattern_repository, repository
from app.marketdata.infrastructure import models

#: (投影 table, 对端 ORM 模型) 清单：新增跨域读投影时在这里登记。
PROJECTIONS = [
    (repository._EMOTION_DAILY, models.EmotionDaily),
    (repository._ZT_POOL, models.ZtPool),
    (repository._STOCK_FLOW, models.StockFlow),
    (repository._STOCK_THEME, models.StockTheme),
    (repository._LHB_STOCK_STAT, models.LhbStockStat),
    (repository._LHB_RECORD, models.LhbRecord),
    (repository._SECTOR_MEMBER, models.SectorMember),
    (repository._SECTOR_META, models.SectorMeta),
    (repository._SECTOR_SNAPSHOT_BATCH, models.SectorMemberSnapshotBatch),
    (repository._SECTOR_SNAPSHOT_MEMBER, models.SectorMemberSnapshot),
    (pattern_repository._KLINE_DAILY, models.KlineDaily),
    (pattern_repository._SECURITIES, models.Security),
    (pattern_repository._ZT_POOL, models.ZtPool),
]

#: 当前投影列总数（repository 45 + pattern 17）。列数变化时同步更新——防止投影悄悄
#: 缩列/漏登记后本用例静默变空转。P17 龙虎榜计分新增 `_LHB_RECORD`（6 列，含 ORDER BY 用的
#: `trade_id`）；P17 修复轮把 `_LHB_STOCK_STAT` 从 6 列缩到 2 列（四净额无消费方，
#: 只留存在性判据）：49 → 54 → 51；item 60 给 `_LHB_RECORD` 补 `reason`（评分理由的
#: 窗口判据，不参与计分）：51 → 52；LHB 晚到补扫给 `_LHB_RECORD` 补 `ingested_at`
#: （primary 发布的 max(ingested_at) 作新鲜度基线）：52 → 53；补扫评审修复轮补
#: `_SECTOR_SNAPSHOT_BATCH`（6 列）/ `_SECTOR_SNAPSHOT_MEMBER`（3 列），历史日概念维
#: 按交易日 15:35 计划首评时点的 as-of 成分快照重建（F9 稳定锚点）：53 → 62。
EXPECTED_PROJECTED_COLUMNS = 62


def _type_signature(type_: Any) -> tuple[str, str, int | None, int | None, bool | None]:
    """类型签名：类名 + 渲染串 + Numeric 的 precision/scale + DateTime 的 timezone。"""
    return (
        type(type_).__name__,
        str(type_),
        getattr(type_, "precision", None),
        getattr(type_, "scale", None),
        getattr(type_, "timezone", None),
    )


def test_projection_column_types_match_marketdata_models() -> None:
    mismatches: list[str] = []
    compared = 0
    for projection, model in PROJECTIONS:
        model_columns = model.__table__.c
        for column in projection.c:
            location = f"{projection.name}.{column.name}"
            model_column = model_columns.get(column.name)
            if model_column is None:
                mismatches.append(f"{location}: 对端模型 {model.__name__} 没有这一列")
                continue
            compared += 1
            projected = _type_signature(column.type)
            source = _type_signature(model_column.type)
            if projected != source:
                mismatches.append(f"{location}: 投影 {projected} != 模型 {source}")
    assert not mismatches, (
        f"投影列类型与 marketdata 模型不一致（共比较 {compared} 列）：\n"
        + "\n".join(mismatches)
    )
    assert compared == EXPECTED_PROJECTED_COLUMNS, (
        f"投影列数 {compared} != 登记的 {EXPECTED_PROJECTED_COLUMNS}："
        "投影增删列后请同步 PROJECTIONS / EXPECTED_PROJECTED_COLUMNS（并更新 P16 报告）"
    )
