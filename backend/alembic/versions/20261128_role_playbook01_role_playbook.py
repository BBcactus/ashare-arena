"""strategy role / playbook (授权对象与打法模板)

切片 2：把 `docs/agent-cycle-and-arena.md` §二 定义、代码一直没落地的 **Role** 与
**Playbook** 落成 strategy 域一等数据实体。

- `playbook`：打法是数据不是代码。9 个预设 key 固定（`docs/glossary.md:63`），
  agent 生成的新打法用 `custom_*` / `agent_*`；`version` 用来追溯模板演进。
- `role`：授权对象模板（mandate 硬约束 + allowed_playbooks + 风格），用户可选预设
  或自定义。本迁移只建表，**不接线** `identity.agent.role` / `playbook_id`（后续切片）。

种子用 `INSERT ... ON CONFLICT DO NOTHING`：重复跑迁移不重复插，也不覆盖 owner
改过的预设行（`version>1` 保留）。启动期 `seed_presets()` 用同一份数据补老库。

**种子数据在本迁移内冻结成字面量快照**（2026-11-23 修正）：原实现是
`from app.strategy.infrastructure.seed import PRESET_PLAYBOOKS, PRESET_ROLES`，再
`bindparams(**item)`。seed.py 后来给角色加了 `brief` / `tags`，`bindparams()` 遇到 SQL
没声明的参数直接抛 `ArgumentError: This text() construct doesn't define a bound
parameter named 'brief'`——**全新库根本跑不到 head**（开发库早已过这一版，所以一直没暴露）。
历史迁移必须自足：迁移当时插入什么就写死什么，此后 seed.py 怎么演进都与本迁移无关。
下面的 13 条（9 打法 + 4 角色）取自生产库实际值；`role.mandate` 按后续迁移
`20261202_drop_capital` 已去掉 `capital` 键，与本迁移跑完后、再被该迁移处理的结果等价
（老库重跑是 no-op）。

Revision ID: 20261128_role_playbook01
Revises: 20261128_candidates01
Create Date: 2026-11-22 15:45:00.000000

"""
from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261128_role_playbook01"
down_revision: str | None = "20261128_candidates01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# JSONB 列在 offline（`alembic upgrade --sql`）下没有 literal renderer，所以种子 SQL
# 用 text + `CAST(:x AS jsonb)`：迁移在线/离线都能跑，也不用手工拼 JSON 字面量。
PLAYBOOK_SEED_SQL = sa.text(
    "INSERT INTO playbook (key, name, version, template, description, source, status) "
    "VALUES (:key, :name, :version, CAST(:template AS jsonb), :description, :source, :status) "
    "ON CONFLICT (key) DO NOTHING"
)

ROLE_SEED_SQL = sa.text(
    "INSERT INTO role (name, mandate, allowed_playbooks, forbidden, style, horizon, source, status) "
    "VALUES (:name, CAST(:mandate AS jsonb), CAST(:allowed_playbooks AS jsonb), "
    "CAST(:forbidden AS jsonb), :style, :horizon, :source, :status) "
    "ON CONFLICT (name) DO NOTHING"
)


