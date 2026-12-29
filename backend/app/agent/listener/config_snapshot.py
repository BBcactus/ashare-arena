"""本轮权威软配置：指纹 + 动态段文本。

为什么单独一个模块：会话续用/重建的判据（`prompt.rebuild_fingerprint`）只认硬字段；
软配置（文案、角色描述、打法名、订阅、预算、盯盘数、显示名、账户显示与打法）不进
重建键，但**每轮**都要以服务端当前值为准。把它们投影、算指纹、渲染成动态段放在这里，
prompt 组装与测试共用同一份实现，避免“删指纹让旧 system 文本永远不更新”。

边界：
- 本模块只读 `WakeContext` 上的事实（服务端 `/agent/me` + `/agent/environment`），
  不发请求、不写库、不含私聊内容。
- 硬边界（mandate / 角色类型 / 能力 / 本机与出网闸 / owner / 比赛 / 房间 / 工具契约 /
  权限字段）不在这里；它们走 `rebuild_fingerprint`，变了就重建会话。
- 文本有上限：每段长文案最多 800 字，整段最多 6000 字；截断会留明确标记，不假装完整。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

#: 动态段标题（prompt 与 Admin 读侧共用同一字面量）。
CURRENT_CONFIG_TITLE = "## 本轮生效配置（覆盖会话里可能过期的同类文本）"

#: 单个长文本字段的上限（brief 区块 / 风格 / 持有周期）。
FIELD_MAX_CHARS = 360
#: 角色设定五个区块合计上限（完整值仍可用 agent_whoami 查）
BRIEF_TOTAL_MAX_CHARS = 900
#: 整段上限；配置再长也不能把 prompt 撑爆。
SECTION_MAX_CHARS = 6000

_BRIEF_LABELS: tuple[tuple[str, str], ...] = (
    ("persona", "人设"),
    ("buy_logic", "买入逻辑"),
    ("sell_logic", "卖出逻辑"),
    ("risk_discipline", "风控纪律"),
    ("notes", "注意事项"),
)


def _clip(value: Any, limit: int = FIELD_MAX_CHARS) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _pair_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if not isinstance(value, Sequence) or isinstance(value, (bytes, bytearray)):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _accounts(ctx: Any) -> list[dict[str, Any]]:
    accounts = getattr(ctx, "accounts", None)
    rows = accounts.get("list") if isinstance(accounts, Mapping) else None
    if not isinstance(rows, list):
        return []
    result: list[dict[str, Any]] = []
    for item in rows:
        if not isinstance(item, Mapping):
            continue
        rules_raw = item.get("rules")
        rules: Mapping[Any, Any] = rules_raw if isinstance(rules_raw, Mapping) else {}
        playbook_raw = item.get("playbook")
        playbook: Mapping[Any, Any] = (
            playbook_raw if isinstance(playbook_raw, Mapping) else {}
        )
        result.append(
            {
                "id": item.get("id"),
                "name": _clip(item.get("name"), 80),
                "default": bool(item.get("is_default")),
                "playbook": _clip(playbook.get("name") or playbook.get("key"), 80),
                "playbook_source": str(playbook.get("source") or ""),
                "allowed_playbooks": _pair_list(rules.get("allowed_playbooks")),
                "forbidden": _pair_list(rules.get("forbidden")),
            }
        )
    return result


def soft_config(ctx: Any) -> dict[str, Any]:
    """把 `WakeContext` 上的软配置投影成可比较的稳定结构（只含软字段）。"""
    subscriptions = getattr(ctx, "subscriptions", None)
    subs: Mapping[Any, Any] = (
        subscriptions if isinstance(subscriptions, Mapping) else {}
    )
    where_raw = subs.get("where")
    where: Mapping[Any, Any] = where_raw if isinstance(where_raw, Mapping) else {}
    brief = getattr(ctx, "brief", None)
    brief_map: Mapping[Any, Any] = brief if isinstance(brief, Mapping) else {}
    budget = getattr(ctx, "wake_budget", None)
    return {
        "name": _clip(getattr(ctx, "agent_name", ""), 120),
        "role": _clip(getattr(ctx, "role", ""), 120),
        "brief": {
            key: _clip(brief_map.get(key))
            for key, _label in _BRIEF_LABELS
            if _clip(brief_map.get(key))
        },
        "style": _clip(getattr(ctx, "style", "")),
        "horizon": _clip(getattr(ctx, "horizon", "")),
        "allowed_playbooks": _pair_list(getattr(ctx, "allowed_playbooks", [])),
        "forbidden": _pair_list(getattr(ctx, "forbidden", [])),
        "playbook": _clip(getattr(ctx, "playbook_name", ""), 120),
        "additional_playbooks": _pair_list(getattr(ctx, "additional_playbooks", [])),
        "subscriptions": {
            "on": sorted(set(_pair_list(subs.get("on")))),
            "where": {str(key): where[key] for key in sorted(where, key=str)},
            "priority": subs.get("priority"),
        },
        "budget": (
            {str(key): budget[key] for key in sorted(budget, key=str)}
            if isinstance(budget, Mapping)
            else {}
        ),
        "autoexec_enabled": getattr(ctx, "autoexec_enabled", None),
        "watch_count": getattr(ctx, "watch_count", None),
        "accounts": _accounts(ctx),
    }


def config_fingerprint(ctx: Any) -> str:
    """软配置指纹（12 位 sha256）：只用于展示/对比，**不参与**是否重建会话。"""
    try:
        text = json.dumps(
            soft_config(ctx), sort_keys=True, ensure_ascii=False, default=str
        )
    except (TypeError, ValueError):
        text = str(soft_config(ctx))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def current_config_unchanged_text(ctx: Any) -> str:
    """续用轮配置未变时的压缩锚点（约百字，替代 2KB+ 的整段重发）。

    会话上下文里保留着早前注入的完整「本轮生效配置」；这里只给版本号与入口，
    既防模型忘了配置存在，又避免同会话重复占用上下文。内容变化时调用方会
    改用 `current_config_text(ctx)` 全量重发并记账。
    """
    fp = config_fingerprint(ctx)
    return "\n".join(
        [
            CURRENT_CONFIG_TITLE,
            "",
            f"- 配置未变（版本 `{fp}`）：完整配置已在本会话早前给出，不重复列出。",
            (
                "- 需要核对当前值用 `agent_whoami`；若角色/权限/mandate/工具契约等硬配置变化，"
                "平台会重建会话并在交接卡里说明。"
            ),
        ]
    )


def _is_trader(ctx: Any) -> bool:
    """与 prompt 的 `is_trader` 同口径的只读近似：交易被关掉就不渲染交易软字段。"""
    if getattr(ctx, "trading_enabled", True) is False:
        return False
    return bool(getattr(ctx, "capabilities", None))


def current_config_text(ctx: Any) -> str:
    """本轮生效配置动态段（full 与 resume 都带）。空配置也给出最少事实与版本。"""
    config = soft_config(ctx)
    lines: list[str] = [
        CURRENT_CONFIG_TITLE,
        "",
        f"- 配置版本：`{config_fingerprint(ctx)}`（每轮按服务端当前值重新计算）",
        f"- 名称：{config['name'] or '（未设置）'}；角色：{config['role'] or '（跟随角色类型）'}",
    ]
    brief = config["brief"]
    if brief:
        parts: list[str] = []
        remaining = BRIEF_TOTAL_MAX_CHARS
        for key, label in _BRIEF_LABELS:
            value = brief.get(key)
            if not value or remaining <= 0:
                continue
            text = str(value)
            room = max(0, min(len(text), remaining - len(label) - 2))
            if room <= 0:
                continue
            clipped = text if len(text) <= room else text[: max(1, room - 1)] + "…"
            parts.append(f"{label}：{clipped}")
            remaining -= len(clipped)
        if parts:
            lines.append("- 角色设定：" + "；".join(parts))
    if config["style"]:
        lines.append(f"- 风格：{config['style']}")
    if config["horizon"]:
        lines.append(f"- 持有周期：{config['horizon']}")
    mandate = getattr(ctx, "mandate", None)
    if isinstance(mandate, Mapping) and mandate:
        def _pct(key: str) -> str:
            value = mandate.get(key)
            return f"{value:.0%}" if isinstance(value, (int, float)) and not isinstance(value, bool) else "?"
        trades = mandate.get("max_trades_per_day", "?")
        lines.append(
            "- 委托边界（mandate，越权拒单）："
            f"单票 ≤ {_pct('max_position_pct')}、总仓 ≤ {_pct('max_gross_pct')}、"
            f"日亏 ≤ {_pct('max_daily_loss_pct')}、每日 ≤ {trades} 笔"
        )
    if _is_trader(ctx):
        allowed = config["allowed_playbooks"]
        forbidden = config["forbidden"]
        boards = [str(item).strip() for item in (getattr(ctx, "allowed_boards", None) or []) if str(item).strip()]
        lines.append(
            f"- 允许板块：{' / '.join(boards) if boards else '主板'}；"
            f"允许打法：{' / '.join(allowed) if allowed else '不限'}；"
            f"禁止：{' / '.join(forbidden) if forbidden else '无'}"
        )
    playbook = config["playbook"] or "（未设主打法）"
    extra = config["additional_playbooks"]
    lines.append(
        f"- 打法：{playbook}" + (f"；附加：{' / '.join(extra)}" if extra else "")
    )
    subs = config["subscriptions"]
    on = subs.get("on") or []
    shown_on = " / ".join(f"`{item}`" for item in on[:12]) or "无"
    if len(on) > 12:
        shown_on += f" 等 {len(on)} 条"
    where = subs.get("where") or {}
    where_text = "；".join(f"`{key}`={where[key]}" for key in sorted(where, key=str)) or "无"
    lines.append(
        f"- 订阅：{shown_on}（{len(on)} 条）；过滤：{where_text}；"
        f"优先级：P{subs.get('priority') if subs.get('priority') is not None else 2}"
    )
    budget = config["budget"]
    wakes = budget.get("max_wakes_per_day") if isinstance(budget, Mapping) else None
    tokens = budget.get("max_tokens_per_day") if isinstance(budget, Mapping) else None
    budget_parts: list[str] = []
    if isinstance(wakes, int) and not isinstance(wakes, bool):
        budget_parts.append("每日唤醒不限制" if wakes == 0 else f"每日最多唤醒 {wakes} 次")
    if isinstance(tokens, int) and not isinstance(tokens, bool) and tokens is not None:
        budget_parts.append("每日 token 不限制" if tokens == 0 else f"{tokens:,} tokens")
    lines.append(
        "- 唤醒预算：" + ("、".join(budget_parts) if budget_parts else "按平台默认")
    )
    autoexec = config["autoexec_enabled"]
    autoexec_text = "未知" if autoexec is None else ("开" if autoexec else "关")
    watch = config["watch_count"]
    watch_text = "未知" if watch is None else f"{watch} 个"
    lines.append(f"- 自动执行：{autoexec_text}；盯盘：{watch_text}（明细用 `watchlist_get`）")
    accounts = config["accounts"]
    if accounts:
        account_parts: list[str] = []
        for account in accounts:
            label = account["name"] or f"账户 #{account['id']}"
            if account["id"] is not None:
                label += f"(id={account['id']}"
                label += "，默认" if account["default"] else ""
                label += ")"
            pb = account["playbook"]
            if pb and account["playbook_source"] == "account":
                label += f" 打法 {pb}"
            elif pb:
                label += f" 打法跟随({pb})"
            else:
                label += " 打法跟随(agent)"
            if account["allowed_playbooks"]:
                label += f" 允许打法 {'/'.join(account['allowed_playbooks'][:8])}"
            if account["forbidden"]:
                label += f" 禁止 {'/'.join(account['forbidden'][:8])}"
            account_parts.append(label)
        lines.append("- 账户（显示与软打法）：" + "；".join(account_parts))
    lines.append(
        "- 纪律/场景记忆：已知场景由平台自动准备；候选条目用 `memory_scene` / "
        "`discipline_list` 查。选股可选 `limit_up_seal_60d` / `require_limit_up_within`"
        "（绑定账户且 owner 确认后生效；`screen_query(account_id=...)` 自动套用）。"
    )
    lines.append(
        "- 本段每轮为最新权威值，优先于较早的 system/配置/角色文案；工具契约与权限硬变化会重建会话。"
    )
    text = "\n".join(lines)
    if len(text) > SECTION_MAX_CHARS:
        text = (
            text[: SECTION_MAX_CHARS - 40].rstrip()
            + "\n- （配置段过长已截断，完整值以工具返回为准）"
        )
    return text
