"""龙头识别打分卡（纯函数，零框架依赖）。

内部研究口径（2026-11 版）。阈值、权重、身份判定顺序
一行行照搬，只做两处工程化适配：

1. **缺失值不当 0**（backend/CLAUDE.md §3）：封单比 / 换手 / 流通市值缺失时该维度记 0 分
   并写理由，不拿 0 去命中「4 分 / 8 分」档位；参考实现用 ``_num(...) or 0`` 会把缺数据
   算成低分档，与项目铁律冲突。
2. **比例字段语义固定**：ashare-arena 全仓 ``*_pct`` / ``*_ratio`` 一律是**小数**
   （0.05 = 5%，见 ``docs/standards/api-contract.md`` §5.1），不再做「<1.5 才当小数」的启发式。
   本打分卡内部沿用研究口径的**百分数**（阈值 8.0 表示 8%），因此在**入口**把入库的
   ratio 用 ``_ratio_to_pct`` ×100、在**出口**把百分数用 ``_pct_to_ratio`` ÷100 存回
   ``candidates.seal_pct`` / ``candidates.turnover``（这两列自 2026-12 迁移起也是 ratio，
   列名带 ``_pct`` 是历史包袱，语义按 §5.1 统一）。

打分=8 维、满分 100，外加资金流附加分（最多 +6）；龙虎榜修正默认关闭
（ashare-arena 的 ``lhb_stock_stat`` 缺 ``net_amt``/``amount``，无法完整复现）。
改口径只改常量 + ``ENGINE_VERSION``，下游表里每行都带版本号，可追溯。

**v5 板块分拆**（2026-11-30，设计见 ``docs/design/concept-sectors.md`` §4 S2）：
「炒股炒的是信息」，板块 22 分拆成**概念 14 + 行业 8**，概念权重更高。
概念阶梯不用绝对家数——当日涨停总数 20～420 波动，绝对阈值会让清淡日全体低分
（11-20 最强概念 7 家 / 11-27 130 家）——改用**占当日最强概念的比例**，阶梯形状不变。
行业沿用绝对家数阶梯（行业只有 ~90 个、家数稳定）。
"""
from __future__ import annotations

from datetime import time
from typing import Any

ENGINE_VERSION = "v5"

# 只给主板打分（60=沪主板，00=深主板）；创业板/科创板/北交所不参与龙头排序。
MAIN_BOARD_PREFIXES: tuple[str, ...] = ("60", "00")
EXCLUDED_PREFIXES: tuple[str, ...] = ("30", "68", "8", "4", "92")

UNIBOARD_BEFORE = time(9, 25, 45)
FLOW_BONUS_MAX = 6.0
LHB_BONUS_ENABLED = False  # 缺 net_amt/amount，默认关；打开前先补数据。
LHB_BONUS_MIN = -8.0
LHB_BONUS_MAX = 10.0

ROLES: tuple[str, ...] = ("真龙", "空间板", "卡位", "跟风", "补涨", "伪龙头", "观察")

# 各维度满分（供 API/前端展示与测试对齐）
DIM_MAX = {
    "concept": 14.0,
    "industry": 8.0,
    "seal": 22.0,  # 20 + 封单额 1 亿以上 +2
    "time": 15.0,
    "height": 15.0,
    "break": 12.0,
    "turnover": 8.0,
    "cap": 8.0,
    "flow": FLOW_BONUS_MAX,
    "lhb": LHB_BONUS_MAX if LHB_BONUS_ENABLED else 0.0,
}

#: 概念阶梯：``(占当日最强概念涨停家数的比例下限, 分数)``，从高到低匹配。
CONCEPT_TIER_RATIO: tuple[tuple[float, float], ...] = (
    (0.90, 14.0),
    (0.70, 11.0),
    (0.50, 8.0),
    (0.30, 5.0),
    (0.12, 2.0),
)

#: 概念分数 → 行业「等效同伙家数」，只给 ``judge_role`` 用。
#: 两套阶梯档位语义一一对应（当日最强 ≈ ≥11 家、次强 ≈ ≥8 家、梯队完整 ≈ ≥5 家），
#: 这样身份判定的阈值（≥5 补涨/真龙/卡位、≥3 跟风）不需要为概念另起一套。
CONCEPT_EQUIV_INDUSTRY: dict[float, int] = {14.0: 11, 11.0: 8, 8.0: 5, 5.0: 3, 2.0: 2, 0.0: 0}