PRESET_PLAYBOOKS_SNAPSHOT: list[dict[str, Any]] = [
    {
        "key": "daban",
        "name": "打板",
        "version": 1,
        "template": {
            "exit": "炸板 2 次走，或次日不连板走",
            "mode": "daban",
            "entry": "首封时间 <= 10:00 且封单比 >= 3%，或竞价高开 5% 内封板",
            "notes": "只做当日主线题材，冷门题材封单再大也不打",
            "sizing_pct": 20,
            "entry_window": "09:30-14:30",
            "stop_loss_pct": -5,
            "take_profit_pct": None
        },
        "description": "主线题材首封打板，只看封单强度与封板时间",
        "source": "preset",
        "status": "active"
    },
    {
        "key": "erjin3",
        "name": "二进三",
        "version": 1,
        "template": {
            "exit": "不及预期（低开或冲高回落）走",
            "mode": "erjin3",
            "entry": "二板次日高开 3%~7% 承接，开盘 30 分钟不破分时均线",
            "notes": "高开超过 7% 不追，等回踩承接",
            "sizing_pct": 15,
            "entry_window": "09:30-10:30",
            "stop_loss_pct": -7,
            "take_profit_pct": None
        },
        "description": "二板进三板的高胜率卡位",
        "source": "preset",
        "status": "active"
    },
    {
        "key": "jieli",
        "name": "接力",
        "version": 1,
        "template": {
            "exit": "断板走，不等反包",
            "mode": "jieli",
            "entry": "连板 >= 2 且板块涨停 >= 3，次日竞价不弱于预期",
            "notes": "梯队断档（高度板无人跟）时不接力",
            "sizing_pct": 20,
            "entry_window": "09:30-14:30",
            "stop_loss_pct": -6,
            "take_profit_pct": None
        },
        "description": "连板梯队接力，赚的是次日溢价",
        "source": "preset",
        "status": "active"
    },
    {
        "key": "low_absorb",
        "name": "低吸",
        "version": 1,
        "template": {
            "exit": "破新低走",
            "mode": "low_absorb",
            "entry": "情绪冰点（跌停家数高位回落）+ 龙头超跌",
            "notes": "左侧分批，不在冰点当天满仓",
            "sizing_pct": 15,
            "entry_window": "13:00-14:50",
            "stop_loss_pct": -7,
            "take_profit_pct": None
        },
        "description": "情绪冰点埋伏龙头超跌",
        "source": "preset",
        "status": "active"
    },
    {
        "key": "ma5_pullback",
        "name": "5日线回踩",
        "version": 1,
        "template": {
            "exit": "收盘破 5 日线走",
            "mode": "ma5_pullback",
            "entry": "上升趋势回踩 5 日线缩量，尾盘不破线",
            "notes": "放量破线不接，等重新站上",
            "sizing_pct": 20,
            "entry_window": "13:00-14:50",
            "stop_loss_pct": -5,
            "take_profit_pct": None
        },
        "description": "上升趋势中的缩量回踩买点",
        "source": "preset",
        "status": "active"
    },
    {
        "key": "sector_rotate",
        "name": "板块轮动",
        "version": 1,
        "template": {
            "exit": "轮动失败（板块退回缩量）走",
            "mode": "sector_rotate",
            "entry": "板块水位 rankPct 低位且当日出现异动（涨停/资金流入）",
            "notes": "只切一次，不来回追两个板块",
            "sizing_pct": 20,
            "entry_window": "09:30-14:30",
            "stop_loss_pct": -6,
            "take_profit_pct": None
        },
        "description": "从高位板块切到低位异动板块",
        "source": "preset",
        "status": "active"
    },
    {
        "key": "shouban",
        "name": "首板",
        "version": 1,
        "template": {
            "exit": "次日低开走",
            "mode": "shouban",
            "entry": "首板封单比 >= 5% 且板块涨停 >= 2",
            "notes": "孤立首板（板块无跟风）降低仓位或不打",
            "sizing_pct": 20,
            "entry_window": "09:30-14:30",
            "stop_loss_pct": -5,
            "take_profit_pct": None
        },
        "description": "板块启动首板，赚情绪扩散的钱",
        "source": "preset",
        "status": "active"
    },
    {
        "key": "shouyin",
        "name": "首阴低吸",
        "version": 1,
        "template": {
            "exit": "破 5 日线走",
            "mode": "shouyin",
            "entry": "高度板首阴缩量、板块水位仍在高位",
            "notes": "放量首阴不低吸（是出货不是洗盘）",
            "sizing_pct": 15,
            "entry_window": "09:30-14:30",
            "stop_loss_pct": -6,
            "take_profit_pct": None
        },
        "description": "高度板首次阴线的低吸机会",
        "source": "preset",
        "status": "active"
    },
    {
        "key": "trend_follow",
        "name": "趋势跟随",
        "version": 1,
        "template": {
            "exit": "跌破 20 日线走",
            "mode": "trend_follow",
            "entry": "站上 20 日线且量能温和放大",
            "notes": "趋势票不追高，回踩分批",
            "sizing_pct": 25,
            "entry_window": "09:30-14:50",
            "stop_loss_pct": -8,
            "take_profit_pct": None
        },
        "description": "20 日线之上的中线趋势",
        "source": "preset",
        "status": "active"
    }
    ]

