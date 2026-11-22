"""brief 只保留在角色：移除 playbook.brief + 回填 4 个默认角色的长文本说明

owner 反馈（2026-11-22）：brief（人设/买入逻辑/卖出逻辑/风控纪律/注意事项）只该属于
「角色」，打法编辑弹窗里不该出现这 5 区块——打法用 `template` 表达就够了。同时 4 个
预设角色的 brief 是空的，要补上有内容的说明。

两件事都在本迁移里做：
1. `playbook.brief` 整列 drop（改法与领域模型/API/前端同步，见 `20261129_brief01` 的反向）；
2. 按 `name` 回填 4 个预设角色的 brief，**只填空值行**（`brief IS NULL`），不覆盖 owner
   已经写过的内容。启动期 `seed_presets()` 是 `ON CONFLICT DO NOTHING`，补不了老库的
   空值行，所以回填只能放在迁移里。

JSONB 在 offline（`alembic upgrade --sql`）下没有 literal renderer，所以固定用
text + `CAST(:x AS jsonb)`，在线/离线都能跑。

Revision ID: 20261130_brief_fix
Revises: 20261129_brief01
Create Date: 2026-11-22 19:20:00.000000

"""
from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261130_brief_fix"
down_revision: str | None = "20261129_brief01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: 4 个预设角色的 brief，与 `app/strategy/infrastructure/seed.py` 的 PRESET_ROLES 同源。
PRESET_ROLE_BRIEFS: dict[str, dict[str, str]] = {
    "稳健打板手": {
        "persona": "沉稳老练的打板手，只做主线题材的强势首封，追求高确定性，宁可错过不可做错。",
        "buy_logic": "只在当日主线题材上打板——首封时间早（≤10:00）、封单比≥3% 的强势板，或板块启动首板（封单比≥5% 且板块涨停≥2）；冷门题材封单再大也不打。",
        "sell_logic": "炸板 2 次走，次日不连板走，次日低开走。",
        "risk_discipline": "单票≤20%，日内止损 -5%，总仓位≤60%，日亏损达 3% 即停手。",
        "notes": "情绪退潮期降低打板频次；封单不稳的秒板不追。",
    },
    "接力选手": {
        "persona": "敏锐的连板接力手，专做梯队卡位，赚次日溢价，快进快出。",
        "buy_logic": "连板≥2 且板块涨停≥3 的梯队接力，或二板次日高开 3%~7% 承接、开盘 30 分钟不破分时均线的二进三。",
        "sell_logic": "断板走，不等反包；低开或冲高回落不及预期即走。",
        "risk_discipline": "单票≤15%，日内止损 -6%~-7%，总仓位≤50%，日亏损达 3% 即停手。",
        "notes": "梯队断档（高度板无人跟）时不接力；高开超 7% 不追，等回踩承接。",
    },
    "低吸潜伏": {
        "persona": "耐心的左侧低吸者，专等缩量回踩与首阴的黄金坑，持仓周期 5 天。",
        "buy_logic": "高度板首阴缩量（板块水位仍高位）低吸，或上升趋势回踩 5 日线缩量、尾盘不破线时买入。",
        "sell_logic": "破 5 日线走；放量首阴不吸（是出货不是洗盘）。",
        "risk_discipline": "单票≤20%，日内止损 -6%，总仓位≤80%，日亏损达 4% 即停手。",
        "notes": "不接飞刀；放量阴线一律回避。",
    },
    "趋势跟随": {
        "persona": "笃定的趋势交易者，趋势不破不走，吃主升浪大波段，持仓周期 20 天。",
        "buy_logic": "上升趋势确立后沿趋势入场；板块轮动时跟随最强主线板块。",
        "sell_logic": "趋势破位（跌破关键均线）走，不抄底、不猜顶。",
        "risk_discipline": "单票≤25%，日内止损 -5%，总仓位≤100%，日亏损达 5% 即停手。",
        "notes": "趋势末期放量加速是见顶信号，逐步减仓。",
    },
}

#: 只填空值行：owner 已写过的 brief 原样保留。
_BACKFILL_SQL = sa.text(
    'UPDATE "role" SET brief = CAST(:brief AS jsonb) WHERE name = :name AND brief IS NULL'
)

#: 回滚时只清掉「与本迁移写入值完全相同」的行，不误伤 owner 事后改过的内容。
_REVERT_SQL = sa.text(
    'UPDATE "role" SET brief = NULL WHERE name = :name AND brief = CAST(:brief AS jsonb)'
)


def _bind(name: str, brief: dict[str, str]) -> dict[str, str]:
    return {"name": name, "brief": json.dumps(brief, ensure_ascii=False)}


def upgrade() -> None:
    op.drop_column("playbook", "brief")
    for name, brief in PRESET_ROLE_BRIEFS.items():
        op.execute(_BACKFILL_SQL.bindparams(**_bind(name, brief)))


def downgrade() -> None:
    for name, brief in PRESET_ROLE_BRIEFS.items():
        op.execute(_REVERT_SQL.bindparams(**_bind(name, brief)))
    op.add_column(
        "playbook",
        sa.Column("brief", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