#: 概念板块排除词：动态板块（成分每天重算）+ 宽基/资金风格/非题材标签。
#: 参与共振的只能是「信息」，不能是「成分标签」——否则当日最强概念往往是
#: 「昨日涨停」或「融资融券」，所有票一起满分。
#: **必须覆盖** ``app.marketdata.application.sector_flow_local.DYNAMIC_BOARD_KEYWORDS``
#: （tests/test_analysis_scoring.py 有漂移守卫）。
CONCEPT_EXCLUDE_KEYWORDS: tuple[str, ...] = (
    # —— 动态板块（与 marketdata 的 DYNAMIC_BOARD_KEYWORDS 同步）
    "昨日",
    "连板",
    "涨停",
    "跌停",
    "热股",
    "最近多板",
    "题材股",
    "高换手",
    "炸板",
    "新高",
    "新低",
    "微盘",
    "小盘",
    "中盘",
    "大盘",
    "百元股",
    "低价股",
    "高价股",
    "次新股",
    "ST股",
    "风格",
    "市净率",
    "市盈率",
    "预增",
    "预亏",
    "预盈",
    "扭亏",
    "高送转",
    "股权激励",
    "举牌",
    "回购",
    "解禁",
    "融资融券",
    "转债标的",
    "重仓",
    "抱团",
    "同花顺",
    "风口",
    "破净",
    "增持",
    "指数成份",
    "成份股",
    "反转",
    "趋势",
    "超跌",
    "破发",
    "摘帽",
    "权重",
    "增发价",
    "调研",
    # —— 宽基指数与资金/事件风格（概念板块池里混进来的非题材标签）
    "沪深300",
    "HS300",
    "MSCI",
    "富时",
    "标准普尔",
    "标普",
    "深成500",
    "中证500",
    "中证1000",
    "上证50",
    "上证180",
    "创业板指",
    "科创50",
    "北证50",
    "深证100",
    "深证成指",
    "深股通",
    "沪股通",
    "证金持股",
    "汇金持股",
    "社保重仓",
    "QFII",
    "基金重仓",
    "基金增仓",
    "基金减仓",
    "基金增持",
    "基金减持",
    "风险提示",
    "减持计划",
    "增发预案",
    "定增",
    "员工持股",
    "连续亏损",
    "填权",
)


def is_scoring_concept(board_name: str | None) -> bool:
    """概念板块是否参与主线共振打分：动态板块、宽基/风格标签一律不参与。"""
    name = (board_name or "").strip()
    if not name:
        return False
    return not any(keyword in name for keyword in CONCEPT_EXCLUDE_KEYWORDS)



def _num(value: Any) -> float | None:
    """转 float；None / 空串 / 不可转换 → None（不冒充 0）。"""
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _ratio_to_pct(value: Any) -> float | None:
    """ratio（0.05）→ 百分数（5.0）。采集侧已统一为小数，不做二次启发式。"""
    number = _num(value)
    return None if number is None else number * 100.0


def _pct_to_ratio(value: float | None) -> float | None:
    """百分数（5.0）→ ratio（0.05），按 4 位小数落库（``RATIO`` 列 = Numeric(7,4)）。"""
    return None if value is None else round(value / 100.0, 4)


def is_main_board(code: str | None) -> bool:
    """主板判定：前缀 60/00。30/68/8/4/92 明确排除，其余未知前缀也排除。"""
    text = (code or "").strip()
    return text[:2] in MAIN_BOARD_PREFIXES


def is_st(name: str | None) -> bool:
    return "ST" in (name or "").upper()


def is_uniboard(first_seal: time | None, breaks: int) -> bool:
    """一字板：09:25:45 前首次封板且全天未炸板。只标注，不剔除。"""
    return first_seal is not None and first_seal <= UNIBOARD_BEFORE and breaks == 0


def _minutes(first_seal: time) -> int:
    return first_seal.hour * 60 + first_seal.minute


# ---------------------------------------------------------------- 8 维打分（概念 + 行业 + 6 个个股维度）


def score_concept(name: str | None, hits: int, day_max: int) -> tuple[float, str]:
    """概念强度 14 分：该票最强概念当日涨停家数占当日最强概念的比重。

    ``day_max`` 是当日**所有参与打分概念**里最高的涨停家数。用相对比重而不是绝对
    家数，是因为涨停总数随行情大幅波动（11-20 最强概念 7 家、11-27 130 家），
    绝对阈值会让清淡日所有票都掉到 2 分档。
    """
    if not name:
        return 0.0, "无概念归属，不计概念分"
    if day_max <= 0 or hits <= 0:
        return 0.0, f"概念·{name} 当日无涨停同伙"
    ratio = hits / day_max
    for edge, points in CONCEPT_TIER_RATIO:
        if ratio >= edge:
            if points == 14.0:
                label = "当日主线"
            elif points == 11.0:
                label = "主线次强"
            elif points == 8.0:
                label = "梯队完整"
            elif points == 5.0:
                label = "有概念效应"
            else:
                label = "弱联动"
            return points, f"概念·{name} 涨停{hits}家（当日最强{day_max}家），{label}"
    return 0.0, f"概念·{name} 涨停{hits}家（当日最强{day_max}家），无主线共振"