PRESET_ROLES_SNAPSHOT: list[dict[str, Any]] = [
    {
        "name": "稳健打板手",
        "mandate": {
            "max_gross_pct": 0.6,
            "max_position_pct": 0.2,
            "max_daily_loss_pct": 0.03,
            "max_trades_per_day": 8
        },
        "allowed_playbooks": [
            "daban",
            "shouban"
        ],
        "forbidden": [],
        "style": "只在主线题材上打板",
        "horizon": "1d",
        "source": "preset",
        "status": "active"
    },
    {
        "name": "接力选手",
        "mandate": {
            "max_gross_pct": 0.5,
            "max_position_pct": 0.15,
            "max_daily_loss_pct": 0.03,
            "max_trades_per_day": 6
        },
        "allowed_playbooks": [
            "jieli",
            "erjin3"
        ],
        "forbidden": [],
        "style": "只做连板梯队",
        "horizon": "1d",
        "source": "preset",
        "status": "active"
    },
    {
        "name": "低吸潜伏",
        "mandate": {
            "max_gross_pct": 0.8,
            "max_position_pct": 0.2,
            "max_daily_loss_pct": 0.04,
            "max_trades_per_day": 10
        },
        "allowed_playbooks": [
            "shouyin",
            "low_absorb",
            "ma5_pullback"
        ],
        "forbidden": [],
        "style": "左侧低吸，耐心持仓",
        "horizon": "5d",
        "source": "preset",
        "status": "active"
    },
    {
        "name": "趋势跟随",
        "mandate": {
            "max_gross_pct": 1.0,
            "max_position_pct": 0.25,
            "max_daily_loss_pct": 0.05,
            "max_trades_per_day": 5
        },
        "allowed_playbooks": [
            "trend_follow",
            "sector_rotate"
        ],
        "forbidden": [],
        "style": "趋势不破不走",
        "horizon": "20d",
        "source": "preset",
        "status": "active"
    }
]


def upgrade() -> None:
    op.create_table(
        "playbook",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column(
            "template",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("agent_id", sa.BigInteger(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'active'")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("key", name="uq_playbook_key"),
    )
    op.create_index("ix_playbook_status_source", "playbook", ["status", "source"])

    op.create_table(
        "role",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("mandate", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "allowed_playbooks",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "forbidden",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("style", sa.Text(), nullable=True),
        sa.Column("horizon", sa.Text(), nullable=True),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("agent_id", sa.BigInteger(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'active'")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("name", name="uq_role_name"),
    )
    op.create_index("ix_role_status_source", "role", ["status", "source"])
    op.create_index("ix_role_agent", "role", ["agent_id"])

    # 种子来自本文件顶部的冻结快照，不 import 运行时的 `seed.py`（见文件头说明）。
    for item in PRESET_PLAYBOOKS_SNAPSHOT:
        op.execute(
            PLAYBOOK_SEED_SQL.bindparams(
                **{**item, "template": json.dumps(item["template"], ensure_ascii=False)}
            )
        )
    for item in PRESET_ROLES_SNAPSHOT:
        op.execute(
            ROLE_SEED_SQL.bindparams(
                **{
                    **item,
                    "mandate": json.dumps(item["mandate"], ensure_ascii=False),
                    "allowed_playbooks": json.dumps(item["allowed_playbooks"], ensure_ascii=False),
                    "forbidden": json.dumps(item["forbidden"], ensure_ascii=False),
                }
            )
        )


def downgrade() -> None:
    op.drop_index("ix_role_agent", table_name="role")
    op.drop_index("ix_role_status_source", table_name="role")
    op.drop_table("role")
    op.drop_index("ix_playbook_status_source", table_name="playbook")
    op.drop_table("playbook")
