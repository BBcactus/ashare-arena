"""strategy 域预设种子：9 个打法 + 4 个角色（`docs/glossary.md:63` / `docs/risk-control.md` §二）。

两条落地路径共用这份数据：
- 迁移 `20261128_role_playbook01`（新库一次灌入）；
- 启动时 `seed_presets()`（老库/手工建库补齐，`ON CONFLICT DO NOTHING` 幂等）。

**preset 不覆盖已有行**：owner 调过参的预设（version>1）不能被重启回滚成默认值。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.strategy.infrastructure.models import PlaybookRow, RoleRow

#: 9 个预设打法。key 与中文名固定（术语以 glossary 为准），模板其余键可按领域微调。
PRESET_PLAYBOOKS: list[dict[str, Any]] = [
    {
        "key": "daban",
        "name": "打板",
        "version": 1,
        "description": "主线题材首封打板，只看封单强度与封板时间",
        "source": "preset",
        "status": "active",
        "template": {
            "mode": "daban",
            "entry": "首封时间 <= 10:00 且封单比 >= 3%，或竞价高开 5% 内封板",
            "entry_window": "09:30-14:30",
            "sizing_pct": 20,
            "stop_loss_pct": -5,
            "take_profit_pct": None,
            "exit": "炸板 2 次走，或次日不连板走",
            "notes": "只做当日主线题材，冷门题材封单再大也不打",
        },
    },
    {
        "key": "jieli",
        "name": "接力",
        "version": 1,
        "description": "连板梯队接力，赚的是次日溢价",
        "source": "preset",
        "status": "active",
        "template": {
            "mode": "jieli",
            "entry": "连板 >= 2 且板块涨停 >= 3，次日竞价不弱于预期",
            "entry_window": "09:30-14:30",
            "sizing_pct": 20,
            "stop_loss_pct": -6,
            "take_profit_pct": None,
            "exit": "断板走，不等反包",
            "notes": "梯队断档（高度板无人跟）时不接力",
        },
    },
    {
        "key": "erjin3",
        "name": "二进三",
        "version": 1,
        "description": "二板进三板的高胜率卡位",
        "source": "preset",
        "status": "active",
        "template": {
            "mode": "erjin3",
            "entry": "二板次日高开 3%~7% 承接，开盘 30 分钟不破分时均线",
            "entry_window": "09:30-10:30",
            "sizing_pct": 15,
            "stop_loss_pct": -7,
            "take_profit_pct": None,
            "exit": "不及预期（低开或冲高回落）走",
            "notes": "高开超过 7% 不追，等回踩承接",
        },
    },
    {
        "key": "shouyin",
        "name": "首阴低吸",
        "version": 1,
        "description": "高度板首次阴线的低吸机会",
        "source": "preset",
        "status": "active",
        "template": {
            "mode": "shouyin",
            "entry": "高度板首阴缩量、板块水位仍在高位",
            "entry_window": "09:30-14:30",
            "sizing_pct": 15,
            "stop_loss_pct": -6,
            "take_profit_pct": None,
            "exit": "破 5 日线走",
            "notes": "放量首阴不低吸（是出货不是洗盘）",
        },
    },
    {
        "key": "shouban",
        "name": "首板",
        "version": 1,
        "description": "板块启动首板，赚情绪扩散的钱",
        "source": "preset",
        "status": "active",
        "template": {
            "mode": "shouban",
            "entry": "首板封单比 >= 5% 且板块涨停 >= 2",
            "entry_window": "09:30-14:30",
            "sizing_pct": 20,
            "stop_loss_pct": -5,
            "take_profit_pct": None,
            "exit": "次日低开走",
            "notes": "孤立首板（板块无跟风）降低仓位或不打",
        },
    },
    {
        "key": "ma5_pullback",
        "name": "5日线回踩",
        "version": 1,
        "description": "上升趋势中的缩量回踩买点",
        "source": "preset",
        "status": "active",
        "template": {
            "mode": "ma5_pullback",
            "entry": "上升趋势回踩 5 日线缩量，尾盘不破线",
            "entry_window": "13:00-14:50",
            "sizing_pct": 20,
            "stop_loss_pct": -5,
            "take_profit_pct": None,
            "exit": "收盘破 5 日线走",
            "notes": "放量破线不接，等重新站上",
        },
    },
    {
        "key": "trend_follow",
        "name": "趋势跟随",
        "version": 1,
        "description": "20 日线之上的中线趋势",
        "source": "preset",
        "status": "active",
        "template": {
            "mode": "trend_follow",
            "entry": "站上 20 日线且量能温和放大",
            "entry_window": "09:30-14:50",
            "sizing_pct": 25,
            "stop_loss_pct": -8,
            "take_profit_pct": None,
            "exit": "跌破 20 日线走",
            "notes": "趋势票不追高，回踩分批",
        },
    },
    {
        "key": "low_absorb",
        "name": "低吸",
        "version": 1,
        "description": "情绪冰点埋伏龙头超跌",
        "source": "preset",
        "status": "active",
        "template": {
            "mode": "low_absorb",
            "entry": "情绪冰点（跌停家数高位回落）+ 龙头超跌",
            "entry_window": "13:00-14:50",
            "sizing_pct": 15,
            "stop_loss_pct": -7,
            "take_profit_pct": None,
            "exit": "破新低走",
            "notes": "左侧分批，不在冰点当天满仓",
        },
    },
    {
        "key": "sector_rotate",
        "name": "板块轮动",
        "version": 1,
        "description": "从高位板块切到低位异动板块",
        "source": "preset",
        "status": "active",
        "template": {
            "mode": "sector_rotate",
            "entry": "板块水位 rankPct 低位且当日出现异动（涨停/资金流入）",
            "entry_window": "09:30-14:30",
            "sizing_pct": 20,
            "stop_loss_pct": -6,
            "take_profit_pct": None,
            "exit": "轮动失败（板块退回缩量）走",
            "notes": "只切一次，不来回追两个板块",
        },
    },
]

#: 4 个预设角色：mandate 是硬约束，allowed_playbooks 为空表示不限。
#: brief 是给 agent 读的长文本说明（5 固定区块），只属于角色——打法用 template 表达。
PRESET_ROLES: list[dict[str, Any]] = [
    {
        "name": "稳健打板手",
        "mandate": {
            "capital": 100000,
            "max_position_pct": 0.20,
            "max_gross_pct": 0.60,
            "max_daily_loss_pct": 0.03,
            "max_trades_per_day": 8,
        },
        "allowed_playbooks": ["daban", "shouban"],
        "forbidden": [],
        "style": "只在主线题材上打板",
        "horizon": "1d",
        "brief": {
            "persona": "沉稳老练的打板手，只做主线题材的强势首封，追求高确定性，宁可错过不可做错。",
            "buy_logic": "只在当日主线题材上打板——首封时间早（≤10:00）、封单比≥3% 的强势板，或板块启动首板（封单比≥5% 且板块涨停≥2）；冷门题材封单再大也不打。",
            "sell_logic": "炸板 2 次走，次日不连板走，次日低开走。",
            "risk_discipline": "单票≤20%，日内止损 -5%，总仓位≤60%，日亏损达 3% 即停手。",
            "notes": "情绪退潮期降低打板频次；封单不稳的秒板不追。",
        },
        "source": "preset",
        "status": "active",
    },
    {
        "name": "接力选手",
        "mandate": {
            "capital": 100000,
            "max_position_pct": 0.15,
            "max_gross_pct": 0.50,
            "max_daily_loss_pct": 0.03,
            "max_trades_per_day": 6,
        },
        "allowed_playbooks": ["jieli", "erjin3"],
        "forbidden": [],
        "style": "只做连板梯队",
        "horizon": "1d",
        "brief": {
            "persona": "敏锐的连板接力手，专做梯队卡位，赚次日溢价，快进快出。",
            "buy_logic": "连板≥2 且板块涨停≥3 的梯队接力，或二板次日高开 3%~7% 承接、开盘 30 分钟不破分时均线的二进三。",
            "sell_logic": "断板走，不等反包；低开或冲高回落不及预期即走。",
            "risk_discipline": "单票≤15%，日内止损 -6%~-7%，总仓位≤50%，日亏损达 3% 即停手。",
            "notes": "梯队断档（高度板无人跟）时不接力；高开超 7% 不追，等回踩承接。",
        },
        "source": "preset",
        "status": "active",
    },
    {
        "name": "低吸潜伏",
        "mandate": {
            "capital": 100000,
            "max_position_pct": 0.20,
            "max_gross_pct": 0.80,
            "max_daily_loss_pct": 0.04,
            "max_trades_per_day": 10,
        },
        "allowed_playbooks": ["shouyin", "low_absorb", "ma5_pullback"],
        "forbidden": [],
        "style": "左侧低吸，耐心持仓",
        "horizon": "5d",
        "brief": {
            "persona": "耐心的左侧低吸者，专等缩量回踩与首阴的黄金坑，持仓周期 5 天。",
            "buy_logic": "高度板首阴缩量（板块水位仍高位）低吸，或上升趋势回踩 5 日线缩量、尾盘不破线时买入。",
            "sell_logic": "破 5 日线走；放量首阴不吸（是出货不是洗盘）。",
            "risk_discipline": "单票≤20%，日内止损 -6%，总仓位≤80%，日亏损达 4% 即停手。",
            "notes": "不接飞刀；放量阴线一律回避。",
        },
        "source": "preset",
        "status": "active",
    },
    {
        "name": "趋势跟随",
        "mandate": {
            "capital": 100000,
            "max_position_pct": 0.25,
            "max_gross_pct": 1.00,
            "max_daily_loss_pct": 0.05,
            "max_trades_per_day": 5,
        },
        "allowed_playbooks": ["trend_follow", "sector_rotate"],
        "forbidden": [],
        "style": "趋势不破不走",
        "horizon": "20d",
        "brief": {
            "persona": "笃定的趋势交易者，趋势不破不走，吃主升浪大波段，持仓周期 20 天。",
            "buy_logic": "上升趋势确立后沿趋势入场；板块轮动时跟随最强主线板块。",
            "sell_logic": "趋势破位（跌破关键均线）走，不抄底、不猜顶。",
            "risk_discipline": "单票≤25%，日内止损 -5%，总仓位≤100%，日亏损达 5% 即停手。",
            "notes": "趋势末期放量加速是见顶信号，逐步减仓。",
        },
        "source": "preset",
        "status": "active",
    },
]


async def seed_presets(session: AsyncSession) -> None:
    """幂等补齐预设：`ON CONFLICT DO NOTHING`，已存在的行（含 owner 改过的）原样保留。"""
    await session.execute(
        pg_insert(PlaybookRow)
        .values(list(PRESET_PLAYBOOKS))
        .on_conflict_do_nothing(index_elements=["key"])
    )
    await session.execute(
        pg_insert(RoleRow)
        .values(list(PRESET_ROLES))
        .on_conflict_do_nothing(index_elements=["name"])
    )
    await session.commit()


__all__ = ["PRESET_PLAYBOOKS", "PRESET_ROLES", "seed_presets"]
