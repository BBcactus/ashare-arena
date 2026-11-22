"""预设角色加 tags 并扩充到 20 个（11 游资 + 5 基金经理风格）

owner 要求把章盟主、陈小群、作手新一等游资与部分基金经理的公开交易风格做成预设角色，
并给每个角色打标签（tags），预设角色凑够 20 个（原有 4 个 + 新增 16 个）。

**两类角色的映射口径**：9 个 playbook 全是 A 股短线游资打法（打板/接力/二进三/首阴/
首板/5 日线/趋势/低吸/板块轮动），游资角色直接对应现有打法；基金经理本质是长线价值/
成长投资，与短线打法不同源，这里**近似映射**到 `trend_follow` + `sector_rotate` 两个最
接近的中线打法，靠长 horizon（60d）与低频、高容错 mandate 表达风格。**这是风格近似，
不是真实持仓/业绩复刻。**

三件事在本迁移里做：
1. `role.tags` 加列（JSONB，默认空数组）；
2. 按 `name` 回填 4 个已有预设的 tags，**只填空数组行**，不覆盖 owner 改过的内容；
3. 插入 16 个新预设角色（`ON CONFLICT (name) DO NOTHING`，幂等；老库若有同名手工角色
   保留原样）。

数据与 `app/strategy/infrastructure/seed.py` 的 `PRESET_ROLES` 逐字一致（由
`tests/test_strategy_seed.py` 守卫，改一边必须改另一边）。

JSONB 在 offline（`alembic upgrade --sql`）下没有 literal renderer，固定用 text +
`CAST(:x AS jsonb)`，在线/离线都能跑。downgrade 只 drop 列、**不删**新插入的 16 个角色，
避免误删 owner 事后复用的角色。

Revision ID: 20261130_preset_roles_16
Revises: 20261130_brief_fix
Create Date: 2026-11-22 19:36:00.000000

"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261130_preset_roles_16"
down_revision: str | None = "20261130_brief_fix"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: 4 个已有预设角色的 tags，与 `app/strategy/infrastructure/seed.py` 同源。
PRESET_ROLE_TAGS: dict[str, list[str]] = {
    "稳健打板手": ["游资", "打板", "龙头", "短线"],
    "接力选手": ["游资", "接力", "短线"],
    "低吸潜伏": ["游资", "低吸", "波段", "中线"],
    "趋势跟随": ["趋势", "波段", "中线"],
}

#: 16 个新预设角色（11 游资 + 5 基金经理风格），与 `PRESET_ROLES` 逐字一致。
PRESET_NEW_ROLES: list[dict[str, Any]] = [
    {
        "name": "章盟主",
        "mandate": {
            "capital": 100000,
            "max_position_pct": 0.3,
            "max_gross_pct": 1.0,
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
            "capital": 100000,
            "max_position_pct": 0.2,
            "max_gross_pct": 0.8,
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
            "capital": 100000,
            "max_position_pct": 0.2,
            "max_gross_pct": 0.8,
            "max_daily_loss_pct": 0.04,
            "max_trades_per_day": 6,
        },
        "allowed_playbooks": ["daban", "low_absorb", "shouyin"],
        "forbidden": [],
        "style": "龙头打板+情绪冰点低吸",
        "horizon": "1d",
        "brief": {
            "persona": "龙头战法践行者，打板与低吸两手都硬，擅长在情绪冰点埋伏龙头超跌。",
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
            "capital": 100000,
            "max_position_pct": 0.25,
            "max_gross_pct": 1.0,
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
            "capital": 100000,
            "max_position_pct": 0.2,
            "max_gross_pct": 0.8,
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
            "capital": 100000,
            "max_position_pct": 0.25,
            "max_gross_pct": 0.9,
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
            "capital": 100000,
            "max_position_pct": 0.2,
            "max_gross_pct": 0.7,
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
            "capital": 100000,
            "max_position_pct": 0.15,
            "max_gross_pct": 0.6,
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
            "capital": 100000,
            "max_position_pct": 0.2,
            "max_gross_pct": 0.8,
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
            "capital": 100000,
            "max_position_pct": 0.2,
            "max_gross_pct": 0.8,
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
            "capital": 100000,
            "max_position_pct": 0.2,
            "max_gross_pct": 0.8,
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
    {
        "name": "张坤",
        "mandate": {
            "capital": 100000,
            "max_position_pct": 0.15,
            "max_gross_pct": 0.95,
            "max_daily_loss_pct": 0.08,
            "max_trades_per_day": 1,
        },
        "allowed_playbooks": ["trend_follow", "sector_rotate"],
        "forbidden": [
            "daban",
            "jieli",
            "erjin3",
            "shouyin",
            "shouban",
            "low_absorb",
            "ma5_pullback",
        ],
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
            "capital": 100000,
            "max_position_pct": 0.12,
            "max_gross_pct": 0.95,
            "max_daily_loss_pct": 0.08,
            "max_trades_per_day": 2,
        },
        "allowed_playbooks": ["trend_follow", "sector_rotate"],
        "forbidden": [
            "daban",
            "jieli",
            "erjin3",
            "shouyin",
            "shouban",
            "low_absorb",
            "ma5_pullback",
        ],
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
            "capital": 100000,
            "max_position_pct": 0.12,
            "max_gross_pct": 0.95,
            "max_daily_loss_pct": 0.08,
            "max_trades_per_day": 2,
        },
        "allowed_playbooks": ["trend_follow", "sector_rotate"],
        "forbidden": [
            "daban",
            "jieli",
            "erjin3",
            "shouyin",
            "shouban",
            "low_absorb",
            "ma5_pullback",
        ],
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
            "capital": 100000,
            "max_position_pct": 0.1,
            "max_gross_pct": 0.9,
            "max_daily_loss_pct": 0.08,
            "max_trades_per_day": 2,
        },
        "allowed_playbooks": ["trend_follow", "sector_rotate"],
        "forbidden": [
            "daban",
            "jieli",
            "erjin3",
            "shouyin",
            "shouban",
            "low_absorb",
            "ma5_pullback",
        ],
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
            "capital": 100000,
            "max_position_pct": 0.1,
            "max_gross_pct": 0.9,
            "max_daily_loss_pct": 0.08,
            "max_trades_per_day": 2,
        },
        "allowed_playbooks": ["trend_follow", "sector_rotate"],
        "forbidden": [
            "daban",
            "jieli",
            "erjin3",
            "shouyin",
            "shouban",
            "low_absorb",
            "ma5_pullback",
        ],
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
]

#: 只填空数组行：owner 已写过 tags 的原样保留。
_BACKFILL_TAGS_SQL = sa.text(
    "UPDATE \"role\" SET tags = CAST(:tags AS jsonb) WHERE name = :name AND tags = '[]'::jsonb"
)

_INSERT_ROLE_SQL = sa.text(
    'INSERT INTO "role" '
    "(name, mandate, allowed_playbooks, forbidden, style, horizon, brief, tags, source, status) "
    "VALUES (:name, CAST(:mandate AS jsonb), CAST(:allowed_playbooks AS jsonb), "
    "CAST(:forbidden AS jsonb), :style, :horizon, CAST(:brief AS jsonb), "
    "CAST(:tags AS jsonb), :source, :status) "
    "ON CONFLICT (name) DO NOTHING"
)


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _role_bind(role: dict[str, Any]) -> dict[str, str]:
    """JSONB 列转 JSON 文本走 CAST；纯 TEXT 列直接给字符串。"""
    return {
        "name": role["name"],
        "mandate": _dumps(role["mandate"]),
        "allowed_playbooks": _dumps(role["allowed_playbooks"]),
        "forbidden": _dumps(role["forbidden"]),
        "style": role["style"],
        "horizon": role["horizon"],
        "brief": _dumps(role["brief"]),
        "tags": _dumps(role["tags"]),
        "source": role["source"],
        "status": role["status"],
    }


def upgrade() -> None:
    op.add_column(
        "role",
        sa.Column(
            "tags",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    for name, tags in PRESET_ROLE_TAGS.items():
        op.execute(_BACKFILL_TAGS_SQL.bindparams(name=name, tags=_dumps(tags)))
    for role in PRESET_NEW_ROLES:
        op.execute(_INSERT_ROLE_SQL.bindparams(**_role_bind(role)))


def downgrade() -> None:
    # 只 drop 列，不删新插入的 16 个角色：老库上它们可能已被 owner 复用/改名，
    # 启动期 `seed_presets()` 是 ON CONFLICT DO NOTHING，留着无害。
    op.drop_column("role", "tags")