def score_industry(industry: str | None, hits: int) -> tuple[float, str]:
    """行业强度 8 分：同行业当日涨停家数（绝对口径，行业家数稳定）。"""
    if not industry:
        return 0.0, "行业缺失，不计行业分"
    if hits >= 11:
        return 8.0, f"行业·{industry} 涨停{hits}家，主线共振"
    if hits >= 8:
        return 6.0, f"行业·{industry} 涨停{hits}家，梯队完整"
    if hits >= 5:
        return 4.0, f"行业·{industry} 涨停{hits}家，有板块效应"
    if hits >= 3:
        return 2.0, f"行业·{industry} 涨停{hits}家，弱联动"
    if hits >= 2:
        return 1.0, f"行业·{industry} 涨停{hits}家，孤木"
    return 0.0, f"行业·{industry} 只有{hits}家涨停，无板块效应"


def score_seal(seal_pct: float | None, amount: float | None) -> tuple[float, str]:
    """封单强度 20 分（封单比为主，封单额 1 亿以上补 2 分，封顶 20）。"""
    if seal_pct is None:
        return 0.0, "封单比缺失，不计分"
    if seal_pct >= 8:
        base, reason = 20.0, f"封单比{seal_pct:.1f}%，非常强"
    elif seal_pct >= 5:
        base, reason = 16.0, f"封单比{seal_pct:.1f}%，强"
    elif seal_pct >= 3:
        base, reason = 12.0, f"封单比{seal_pct:.1f}%，中等"
    elif seal_pct >= 1.5:
        base, reason = 8.0, f"封单比{seal_pct:.1f}%，偏弱"
    else:
        base, reason = 4.0, f"封单比{seal_pct:.1f}%，弱"
    money = _num(amount)
    if money is not None and money >= 1e8 and base < 20:
        base = min(20.0, base + 2.0)
        reason += "；封单额过亿+2"
    return base, reason


def score_time(first_seal: time | None) -> tuple[float, str]:
    """封板时间 15 分：越早封板，资金决心越强。"""
    if first_seal is None:
        return 3.0, "首封时间缺失，给中性 3 分"
    m = _minutes(first_seal)
    if m <= 570:
        return 15.0, "09:30 前封板，极强"
    if m <= 585:
        return 13.0, "09:45 前封板，很强"
    if m <= 600:
        return 11.0, "10:00 前封板，强"
    if m <= 630:
        return 8.0, "10:30 前封板，中等"
    if m <= 690:
        return 6.0, "11:30 前封板，偏弱"
    if m <= 840:
        return 4.0, "14:00 前封板，弱"
    return 2.0, "尾盘封板，弱"


def score_height(board_count: int, max_board: int) -> tuple[float, str]:
    """高度地位 15 分：空间板 > 次高 > 中位连板 > 首板。"""
    if board_count == max_board:
        return 15.0, f"{board_count}连板，空间板"
    if board_count == max_board - 1:
        return 12.0, f"{board_count}连板，次高标"
    if board_count >= 2:
        return 9.0, f"{board_count}连板，中位"
    return 5.0, "首板"


def score_break(breaks: int) -> tuple[float, str]:
    """封板稳定 12 分：炸板次数越少越稳。"""
    if breaks <= 0:
        return 12.0, "未炸板"
    if breaks == 1:
        return 8.0, "炸板1次"
    if breaks == 2:
        return 4.0, "炸板2次"
    return 1.0, f"炸板{breaks}次，封板不稳"


def score_turnover(turnover_pct: float | None) -> tuple[float, str]:
    """换手结构 8 分：3%~15% 最健康，过高抛压大，过低流动性差。"""
    if turnover_pct is None:
        return 0.0, "换手缺失，不计分"
    if 3 <= turnover_pct <= 15:
        return 8.0, f"换手{turnover_pct:.1f}%，健康"
    if 15 < turnover_pct <= 25:
        return 6.0, f"换手{turnover_pct:.1f}%，偏高"
    if 1 <= turnover_pct < 3:
        return 5.0, f"换手{turnover_pct:.1f}%，偏低"
    if turnover_pct > 25:
        return 3.0, f"换手{turnover_pct:.1f}%，过高"
    return 4.0, f"换手{turnover_pct:.1f}%，异常"


