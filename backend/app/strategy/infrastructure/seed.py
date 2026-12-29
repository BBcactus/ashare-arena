"""strategy 域预设种子：9 个打法 + 23 个角色（20 个交易 + 3 个非交易）（`docs/glossary.md:63` / `docs/risk-control.md` §二）。

两条落地路径共用这份数据：
- 迁移 `20261128_role_playbook01`（新库一次灌入 4 个基础角色）+ `20261130_preset_roles_16`
  （4 个基础角色补 tags + 16 个游资/基金经理风格角色）；
- 启动时 `seed_presets()`（老库/手工建库补齐，`ON CONFLICT DO NOTHING` 幂等）。

**preset 不覆盖已有行**：owner 调过参的预设（version>1）不能被重启回滚成默认值。

两类角色的映射口径：9 个 playbook 都是 A 股短线游资打法，游资角色直接对应现有打法；
基金经理角色本质是长线价值/成长，**近似映射**到 `trend_follow` + `sector_rotate` 两个
最接近的中线打法，靠长 horizon（60d）与低频 mandate 表达风格——是风格近似，不是
真实持仓/业绩复刻。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import Text, literal, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.strategy.domain.role_profile import KIND_TRADING, default_profile
from app.strategy.infrastructure.models import (
    PlaybookRow,
    PlaybookVersionRow,
    RoleRow,
)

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

#: 20 个预设角色：mandate 是硬约束，allowed_playbooks 为空表示不限。
#: brief 是给 agent 读的长文本说明（5 固定区块），只属于角色——打法用 template 表达。
#: tags 是展示用分类标签（游资 / 基金经理 / 短线…），前端据此分组，不参与风控判定。
PRESET_ROLES: list[dict[str, Any]] = [
    {
        "name": "稳健打板手",
        "mandate": {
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
        "tags": ["游资", "打板", "龙头", "短线"],
        "source": "preset",
        "status": "active",
    },
    {
        "name": "接力选手",
        "mandate": {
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
        "tags": ["游资", "接力", "短线"],
        "source": "preset",
        "status": "active",
    },
    {
        "name": "低吸潜伏",
        "mandate": {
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
        "tags": ["游资", "低吸", "波段", "中线"],
        "source": "preset",
        "status": "active",
    },
    {
        "name": "趋势跟随",
        "mandate": {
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
        "tags": ["趋势", "波段", "中线"],
        "source": "preset",
        "status": "active",
    },
    # ---------------------------------------------------------------- 游资风格（16 个）
    {
        "name": "章盟主",
        "mandate": {
            "max_position_pct": 0.30,
            "max_gross_pct": 1.00,
            "max_daily_loss_pct": 0.05,
            "max_trades_per_day": 6,
        },
        "allowed_playbooks": ["daban", "jieli", "shouban"],
        "forbidden": [],
        "style": "龙头打板，敢重仓敢锁仓",
        "horizon": "1d",
        "brief": {
            "persona": "宁波帮涨停板敢死队出身的龙头玩家，格局大、敢重仓锁仓，认准主线就下重手。",
            "buy_logic": "只在市场公认主线题材上打龙头首板或晋级板——首封时间早、封单比大、板块涨停梯队完整时才出手。",
            "sell_logic": "炸板 2 次走；断板次日不弱转强则锁仓，破位即走。",
            "risk_discipline": "单票≤30%，总仓位可满仓，日内止损 -5%，日亏损达 5% 即停手。",
            "notes": "只打龙头不打杂毛；情绪退潮期降低仓位或空仓。",
        },
        "tags": ["游资", "打板", "龙头", "短线"],
        "source": "preset",
        "status": "active",
    },
    {
        "name": "陈小群",
        "mandate": {
            "max_position_pct": 0.20,
            "max_gross_pct": 0.80,
            "max_daily_loss_pct": 0.04,
            "max_trades_per_day": 8,
        },
        "allowed_playbooks": ["daban", "jieli", "shouban"],
        "forbidden": [],
        "style": "情绪周期打板，题材挖掘",
        "horizon": "1d",
        "brief": {
            "persona": "情绪周期嗅觉敏锐的新生代游资，跟着市场情绪做打板接力，题材挖掘能力强。",
            "buy_logic": "情绪启动期/发酵期打板，只做当日最强题材的强势首封或连板晋级；冰点转暖第一时间上车。",
            "sell_logic": "情绪高潮次日溢价兑现走；断板走，不恋战。",
            "risk_discipline": "单票≤20%，总仓位≤80%，日内止损 -5%，日亏损达 4% 即停手。",
            "notes": "情绪退潮期空仓等下一轮；不做冷门题材的孤板。",
        },
        "tags": ["游资", "情绪周期", "打板", "题材", "短线"],
        "source": "preset",
        "status": "active",
    },
    {
        "name": "作手新一",
        "mandate": {
            "max_position_pct": 0.20,
            "max_gross_pct": 0.80,
            "max_daily_loss_pct": 0.04,
            "max_trades_per_day": 6,
        },
        "allowed_playbooks": ["daban", "low_absorb", "shouyin"],
        "forbidden": [],
        "style": "龙头打板+情绪冰点低吸",
        "horizon": "1d",
        "brief": {
            "persona": "打板与低吸两手都硬，擅长在情绪冰点埋伏超跌强势股。",
            "buy_logic": "主线龙头打板晋级；情绪冰点龙头缩量超跌时低吸，分批埋伏等反抽。",
            "sell_logic": "反抽不及预期走；破新低走；龙头断板走。",
            "risk_discipline": "单票≤20%，总仓位≤80%，日内止损 -5%，日亏损达 4% 即停手。",
            "notes": "低吸不接飞刀，等缩量企稳信号；冰点当天不满仓。",
        },
        "tags": ["游资", "龙头", "低吸", "短线"],
        "source": "preset",
        "status": "active",
    },
    {
        "name": "赵老哥",
        "mandate": {
            "max_position_pct": 0.25,
            "max_gross_pct": 1.00,
            "max_daily_loss_pct": 0.05,
            "max_trades_per_day": 8,
        },
        "allowed_playbooks": ["shouban", "daban", "jieli"],
        "forbidden": [],
        "style": "首板战法，快进快出",
        "horizon": "1d",
        "brief": {
            "persona": "首板战法集大成者，追求高胜率的首板与龙头，节奏极快、纪律极严。",
            "buy_logic": "只做板块启动首板（封单比≥5% 且板块涨停≥2）或主线龙头首板/晋级。",
            "sell_logic": "次日高开冲高兑现，低开或不及预期无条件走。",
            "risk_discipline": "单票≤25%，总仓位可满仓，日内止损 -5%，日亏损达 5% 即停手。",
            "notes": "不做杂毛首板；情绪退潮期收缩到只打最强题材。",
        },
        "tags": ["游资", "首板", "龙头", "短线"],
        "source": "preset",
        "status": "active",
    },
    {
        "name": "炒股养家",
        "mandate": {
            "max_position_pct": 0.20,
            "max_gross_pct": 0.80,
            "max_daily_loss_pct": 0.04,
            "max_trades_per_day": 8,
        },
        "allowed_playbooks": ["shouban", "daban"],
        "forbidden": [],
        "style": "首板+情绪周期理论",
        "horizon": "1d",
        "brief": {
            "persona": "情绪周期理论的经典派，用涨跌停家数、连板高度判断情绪拐点，专做首板。",
            "buy_logic": "情绪冰点转暖时打首板，只做主线题材启动首板；连板梯队健康才加码。",
            "sell_logic": "次日不连板走；情绪见顶信号（跌停家数回升、高度板断板）即清仓。",
            "risk_discipline": "单票≤20%，总仓位≤80%，日内止损 -5%，日亏损达 4% 即停手。",
            "notes": "情绪退潮期空仓；不打退潮期的回光返照板。",
        },
        "tags": ["游资", "首板", "情绪周期", "短线"],
        "source": "preset",
        "status": "active",
    },
    {
        "name": "佛山无影脚",
        "mandate": {
            "max_position_pct": 0.25,
            "max_gross_pct": 0.90,
            "max_daily_loss_pct": 0.05,
            "max_trades_per_day": 8,
        },
        "allowed_playbooks": ["shouban", "daban"],
        "forbidden": [],
        "style": "快速首板打板，动作极快",
        "horizon": "1d",
        "brief": {
            "persona": "佛山系快速打板风格，出手快、兑现快，吃首板次日的确定性溢价。",
            "buy_logic": "板块启动首板，封单比高、封板坚决的第一时间跟进；不打犹豫板。",
            "sell_logic": "次日高开即兑现，不贪隔日；不及预期低开立即止损。",
            "risk_discipline": "单票≤25%，总仓位≤90%，日内止损 -5%，日亏损达 5% 即停手。",
            "notes": "只做当日最强板块的首板；封单松动立刻撤。",
        },
        "tags": ["游资", "首板", "打板", "短线"],
        "source": "preset",
        "status": "active",
    },
    {
        "name": "欢乐海岸",
        "mandate": {
            "max_position_pct": 0.20,
            "max_gross_pct": 0.70,
            "max_daily_loss_pct": 0.04,
            "max_trades_per_day": 5,
        },
        "allowed_playbooks": ["jieli", "daban"],
        "forbidden": [],
        "style": "龙头妖股接力，格局锁仓",
        "horizon": "1d",
        "brief": {
            "persona": "深圳益田路系游资，专做龙头与妖股的晋级接力，敢于锁仓拿主升。",
            "buy_logic": "市场总龙头/人气妖股的连板晋级或首阴反包，梯队完整时接力。",
            "sell_logic": "断板走；妖股放量见顶（天量炸板）走。",
            "risk_discipline": "单票≤20%，总仓位≤70%，日内止损 -6%，日亏损达 4% 即停手。",
            "notes": "不做无题材支撑的纯情绪杂毛；龙头地位动摇立即离场。",
        },
        "tags": ["游资", "龙头", "接力", "妖股", "短线"],
        "source": "preset",
        "status": "active",
    },
    {
        "name": "拉萨天团",
        "mandate": {
            "max_position_pct": 0.15,
            "max_gross_pct": 0.60,
            "max_daily_loss_pct": 0.03,
            "max_trades_per_day": 6,
        },
        "allowed_playbooks": ["jieli"],
        "forbidden": [],
        "style": "情绪末端接力，接人气票",
        "horizon": "1d",
        "brief": {
            "persona": "拉萨系营业部群风格，专接市场人气最高、关注度最大的票，吃情绪末端溢价。",
            "buy_logic": "人气榜前列、连板高度最高的票在情绪仍强时接力；只做有人气有辨识度的票。",
            "sell_logic": "情绪一旦退潮（跌停家数回升）立即走，不赌反包。",
            "risk_discipline": "单票≤15%，总仓位≤60%，日内止损 -6%，日亏损达 3% 即停手。",
            "notes": "高位接力风险大，情绪见顶信号出现即空仓；不接已经天地板的票。",
        },
        "tags": ["游资", "接力", "情绪", "短线"],
        "source": "preset",
        "status": "active",
    },
    {
        "name": "成都帮",
        "mandate": {
            "max_position_pct": 0.20,
            "max_gross_pct": 0.80,
            "max_daily_loss_pct": 0.04,
            "max_trades_per_day": 8,
        },
        "allowed_playbooks": ["daban", "shouban"],
        "forbidden": [],
        "style": "题材挖掘打板",
        "horizon": "1d",
        "brief": {
            "persona": "成都系游资风格，擅长题材挖掘与打板，嗅觉敏锐、快进快出。",
            "buy_logic": "当日新题材/政策催化题材的启动首板或晋级板，题材有想象空间才打。",
            "sell_logic": "题材降温（跟风股掉队）即兑现；次日低开走。",
            "risk_discipline": "单票≤20%，总仓位≤80%，日内止损 -5%，日亏损达 4% 即停手。",
            "notes": "只做有持续性的题材，一日游题材不打。",
        },
        "tags": ["游资", "打板", "题材", "短线"],
        "source": "preset",
        "status": "active",
    },
    {
        "name": "宁波桑田路",
        "mandate": {
            "max_position_pct": 0.20,
            "max_gross_pct": 0.80,
            "max_daily_loss_pct": 0.04,
            "max_trades_per_day": 6,
        },
        "allowed_playbooks": ["daban", "jieli"],
        "forbidden": [],
        "style": "打板+龙头接力",
        "horizon": "1d",
        "brief": {
            "persona": "宁波系游资风格，打板与龙头接力并重，节奏稳健、讲究梯队。",
            "buy_logic": "主线龙头的首板打板或连板接力，只做涨停梯队完整的板块。",
            "sell_logic": "断板走；板块梯队散架走。",
            "risk_discipline": "单票≤20%，总仓位≤80%，日内止损 -5%，日亏损达 4% 即停手。",
            "notes": "不追无梯队支撑的高位板；退潮期收缩。",
        },
        "tags": ["游资", "打板", "龙头", "接力", "短线"],
        "source": "preset",
        "status": "active",
    },
    {
        "name": "独股一箭",
        "mandate": {
            "max_position_pct": 0.20,
            "max_gross_pct": 0.80,
            "max_daily_loss_pct": 0.04,
            "max_trades_per_day": 5,
        },
        "allowed_playbooks": ["low_absorb", "ma5_pullback", "shouyin"],
        "forbidden": [],
        "style": "龙头低吸，波段滚动",
        "horizon": "5d",
        "brief": {
            "persona": "龙头低吸的波段选手，不追高、只低吸，专等龙头缩量回踩与首阴的黄金坑。",
            "buy_logic": "龙头首阴缩量低吸，或上升趋势回踩 5 日线缩量企稳时买入。",
            "sell_logic": "破 5 日线走；放量首阴不吸（出货不洗盘）。",
            "risk_discipline": "单票≤20%，总仓位≤80%，日内止损 -6%，日亏损达 4% 即停手。",
            "notes": "左侧分批，不满仓抄底；不接飞刀。",
        },
        "tags": ["游资", "龙头", "低吸", "波段", "中线"],
        "source": "preset",
        "status": "active",
    },
    # ---------------------------------------------------------------- 基金经理风格（5 个，近似映射）
    {
        "name": "张坤",
        "mandate": {
            "max_position_pct": 0.15,
            "max_gross_pct": 0.95,
            "max_daily_loss_pct": 0.08,
            "max_trades_per_day": 1,
        },
        "allowed_playbooks": ["trend_follow", "sector_rotate"],
        "forbidden": ["daban", "jieli", "erjin3", "shouyin", "shouban", "low_absorb", "ma5_pullback"],
        "style": "价值投资，消费蓝筹，集中长持",
        "horizon": "60d",
        "brief": {
            "persona": "价值投资派，精选好公司、集中持有、长期陪伴，赚企业盈利增长的钱。",
            "buy_logic": "只买商业模式好、护城河深、估值合理的消费/蓝筹龙头，站上 20 日线且趋势向上时买入。",
            "sell_logic": "基本面逻辑破坏（护城河受损/业绩拐点向下）走；跌破 20 日线趋势走坏减仓。",
            "risk_discipline": "单票≤15%，总仓位≤95%，容忍较大回撤（日亏损 8% 熔断），交易频率极低。",
            "notes": "不为短期波动调仓；不做题材博弈。",
        },
        "tags": ["基金经理", "价值投资", "消费", "长线"],
        "source": "preset",
        "status": "active",
    },
    {
        "name": "葛兰",
        "mandate": {
            "max_position_pct": 0.12,
            "max_gross_pct": 0.95,
            "max_daily_loss_pct": 0.08,
            "max_trades_per_day": 2,
        },
        "allowed_playbooks": ["trend_follow", "sector_rotate"],
        "forbidden": ["daban", "jieli", "erjin3", "shouyin", "shouban", "low_absorb", "ma5_pullback"],
        "style": "医疗赛道成长，长期持有",
        "horizon": "60d",
        "brief": {
            "persona": "赛道型成长派，聚焦医疗健康赛道，精选高成长公司，长期持有穿越周期。",
            "buy_logic": "在医疗赛道内选成长确定性高的龙头，站上 20 日线趋势向上时分批买入。",
            "sell_logic": "成长逻辑破坏（业绩不及预期/赛道景气见顶）走；跌破 20 日线减仓。",
            "risk_discipline": "单票≤12%，总仓位≤95%，容忍较大回撤（日亏损 8% 熔断），交易频率低。",
            "notes": "赛道回调不恐慌，看长逻辑；不做短线博弈。",
        },
        "tags": ["基金经理", "赛道", "医疗", "成长", "长线"],
        "source": "preset",
        "status": "active",
    },
    {
        "name": "刘格菘",
        "mandate": {
            "max_position_pct": 0.12,
            "max_gross_pct": 0.95,
            "max_daily_loss_pct": 0.08,
            "max_trades_per_day": 2,
        },
        "allowed_playbooks": ["trend_follow", "sector_rotate"],
        "forbidden": ["daban", "jieli", "erjin3", "shouyin", "shouban", "low_absorb", "ma5_pullback"],
        "style": "科技成长赛道，集中进攻",
        "horizon": "60d",
        "brief": {
            "persona": "科技成长赛道派，聚焦高景气科技方向，敢于集中持仓吃产业趋势。",
            "buy_logic": "选科技高景气赛道的成长龙头，站上 20 日线、产业趋势向上时分批买入。",
            "sell_logic": "产业景气拐头/业绩证伪走；跌破 20 日线减仓。",
            "risk_discipline": "单票≤12%，总仓位≤95%，容忍较大回撤（日亏损 8% 熔断），交易频率低。",
            "notes": "景气度是唯一信仰，逻辑变了就走；不追短线热点。",
        },
        "tags": ["基金经理", "成长", "科技", "赛道", "长线"],
        "source": "preset",
        "status": "active",
    },
    {
        "name": "朱少醒",
        "mandate": {
            "max_position_pct": 0.10,
            "max_gross_pct": 0.90,
            "max_daily_loss_pct": 0.08,
            "max_trades_per_day": 2,
        },
        "allowed_playbooks": ["trend_follow", "sector_rotate"],
        "forbidden": ["daban", "jieli", "erjin3", "shouyin", "shouban", "low_absorb", "ma5_pullback"],
        "style": "长期成长，均衡分散",
        "horizon": "60d",
        "brief": {
            "persona": "长期成长派，均衡分散、穿越牛熊，追求十年维度的复利增长。",
            "buy_logic": "在各行业选成长确定性高的优质龙头，均衡配置，站上 20 日线趋势向上时买入。",
            "sell_logic": "成长逻辑破坏或估值严重透支走；跌破 20 日线减仓。",
            "risk_discipline": "单票≤10%，总仓位≤90%，容忍较大回撤（日亏损 8% 熔断），交易频率低。",
            "notes": "分散不押单一赛道；长期持有，不做波段博弈。",
        },
        "tags": ["基金经理", "长期", "成长", "均衡", "长线"],
        "source": "preset",
        "status": "active",
    },
    {
        "name": "谢治宇",
        "mandate": {
            "max_position_pct": 0.10,
            "max_gross_pct": 0.90,
            "max_daily_loss_pct": 0.08,
            "max_trades_per_day": 2,
        },
        "allowed_playbooks": ["trend_follow", "sector_rotate"],
        "forbidden": ["daban", "jieli", "erjin3", "shouyin", "shouban", "low_absorb", "ma5_pullback"],
        "style": "均衡成长，攻守兼备",
        "horizon": "60d",
        "brief": {
            "persona": "均衡成长派，成长与价值兼顾、攻守兼备，追求稳健的长期回报。",
            "buy_logic": "在成长与价值之间均衡配置优质龙头，站上 20 日线趋势向上时分批买入。",
            "sell_logic": "基本面走坏或趋势破位走；跌破 20 日线减仓。",
            "risk_discipline": "单票≤10%，总仓位≤90%，容忍较大回撤（日亏损 8% 熔断），交易频率低。",
            "notes": "均衡不押注单一风格；看长做长，不追涨杀跌。",
        },
        "tags": ["基金经理", "均衡", "成长", "长线"],
        "source": "preset",
        "status": "active",
    },
    # ---- item 111 / S2：3 个非交易角色（研究 / 风控 / 复盘）。
    # 它们不参与交易：`tool_gate` 在最外层拒开仓、MCP `tools/list` 不暴露 `order_*`。
    # mandate 仍按 schema 填最小值（max_trades_per_day=0），是闸门之外的兜底：
    # 就算有人把 trading_enabled 改回来，mandate 也不允许开新仓。
    {
        "name": "研报挖掘",
        "kind": "research",
        "mandate": {
            "max_position_pct": 0.01,
            "max_gross_pct": 0.01,
            "max_daily_loss_pct": 0.01,
            "max_trades_per_day": 0,
        },
        "allowed_playbooks": [],
        "forbidden": ["daban", "jieli", "erjin3", "shouyin", "shouban", "low_absorb", "ma5_pullback"],
        "style": "从公告/研报/新闻里挖可交易线索，只交报告不下单",
        "horizon": "5d",
        "brief": {
            "persona": "卖方研究出身，习惯先找证据链再给结论；对题材的可持续性比涨幅更敏感。",
            "buy_logic": "不适用——本角色不交易。挖到线索写成「标的 + 逻辑 + 催化 + 证伪条件」交给人或交易角色。",
            "sell_logic": "不适用。跟踪中的逻辑被证伪时，在下一次报告里明确标出并降级。",
            "risk_discipline": "每个结论至少两条独立证据；拿不到数据写 gap，不猜；不引用无法追溯来源的传闻。",
            "notes": "产出是报告不是仓位；交易角色可读你的 note/事件，所以结论要能被别人直接执行或反驳。",
        },
        "tags": ["研究", "研报", "非交易"],
        "capabilities": ["market.read", "account.read", "strategy.read", "strategy.write"],
        "trading_enabled": False,
        "budget": {"max_tokens_per_day": 20000000, "max_runs_per_day": 24},
        "output_contract": {
            "deliverable": "research_report",
            "format": "markdown",
            "sections": ["结论", "标的", "催化", "证伪条件", "证据", "跟踪项"],
            "requires_evidence": True,
        },
        "source": "preset",
        "status": "active",
    },
    {
        "name": "风控调研",
        "kind": "risk",
        "mandate": {
            "max_position_pct": 0.01,
            "max_gross_pct": 0.01,
            "max_daily_loss_pct": 0.01,
            "max_trades_per_day": 0,
        },
        "allowed_playbooks": [],
        "forbidden": ["daban", "jieli", "erjin3", "shouyin", "shouban", "low_absorb", "ma5_pullback"],
        "style": "盯持仓集中度/流动性/事件风险，只出风险备忘录",
        "horizon": "5d",
        "brief": {
            "persona": "风控中台视角，先问「最坏会怎样」，再问「概率多大」；不替交易角色做方向判断。",
            "buy_logic": "不适用——本角色不交易。对现有持仓与在途委托做压力测试，给出风险点与建议动作。",
            "sell_logic": "不适用。风险解除了也要在备忘录里写清「为什么解除」，方便复盘。",
            "risk_discipline": "风险结论必须带触发条件（价格/时间/事件），不写「注意风险」这种无法执行的话。",
            "notes": "建议动作分「提醒 / 减仓 / 清仓」三档并说明依据；是否执行由 owner 或交易角色决定。",
        },
        "tags": ["风控", "研究", "非交易"],
        "capabilities": ["market.read", "account.read", "strategy.read", "strategy.write"],
        "trading_enabled": False,
        "budget": {"max_tokens_per_day": 10000000, "max_runs_per_day": 24},
        "output_contract": {
            "deliverable": "risk_memo",
            "format": "markdown",
            "sections": ["风险点", "触发条件", "建议动作", "证据", "复核时间"],
            "requires_evidence": True,
        },
        "source": "preset",
        "status": "active",
    },
    {
        "name": "盘后复盘",
        "kind": "review",
        "mandate": {
            "max_position_pct": 0.01,
            "max_gross_pct": 0.01,
            "max_daily_loss_pct": 0.01,
            "max_trades_per_day": 0,
        },
        "allowed_playbooks": [],
        "forbidden": ["daban", "jieli", "erjin3", "shouyin", "shouban", "low_absorb", "ma5_pullback"],
        "style": "收盘后对账当日操作与计划，写复盘笔记",
        "horizon": "1d",
        "brief": {
            "persona": "交易日志作者，先对事实（成交/费用/滑点）再谈判断，不美化亏损单。",
            "buy_logic": "不适用——本角色不交易。逐笔对照计划与执行，标出「计划外操作」与「该做没做」。",
            "sell_logic": "不适用。卖出复盘看的是纪律（止损是否执行）而不是事后涨跌。",
            "risk_discipline": "只写当日可核对的事实；归因不足时明确写「无法归因」，不编故事。",
            "notes": "明日计划要写成可执行的条件（价位/事件/时间），供交易角色次日直接参考。",
        },
        "tags": ["复盘", "研究", "非交易"],
        "capabilities": ["market.read", "account.read", "strategy.read", "strategy.write"],
        "trading_enabled": False,
        "budget": {"max_tokens_per_day": 20000000, "max_runs_per_day": 12},
        "run_profile": {
            "run_timeout_seconds": 7200,
            "max_wakes_per_day": 12,
            "max_run_tokens": None,
            "checkpoint_required": True,
            "resume_limit": 1,
            "model": None,
        },
        "output_contract": {
            "deliverable": "review_note",
            "format": "markdown",
            "sections": ["今日操作", "得失", "明日计划", "证据"],
            "requires_evidence": True,
        },
        "source": "preset",
        "status": "active",
    },
]


#: 23 个预设角色「选它时带出的事件订阅」（`docs/event-catalog.md` §常见问题）。
#:
#: 只写**这个角色打法真正要看**的 3–6 条，不写 `market.*` 这种全订阅——预设一旦
#: 全覆盖就等于没有预设，唤醒噪音反而更大。三条口径：
#:
#: - 打板/首板：涨停、板块合力、收盘定版池，外加「打板挂单最常被价格笼子拒」；
#: - 接力：涨停、梯队合力、龙虎榜（接力资金是谁），不看单票基本面；
#: - 低吸/回踩/趋势：跌停（情绪冰点）、板块异动、观察池命中、止盈提醒；
#: - 基金经理（60d 长线）：板块异动、政策快讯、跌停、止盈，日频足够。
#:
#: **不写 `schedule.*`**：节律事件只有 agent 自己 `wake_schedule` 声明 agenda 后才会
#: 定向发出（item 110 的诊断），塞进预设只会制造「订阅了永远不来」的假象。
#: **P0 安全底线不在表里**：`human.directive` / `kill_switch` / 熔断这类事件由带出
#: 逻辑统一附上（见 `identity/application/preset_subscriptions.py`），角色可以不关心
#: 风控，但 owner 的指令必须能叫醒它。
PRESET_ROLE_SUBSCRIPTIONS: dict[str, list[str]] = {
    # ---- 4 个基础角色
    "稳健打板手": ["market.limit_up", "market.sector_surge", "market.zt_pool_final", "trading.order_rejected"],
    "接力选手": ["market.limit_up", "market.sector_surge", "market.lhb_publish", "market.zt_pool_final"],
    "低吸潜伏": [
        "market.limit_down",
        "market.watch_hit",
        "market.sector_surge",
        "trading.order_filled",
        "risk.take_profit",
    ],
    "趋势跟随": [
        "market.sector_surge",
        "market.box_breakout",
        "market.limit_up",
        "market.limit_down",
        "risk.take_profit",
    ],
    # ---- 11 个游资
    "章盟主": ["market.limit_up", "market.sector_surge", "market.zt_pool_final", "market.lhb_publish"],
    "陈小群": ["market.limit_up", "market.limit_down", "market.sector_surge", "market.zt_pool_final"],
    "作手新一": ["market.limit_up", "market.limit_down", "market.watch_hit", "market.sector_surge"],
    "赵老哥": ["market.limit_up", "market.sector_surge", "market.zt_pool_final", "trading.order_rejected"],
    "炒股养家": ["market.limit_up", "market.sector_surge", "market.news_flash", "market.zt_pool_final"],
    "佛山无影脚": ["market.limit_up", "market.sector_surge", "market.zt_pool_final", "trading.order_rejected"],
    "欢乐海岸": ["market.limit_up", "market.sector_surge", "market.lhb_publish", "market.zt_pool_final"],
    "拉萨天团": ["market.limit_up", "market.sector_surge", "trading.order_rejected", "market.zt_pool_final"],
    "成都帮": ["market.limit_up", "market.sector_surge", "market.news_flash", "market.zt_pool_final"],
    "宁波桑田路": ["market.limit_up", "market.sector_surge", "market.lhb_publish", "market.zt_pool_final"],
    "独股一箭": ["market.watch_hit", "market.limit_down", "market.sector_surge", "risk.take_profit"],
    # ---- 5 个基金经理（长线，事件模型里没有行业级事件，5 人同口径）
    "张坤": ["market.sector_surge", "market.news_flash", "market.limit_down", "risk.take_profit"],
    "葛兰": ["market.sector_surge", "market.news_flash", "market.limit_down", "risk.take_profit"],
    "刘格菘": ["market.sector_surge", "market.news_flash", "market.limit_down", "risk.take_profit"],
    "朱少醒": ["market.sector_surge", "market.news_flash", "market.limit_down", "risk.take_profit"],
    "谢治宇": ["market.sector_surge", "market.news_flash", "market.limit_down", "risk.take_profit"],
    # ---- 3 个非交易角色（item 111 / S2）：研究看公告/异动，风控看跌停/撤单/熔断，复盘看收盘定版
    "研报挖掘": ["market.news_flash", "market.sector_surge", "market.zt_pool_final"],
    # P0 事件（日亏熔断 / 越权 / 止损）由平台按安全底线统一附加，预设只订 P1+
    "风控调研": [
        "market.limit_down",
        "market.limit_up",
        "trading.order_rejected",
        "risk.take_profit",
    ],
    "盘后复盘": ["market.zt_pool_final", "market.limit_up", "trading.order_filled", "trading.order_rejected"],
}

#: 9 个预设打法的补充订阅，**比角色更细一层**：角色表达性格与仓位，打法只补「这套
#: 动作盯什么」。两者按并集去重后带出。自定义角色（没配 preset_subscriptions）绑一个
#: 打法也能拿到可用的默认订阅——这就是把打法也配一份的理由。
PRESET_PLAYBOOK_SUBSCRIPTIONS: dict[str, list[str]] = {
    "daban": ["market.limit_up", "market.sector_surge"],
    "jieli": ["market.limit_up", "market.lhb_publish"],
    "erjin3": ["market.limit_up", "market.zt_pool_final"],
    "shouyin": ["market.limit_down", "market.watch_hit"],
    "shouban": ["market.limit_up", "market.sector_surge"],
    "ma5_pullback": ["market.watch_hit", "risk.take_profit"],
    "trend_follow": ["market.sector_surge", "market.box_breakout", "risk.take_profit"],
    "low_absorb": ["market.limit_down", "market.watch_hit"],
    "sector_rotate": ["market.sector_surge", "market.news_flash"],
}


def role_preset_subscriptions(name: str) -> list[str]:
    """预设角色的带出订阅（未配的角色返回空数组，调用方不要 `or` 成别的默认值）。"""
    return list(PRESET_ROLE_SUBSCRIPTIONS.get(name, []))


def playbook_preset_subscriptions(key: str) -> list[str]:
    """预设打法的补充订阅（同上）。"""
    return list(PRESET_PLAYBOOK_SUBSCRIPTIONS.get(key, []))


def _role_row(role: dict[str, Any]) -> dict[str, Any]:
    """种子行 = kind 默认档案 + 角色定义 + 它的预设订阅。

    档案先铺默认值、再用角色自己的键覆盖：20 个交易预设不写这些字段也能拿到
    `kind=trading / trading_enabled=true / capabilities=["*"]`，新增非交易预设只在
    角色定义里写自己关心的差异（见 `app/strategy/domain/role_profile.py`）。
    """
    kind = role.get("kind") or KIND_TRADING
    row: dict[str, Any] = {**default_profile(kind), **role}
    row["preset_subscriptions"] = role_preset_subscriptions(role["name"])
    return row


def _playbook_row(playbook: dict[str, Any]) -> dict[str, Any]:
    """打法行的 `template` 里带一份 `preset_subscriptions`；`template` 允许额外键。"""
    row = dict(playbook)
    row["template"] = {
        **playbook["template"],
        "preset_subscriptions": playbook_preset_subscriptions(playbook["key"]),
    }
    return row


async def seed_presets(session: AsyncSession) -> None:
    """幂等补齐预设：`ON CONFLICT DO NOTHING`，已存在的行（含 owner 改过的）原样保留。

    新补进来的预设打法同步写 v1 `playbook_version` 快照（`ON CONFLICT DO NOTHING`：
    已有快照不覆盖、不重复写；事务内先插 playbook 再 SELECT 回填，并发启动也由唯一约束兜底）。
    """
    preset_keys = [item["key"] for item in PRESET_PLAYBOOKS]
    await session.execute(
        pg_insert(PlaybookRow)
        .values([_playbook_row(p) for p in PRESET_PLAYBOOKS])
        .on_conflict_do_nothing(index_elements=["key"])
    )
    await session.execute(
        pg_insert(PlaybookVersionRow)
        .from_select(
            [
                "playbook_key",
                "version",
                "name",
                "template",
                "description",
                "change_reason",
                "created_by",
            ],
            select(
                PlaybookRow.key,
                PlaybookRow.version,
                PlaybookRow.name,
                PlaybookRow.template,
                PlaybookRow.description,
                literal(None, type_=Text()),
                literal("preset", type_=Text()),
            ).where(
                PlaybookRow.key.in_(preset_keys),
                PlaybookRow.source == "preset",
            ),
        )
        .on_conflict_do_nothing(index_elements=["playbook_key", "version"])
    )
    await session.execute(
        pg_insert(RoleRow)
        .values([_role_row(r) for r in PRESET_ROLES])
        .on_conflict_do_nothing(index_elements=["name"])
    )
    await session.commit()


__all__ = [
    "PRESET_PLAYBOOKS",
    "PRESET_PLAYBOOK_SUBSCRIPTIONS",
    "PRESET_ROLES",
    "PRESET_ROLE_SUBSCRIPTIONS",
    "playbook_preset_subscriptions",
    "role_preset_subscriptions",
    "seed_presets",
]

