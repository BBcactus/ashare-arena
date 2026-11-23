"""角色 / 打法模板的 AI 草稿（不落库）。

边界：模型只负责「根据一句话给出候选字段」，字段合法性仍由 domain 的
`build_role` / `validate_template` 校验；校验不过重试一次，再不合法就失败。
因此 AI 输出永远不会直接进数据库，失败也不会污染已有角色/打法。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.shared.kernel.errors import InvalidArgument
from app.shared.llm import (
    LlmClient,
    LlmInvalidOutput,
    LlmTimeout,
    LlmUnavailable,
)
from app.strategy.domain.models import (
    BRIEF_SECTIONS,
    DEFAULT_MANDATE,
    PLAYBOOK_KEY_RE,
    PRESET_PLAYBOOK_KEYS,
    STATUSES,
    build_role,
    validate_template,
)

_MAX_PROMPT_CHARS = 2000


class RoleDraftModel(BaseModel):
    """模型输出 → 表单字段。额外键忽略（模型爱多给，不影响回填）。"""

    model_config = ConfigDict(extra="ignore")

    name: str = Field(..., min_length=1, max_length=64)
    mandate: dict[str, float] | None = None
    allowed_playbooks: list[str] = Field(default_factory=list)
    forbidden: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    style: str | None = Field(None, max_length=64)
    horizon: str | None = Field(None, max_length=32)
    brief: dict[str, str] | None = None
    visibility: Literal["private", "public"] = "private"


class PlaybookDraftModel(BaseModel):
    model_config = ConfigDict(extra="ignore")

    key: str = Field(..., min_length=2, max_length=64)
    name: str = Field(..., min_length=1, max_length=64)
    description: str | None = Field(None, max_length=2000)
    template: dict[str, Any]
    status: Literal["active", "draft"] = "active"

def _prompt(value: str) -> str:
    text = value.strip()
    if len(text) < 2:
        raise InvalidArgument("提示词太短，至少写 2 个字", code="strategy.ai.prompt_too_short")
    if len(text) > _MAX_PROMPT_CHARS:
        raise InvalidArgument(
            f"提示词最多 {_MAX_PROMPT_CHARS} 字", code="strategy.ai.prompt_too_long"
        )
    return text


def _role_system(playbook_keys: list[str]) -> str:
    return (
        "你是 A 股模拟盘竞技场的角色设计师。根据用户的一句话，输出一个 JSON 对象，"
        "不要解释、不要 Markdown 代码围栏。字段：\n"
        "- name：角色中文名，1-64 字\n"
        "- mandate：{max_position_pct,max_gross_pct,max_daily_loss_pct,max_trades_per_day}，"
        "前三个是 0-1 的小数（0.2 = 两成仓），最后一个是非负整数\n"
        "- allowed_playbooks：只能从这份清单里选 0-9 个 key："
        + "、".join(playbook_keys)
        + "\n"
        "- forbidden：禁止事项字符串数组；tags：3 个以内中文标签\n"
        "- style：一句话风格；horizon：持仓周期，如 3d / 20d\n"
        "- brief：对象，键只能是 " + "、".join(BRIEF_SECTIONS) + "，值为中文说明\n"
        "- visibility：private 或 public，默认 private\n"
        "风险纪律要具体（仓位、止损、单日亏损、交易次数），不要空话。"
    )


def _playbook_system() -> str:
    return (
        "你是 A 股模拟盘竞技场的打法设计师。根据用户的一句话，输出一个 JSON 对象，"
        "不要解释、不要 Markdown 代码围栏。字段：\n"
        "- key：小写英文/数字/下划线，2-64 位，以字母开头\n"
        "- name：打法中文名，1-64 字\n"
        "- description：一句话说明\n"
        "- template：对象，沿用内置打法的结构：\n"
        "  mode（风格/类型字符串）、entry（买入规则）、exit（卖出规则）、\n"
        "  entry_window（适用时段/场景）、sizing_pct（0-100 百分数，20=两成仓）、\n"
        "  stop_loss_pct（负数，-5=亏 5% 走）、take_profit_pct（可空）、\n"
        "  scenario（适用行情/题材）、risk_controls（风控与禁用项，字符串数组）、\n"
        "  notes（长文本说明，可写伪代码或参数约定）\n"
        "- status：active 或 draft，默认 active\n"
        "规则要具体到 agent 能直接执行，不要写「视情况而定」。"
    )


@dataclass(slots=True)
class GenerateRoleTemplate:
    llm: LlmClient

    async def execute(
        self, prompt: str, *, playbook_keys: list[str] | None = None
    ) -> dict[str, object]:
        text = _prompt(prompt)
        keys = list(dict.fromkeys(playbook_keys or list(PRESET_PLAYBOOK_KEYS)))
        system = _role_system(keys)

        def validate(raw: dict[str, object]) -> dict[str, object]:
            draft = RoleDraftModel.model_validate(raw)
            unknown = [k for k in draft.allowed_playbooks if k not in keys]
            if unknown:
                raise LlmInvalidOutput(
                    f"allowed_playbooks 含清单外的 key：{', '.join(unknown)}"
                )
            brief = {
                key: value
                for key, value in (draft.brief or {}).items()
                if key in BRIEF_SECTIONS and isinstance(value, str) and value.strip()
            }
            role, warnings = build_role(
                name=draft.name.strip(),
                mandate=draft.mandate,
                allowed_playbooks=draft.allowed_playbooks,
                forbidden=draft.forbidden,
                style=(draft.style or "").strip() or None,
                horizon=(draft.horizon or "").strip() or None,
                brief=brief or None,
                tags=draft.tags,
                source="user",
                visibility=draft.visibility,
                mandate_defaults=DEFAULT_MANDATE,
            )
            return {"draft": role.to_payload(), "warnings": warnings}

        return await _with_retry(self.llm, system=system, user=text, validate=validate)


@dataclass(slots=True)
class GeneratePlaybookTemplate:
    llm: LlmClient

    async def execute(self, prompt: str) -> dict[str, object]:
        text = _prompt(prompt)
        system = _playbook_system()

        def validate(raw: dict[str, object]) -> dict[str, object]:
            draft = PlaybookDraftModel.model_validate(raw)
            key = draft.key.strip().lower()
            if not PLAYBOOK_KEY_RE.match(key):
                raise LlmInvalidOutput(
                    "key 必须以小写字母开头，只能含小写字母/数字/下划线"
                )
            if draft.status not in STATUSES:
                raise LlmInvalidOutput("status 只能是 active / draft")
            template = validate_template(draft.template)
            return {
                "draft": {
                    "key": key,
                    "name": draft.name.strip(),
                    "description": (draft.description or "").strip() or None,
                    "template": template,
                    "status": draft.status,
                },
                "warnings": [],
            }

        return await _with_retry(self.llm, system=system, user=text, validate=validate)


async def _with_retry(
    llm: LlmClient,
    *,
    system: str,
    user: str,
    validate,
) -> dict[str, object]:
    """第一次不合规把原因喂回去再要一次；仍不合规就 422，不返回半成品。"""
    feedback = ""
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            raw = await llm.complete_json(system=system, user=user + feedback)
            return validate(raw)
        except LlmTimeout:
            raise
        except LlmUnavailable:
            raise
        except (LlmInvalidOutput, InvalidArgument, ValidationError) as exc:
            last_error = exc
            if attempt == 1:
                break
            feedback = (
                "\n\n上次输出不合法："
                + str(exc)[:500]
                + "。只返回修正后的 JSON 对象，不要任何解释。"
            )
    raise InvalidArgument(
        f"模型连续两次输出不合规：{last_error}",
        code="strategy.ai.invalid_output",
        detail={"attempts": 2},
    )