def score_cap(float_cap: float | None) -> tuple[float, str]:
    """流通市值 8 分：20~80 亿最利于游资接力。入参单位：元。"""
    if float_cap is None:
        return 0.0, "流通市值缺失，不计分"
    y = float_cap / 1e8
    if 20 <= y <= 80:
        return 8.0, f"流通市值{y:.0f}亿，黄金区间"
    if (10 <= y < 20) or (80 < y <= 150):
        return 6.0, f"流通市值{y:.0f}亿，可接力"
    if 150 < y <= 300:
        return 5.0, f"流通市值{y:.0f}亿，偏大"
    if y < 10:
        return 3.0, f"流通市值{y:.0f}亿，过小"
    return 2.0, f"流通市值{y:.0f}亿，过大"


def score_flow(main_pct: float | None) -> tuple[float, str | None]:
    """资金流附加分（最多 +6）：主力净占比越高，主力做多意愿越强。

    无数据返回 0 分 + None 理由（不压总分，也不在理由里制造噪音）。
    """
    if main_pct is None:
        return 0.0, None
    if main_pct >= 20:
        return 3.0, f"主力净占比{main_pct:.1f}%，过强（多半买不到）"
    if main_pct >= 10:
        return 6.0, f"主力净占比{main_pct:.1f}%，强流入"
    if main_pct >= 5:
        return 4.2, f"主力净占比{main_pct:.1f}%，中幅流入"
    if main_pct > 0:
        return 2.1, f"主力净占比{main_pct:.1f}%，小幅流入"
    if main_pct <= -10:
        return 0.0, f"主力净占比{main_pct:.1f}%，大幅流出"
    return 0.0, f"主力净占比{main_pct:.1f}%，小幅流出"


def score_lhb(lhb: dict[str, Any] | None) -> tuple[float, list[str]]:
    """龙虎榜修正（默认关，返回 0 分 + 可读说明）。

    ashare-arena 的 ``lhb_stock_stat`` 只有机构/北向/游资/普通净额，没有 ``net_amt``
    和 ``amount``，无法复现参考实现的「净买额/成交额 ≥5%」与「净买>0」两条规则；
    需要时先补列，再把 ``LHB_BONUS_ENABLED`` 打开并补全规则。
    """
    if not LHB_BONUS_ENABLED:
        if lhb is None:
            return 0.0, []
        return 0.0, ["龙虎榜修正未启用（缺 net_amt/amount）"]
    # 预留：字段补齐后在此实现参考实现的最小/最大夹取。
    return 0.0, []


# ---------------------------------------------------------------- 身份判定


def resonance_board_hits(concept_points: float, industry_hits: int) -> int:
    """板块共振家数：行业家数与「概念档位折算的等效家数」取大。

    概念每日家数天然比行业大一个量级（华为概念 69 家 vs 通用设备 22 家），直接把概念
    家数喂给身份判定会让几乎所有票都满足「≥5 家」。折算表把两套阶梯对齐（见
    ``CONCEPT_EQUIV_INDUSTRY``），身份阈值保持不变。
    """
    return max(industry_hits, CONCEPT_EQUIV_INDUSTRY.get(concept_points, 0))


def judge_role(
    board_count: int,
    max_board: int,
    resonance_n: int,
    seal_pct: float | None,
    breaks: int,
) -> str:
    """龙头身份；伪龙头优先级最高（高位但封板不稳，先打折再谈身份）。

    ``resonance_n`` = 板块共振家数（``resonance_board_hits``），概念主线与行业共振都算。
    """
    if board_count >= 3 and (breaks >= 2 or (seal_pct is not None and seal_pct < 1.5)):
        return "伪龙头"
    if board_count == max_board and resonance_n >= 5 and (seal_pct or 0) >= 3:
        return "真龙"
    if board_count == max_board:
        return "空间板"
    if board_count == max_board - 1 and resonance_n >= 5:
        return "卡位"
    if board_count >= 2 and resonance_n >= 3:
        return "跟风"
    if board_count == 1 and resonance_n >= 5:
        return "补涨"
    return "观察"


# ---------------------------------------------------------------- 行级打分


