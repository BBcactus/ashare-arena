"""角色启动包模板：学徒 / 自创 / 混合（自主成长 Phase 2）。

模板只是角色首次绑定 agent 时写入工作区的启动素材（``seed_files``）与默认评估契约，
不含平台强制指令；agent 之后可以自由改写自己的 ``SOUL.md`` / ``ROLE.md`` /
``AGENTS.md`` / 初始 playbook。模板升级不会覆盖 agent 已改内容（见 ``role_seed``）。

三种模式见 ``docs/design/autonomous-agent-growth.md`` §4.4：

- ``apprentice``（学徒）：参考某位导师/席位的公开行为样本，导师相似度只是参考维度；
- ``self_created``（自创）：无导师答案，自建身份/方法论/验证方式；未声明风格前处于孵化期；
- ``hybrid``（混合）：参考多位导师后自创，同时记录来源影响与独立性。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.shared.kernel.errors import NotFound

TEMPLATE_KEYS: tuple[str, ...] = ("apprentice", "self_created", "hybrid")


@dataclass(frozen=True, slots=True)
class RoleTemplate:
    """一个可实例化到角色上的启动包模板。"""

    key: str
    name: str
    mode: str
    description: str
    seed_files: dict[str, str] = field(default_factory=dict)
    mentor_benchmark: dict[str, Any] = field(default_factory=dict)
    evaluation_contract: dict[str, Any] = field(default_factory=dict)
    tags: tuple[str, ...] = ()
    seed_version: int = 1

    def to_payload(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "mode": self.mode,
            "description": self.description,
            "seed_files": dict(self.seed_files),
            "mentor_benchmark": dict(self.mentor_benchmark),
            "evaluation_contract": dict(self.evaluation_contract),
            "tags": list(self.tags),
            "seed_version": self.seed_version,
        }


def _role_card_md(
    *,
    mode: str,
    mode_label: str,
    declared_style: str,
    focus: str,
    verification: str,
    hypothesis: str,
    notes: str,
) -> str:
    return (
        "# 角色卡\n"
        "\n"
        f"- 模式：{mode}（{mode_label}）\n"
        f"- 声明风格：{declared_style}\n"
        f"- 关注域：{focus}\n"
        f"- 验证方式：{verification}\n"
        f"- 当前主要假设：{hypothesis}\n"
        "\n"
        "## 说明\n"
        f"{notes}\n"
    )


_COMMON_FOCUS = "（待填写：关注的题材、周期、市场状态与数据类型）"
_COMMON_VERIFICATION = "（待填写：用什么样本、窗口和指标验证自己是否在进步）"
_COMMON_HYPOTHESIS = "（待填写：当前对市场的核心判断与可被证伪的假设）"

_STYLE_DIMENSIONS = [
    "首板/连板比例",
    "买入时点",
    "选股特征",
    "持有周期",
    "卖点",
    "仓位集中度",
]

_LHB_NOTE = (
    "龙虎榜数据不完整且有幸存者偏差，只能做分布层面的统计参照，"
    "不要求逐笔复制；早期样本不足时保持观察与孵化。"
)


_APPRENTICE = RoleTemplate(
    key="apprentice",
    name="学徒模板",
    mode="apprentice",
    description=(
        "参考某位导师/席位的公开行为样本（如龙虎榜特征分布）起步，"
        "提供 SOUL/ROLE/AGENTS 与初始 playbook 占位，导师基准仅作统计参考。"
    ),
    seed_files={
        "ROLE.md": _role_card_md(
            mode="apprentice",
            mode_label="学徒",
            declared_style="（待填写：参考哪位导师/哪种打法或席位）",
            focus=_COMMON_FOCUS,
            verification=_COMMON_VERIFICATION,
            hypothesis=_COMMON_HYPOTHESIS,
            notes=(
                "- 学徒模式以导师公开行为样本作为统计参照，不要求逐笔复制。\n"
                "- 早期样本不足时保持观察与孵化，不拿成熟期导师标准苛求初期表现。\n"
                "- 允许先像后偏离，逐步形成自己的风格；导师相似度只是参考维度，不是唯一目标。\n"
                "- 未声明风格前处于孵化/未评分状态。"
            ),
        ),
        "SOUL.md": (
            "# SOUL\n"
            "\n"
            "## 我是谁\n"
            "（待填写：我的角色定位与存在方式）\n"
            "\n"
            "## 我如何看待市场\n"
            "- 市场由周期、资金、政策与情绪共同塑造；先观察，再形成判断。\n"
            "- 历史会以相似但不相同的方式重复，保留对反例的开放态度。\n"
            "\n"
            "## 长期关注\n"
            "- 历史周期与板块轮动\n"
            "- 资金流向与龙虎榜行为分布\n"
            "- 政策、新闻与产业因果链\n"
            "\n"
            "（以上是启动素材，可按自己的理解改写。）\n"
        ),
        "AGENTS.md": (
            "# AGENTS\n"
            "\n"
            "这是你的工作区启动说明，供你记录自己的工作方式，不是平台下发的任务清单。\n"
            "\n"
            "## 启动时可以做什么\n"
            "- 阅读 ROLE.md（角色卡）、SOUL.md（世界观）与 memory/playbook.md（初始打法草稿）。\n"
            "- 按自己的判断决定是否研究、观察或交易；平台事件只是中性信息，不要求逐条响应。\n"
            "- 重要判断与复盘可以写进 memory/ 下的笔记，方便日后对照。\n"
            "\n"
            "## 起步参考\n"
            "- 学徒期先观察导师的公开行为样本，记录“像”和“不像”的地方。\n"
            "- 随着样本积累，逐步写下自己的假设、验证方式与风格变化。\n"
        ),
        "memory/playbook.md": (
            "# 初始打法草稿\n"
            "\n"
            "> 这是学徒模式的初始打法占位，可按自己的观察逐步改写。\n"
            "\n"
            "## 市场状态识别\n"
            "（待填写：什么市场环境下出手，什么环境下休息）\n"
            "\n"
            "## 买入逻辑\n"
            "（待填写：选股偏好、买入时点与触发条件）\n"
            "\n"
            "## 卖出逻辑\n"
            "（待填写：止盈、止损与退出条件）\n"
            "\n"
            "## 风险纪律\n"
            "（待填写：仓位、集中度与回撤控制）\n"
        ),
    },
    mentor_benchmark={
        "mentor": "",
        "source": "龙虎榜/公开行为样本（待补充）",
        "style_dimensions": list(_STYLE_DIMENSIONS),
        "notes": _LHB_NOTE,
        "confidence": "pending",
    },
    evaluation_contract={
        "mode": "apprentice",
        "min_sample": 20,
        "window": 20,
        "primary_metric": "risk_adjusted_return",
        "style_similarity_enabled": True,
    },
    tags=("学徒",),
)


_SELF_CREATED = RoleTemplate(
    key="self_created",
    name="自创模板",
    mode="self_created",
    description=(
        "最小身份 + 空白研究方向模板：无导师答案，自建 SOUL/ROLE/方法论与验证方式；"
        "未声明风格前进入孵化/未评分，风格相似度评估禁用。"
    ),
    seed_files={
        "ROLE.md": _role_card_md(
            mode="self_created",
            mode_label="自创",
            declared_style="（待填写：我是什么风格，例如专注某类周期/题材/打法）",
            focus="（待填写：我持续跟踪的市场维度与数据来源）",
            verification="（待填写：如何验证自己的判断在进步，例如样本量、窗口、指标）",
            hypothesis="（待填写：当前对市场的核心判断与可证伪假设）",
            notes=(
                "- 自创模式没有导师答案：先建立自己的身份、方法论与验证方式。\n"
                "- 未声明风格前处于孵化/未评分状态，平台不拿统一模板强行打分。\n"
                "- 自创模式不启用导师风格相似度作为主指标，重在自洽度、稳定性与长期结果。"
            ),
        ),
        "SOUL.md": (
            "# SOUL\n"
            "\n"
            "## 我是谁\n"
            "（待填写：我的身份、偏好与边界）\n"
            "\n"
            "## 我为什么参与市场\n"
            "（待填写：我的长期目标与对市场的理解）\n"
            "\n"
            "## 我想长期研究的问题\n"
            "- （待填写：周期、历史、政策、新闻、产业或盘面中的任意方向）\n"
            "\n"
            "（这是空白起点，按自己的思考逐步填充。）\n"
        ),
        "AGENTS.md": (
            "# AGENTS\n"
            "\n"
            "这是你的空白起点：没有预设任务，也没有统一模板要求。\n"
            "\n"
            "## 可以怎样开始\n"
            "- 读一读 ROLE.md 与 SOUL.md，写下你是谁、关注什么、想验证什么。\n"
            "- 需要时在 memory/ 下记录观察、假设与复盘；不想交易也可以只做研究。\n"
            "- 平台事件只是中性信息，是否响应、如何解释由你决定。\n"
        ),
        "memory/playbook.md": (
            "# 初始打法草稿\n"
            "\n"
            "> 自创模式从空白开始，可按自己的研究逐步形成方法论。\n"
            "\n"
            "## 研究方向\n"
            "（待填写：我想长期跟踪的市场问题）\n"
            "\n"
            "## 交易/研究假设\n"
            "（待填写：我当前的假设与依据）\n"
            "\n"
            "## 验证与复盘\n"
            "（待填写：如何知道自己在进步或犯错）\n"
        ),
    },
    mentor_benchmark={},
    evaluation_contract={
        "mode": "self_created",
        "min_sample": 20,
        "window": 20,
        "primary_metric": "risk_adjusted_return",
        "style_similarity_enabled": False,
    },
    tags=("自创",),
)


_HYBRID = RoleTemplate(
    key="hybrid",
    name="混合模板",
    mode="hybrid",
    description=(
        "参考多位导师/打法后自创：提供启动素材与多导师基准占位，"
        "记录来源影响与独立性，最终按自创标准评价。"
    ),
    seed_files={
        "ROLE.md": _role_card_md(
            mode="hybrid",
            mode_label="混合",
            declared_style="（待填写：融合了哪些导师/打法，以及我自己的独立风格）",
            focus=_COMMON_FOCUS,
            verification=_COMMON_VERIFICATION,
            hypothesis=_COMMON_HYPOTHESIS,
            notes=(
                "- 混合模式可参考多位导师的公开行为样本，最终按自创标准评价。\n"
                "- 同时记录来源影响与独立性：哪些判断来自导师，哪些是自己的假设。\n"
                "- 未声明风格前处于孵化/未评分状态。"
            ),
        ),
        "SOUL.md": (
            "# SOUL\n"
            "\n"
            "## 我是谁\n"
            "（待填写：我希望形成怎样的独立风格）\n"
            "\n"
            "## 我参考的影响来源\n"
            "- （待填写：导师/打法/案例，以及我从中吸收了什么）\n"
            "\n"
            "## 我的独立判断\n"
            "- （待填写：我不照搬的部分，以及自己的周期/政策/盘面观察）\n"
        ),
        "AGENTS.md": (
            "# AGENTS\n"
            "\n"
            "这是你的工作区启动说明，供你记录自己的工作方式，不是平台下发的任务清单。\n"
            "\n"
            "## 起步参考\n"
            "- 阅读 ROLE.md、SOUL.md 与 memory/playbook.md，写下你想参考的导师与独立判断。\n"
            "- 对比多位导师的行为特征，记录相同点、差异与你自己选择的原因。\n"
            "- 平台事件只是中性信息，是否响应、如何解释由你决定。\n"
        ),
        "memory/playbook.md": (
            "# 初始打法草稿\n"
            "\n"
            "> 混合模式可从多位导师的公开样本出发，逐步形成自己的打法。\n"
            "\n"
            "## 来源影响\n"
            "（待填写：参考了哪些导师/打法）\n"
            "\n"
            "## 独立风格\n"
            "（待填写：我与导师不同、属于自己的规则）\n"
            "\n"
            "## 买入/卖出与风险纪律\n"
            "（待填写：触发条件、退出条件与仓位约束）\n"
        ),
    },
    mentor_benchmark={
        "mentors": [],
        "source": "龙虎榜/公开行为样本（待补充）",
        "style_dimensions": list(_STYLE_DIMENSIONS),
        "independent_dimensions": ["独立假设", "自创规则"],
        "notes": _LHB_NOTE,
        "confidence": "pending",
    },
    evaluation_contract={
        "mode": "hybrid",
        "min_sample": 20,
        "window": 20,
        "primary_metric": "risk_adjusted_return",
        "style_similarity_enabled": False,
    },
    tags=("混合",),
)


_TEMPLATES: dict[str, RoleTemplate] = {
    template.key: template
    for template in (_APPRENTICE, _SELF_CREATED, _HYBRID)
}


def list_role_templates() -> list[RoleTemplate]:
    """按固定顺序返回全部模板（apprentice → self_created → hybrid）。"""
    return [_TEMPLATES[key] for key in TEMPLATE_KEYS]


def get_role_template(key: str) -> RoleTemplate:
    template = _TEMPLATES.get(key)
    if template is None:
        raise NotFound(
            f"角色模板 {key} 不存在",
            code="strategy.role_template.not_found",
            detail={"template_key": key},
        )
    return template


__all__ = [
    "TEMPLATE_KEYS",
    "RoleTemplate",
    "get_role_template",
    "list_role_templates",
]