def score_row(
    row: dict[str, Any],
    max_board: int,
    sector_n: dict[str, int],
    concept_max: int = 0,
) -> dict[str, Any] | None:
    """给单只股票打分；非主板 / ST 返回 None（调用方过滤）。

    ``row["concepts"]`` 是该票命中的概念（``[{board_code, board_name, hits}]``，按 hits 降序，
    仓储只放前几名），取第一个作为「最强概念」；缺省视为无概念归属。
    """
    code = str(row.get("code") or "").strip()
    if not is_main_board(code):
        return None
    name = row.get("name")
    if is_st(name):
        return None

    board_count = int(row.get("board_count") or 1)
    breaks = int(row.get("break_count") or 0)
    sector = row.get("sector")
    sector_hits = int(sector_n.get(sector, 0)) if sector else 0
    concepts = row.get("concepts") or []
    top_concept = concepts[0] if concepts else None
    concept_hits = int(top_concept.get("hits") or 0) if top_concept else 0
    concept_name = top_concept.get("board_name") if top_concept else None
    seal_pct = _ratio_to_pct(row.get("seal_ratio"))
    turnover = _ratio_to_pct(row.get("turnover_pct"))
    main_pct = _ratio_to_pct(row.get("main_pct"))
    cap = _num(row.get("float_cap"))
    first_seal = row.get("first_seal")
    if first_seal is not None and not isinstance(first_seal, time):
        first_seal = None

    dims: dict[str, float] = {}
    reasons: list[str] = []

    dims["concept"], reason = score_concept(concept_name, concept_hits, concept_max)
    reasons.append(reason)
    dims["industry"], reason = score_industry(sector, sector_hits)
    reasons.append(reason)
    dims["seal"], reason = score_seal(seal_pct, _num(row.get("seal_amount")))
    reasons.append(reason)
    dims["time"], reason = score_time(first_seal)
    reasons.append(reason)
    dims["height"], reason = score_height(board_count, max_board)
    reasons.append(reason)
    dims["break"], reason = score_break(breaks)
    reasons.append(reason)
    dims["turnover"], reason = score_turnover(turnover)
    reasons.append(reason)
    dims["cap"], reason = score_cap(cap)
    reasons.append(reason)
    dims["flow"], flow_reason = score_flow(main_pct)
    if flow_reason:
        reasons.append(flow_reason)
    dims["lhb"], lhb_reasons = score_lhb(row.get("lhb"))
    reasons.extend(lhb_reasons)

    role = judge_role(
        board_count,
        max_board,
        resonance_board_hits(dims["concept"], sector_hits),
        seal_pct,
        breaks,
    )
    total = sum(dims.values())
    if role == "伪龙头":
        total *= 0.8
        reasons.append("高位但封板不稳，按伪龙头打折 ×0.8")

    uniboard = is_uniboard(first_seal, breaks)
    if uniboard:
        reasons.append("一字板（09:25:45 前封板且未炸板）")

    return {
        "code": code,
        "name": name,
        "role": role,
        "score": round(total, 2),
        "board_count": board_count,
        "sector": sector,
        "sector_zt": sector_hits,
        "concept": concept_name,
        "concept_zt": concept_hits,
        "concepts": concepts[:3],
        "seal_pct": _pct_to_ratio(seal_pct),
        "seal_amount": _num(row.get("seal_amount")),
        "break_count": breaks,
        "turnover": _pct_to_ratio(turnover),
        "float_cap": cap,
        "first_seal": first_seal,
        "uniboard": uniboard,
        "dims": {key: round(value, 2) for key, value in dims.items()},
        "reasons": reasons,
        "engine_version": ENGINE_VERSION,
    }


def score_rows(
    rows: list[dict[str, Any]],
    max_board: int,
    sector_n: dict[str, int] | None = None,
    concept_n: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """批量打分并按 score 降序返回。

    ``rows`` 每行的键：code/name/board_count/first_seal/seal_amount/seal_ratio/
    float_cap/break_count/turnover_pct/sector/main_pct/concepts/（可选 lhb）。
    ``sector_n`` 是**全市场**当日各行业涨停家数（含非主板/ST），口径与参考实现一致；
    ``concept_n`` 是**全市场**当日各概念涨停家数（board_code → 家数），用来算当日
    最强概念。两者不传则按 rows 自行统计（会低估，生产调用必须显式传入）。
    """
    if sector_n is None:
        counts: dict[str, int] = {}
        for row in rows:
            sector = row.get("sector")
            if sector:
                counts[sector] = counts.get(sector, 0) + 1
        sector_n = counts

    if concept_n is None:
        counts = {}
        for row in rows:
            for concept in row.get("concepts") or []:
                board_code = concept.get("board_code")
                if board_code:
                    counts[board_code] = int(concept.get("hits") or 0)
        concept_n = counts
    concept_max = max(concept_n.values(), default=0)

    scored = [
        item
        for row in rows
        if (item := score_row(row, max_board, sector_n, concept_max)) is not None
    ]
    scored.sort(key=lambda item: (-item["score"], -item["board_count"], item["code"]))
    return scored
