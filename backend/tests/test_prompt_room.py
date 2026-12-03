"""群聊 room 语境进 prompt（`docs/design/agent-room-event-hub.md` §3.3 / S4 前半）。

owner 实测的断点：alpha 被 @ 能醒，但让它 @beta 时它不 @——因为 prompt 层从没告诉它
「@ 是唤醒能力」「房里都有谁」。这里锁死四件事：

1. **条件静态段**：payload 带 `room_id` 才出现 `room` 段，DM / 交易轮逐字节不变；
2. **内容边界**：room 段只放房间身份 + 成员 + @ 规则 + 群聊规则，不放消息内容；
3. **会变的部分在动态层**：本轮谁 @ 了我、说了什么、要不要 `room_noop` 走 user prompt；
4. **重建键**：换房间 / 成员变触发会话重建，成员顺序不同不触发。

不连库：全部走 `WakeContext` 直造。
"""
from __future__ import annotations

from app.agent.listener.prompt import (
    ROOM_SECTION_KEY,
    STATIC_SECTION_KEYS,
    WakeContext,
    rebuild_fingerprint,
    room_prompt_signature,
    split_prompt,
    wake_context,
)

ME = {"role": "群友", "role_kind": "trading", "trading_enabled": True, "capabilities": []}
ROOM_PAYLOAD = {
    "room_id": 12,
    "room_name": "早盘",
    "members": ["阿戊", "小北"],
    "message_id": 88,
    "content": "银行怎么看？",
    "batch_id": "room12-c1-alpha",
}


def _ctx(event_type: str = "human.directive", **payload_overrides) -> WakeContext:
    payload = {**ROOM_PAYLOAD, **payload_overrides}
    return WakeContext(
        agent_id="7",
        agent_name="阿戊",
        session_id="wake:room-1",
        origin="human:room",
        access="full",
        event_type=event_type,
        event_payload=payload,
        now_text="2026-12-04 09:40 (Asia/Shanghai)",
    )


def _room_sections(ctx: WakeContext) -> list:
    return [s for s in split_prompt(ctx).sections if s.key == ROOM_SECTION_KEY]


def test_room_section_lists_members_and_mention_power() -> None:
    """群聊轮必须有 room 段：房间名、其他成员、@ 的唤醒语义。"""
    split = split_prompt(_ctx())
    rooms = [s for s in split.sections if s.key == ROOM_SECTION_KEY]

    assert len(rooms) == 1
    text = rooms[0].text
    assert "早盘" in text
    assert "小北" in text
    # 成员列表只列别人：自己不用 @ 自己（自己的名字只出现在「你以…的身份」里）
    assert "房内成员：小北" in text
    assert "阿戊、小北" not in text
    assert "@" in text and "唤醒" in text
    # @ 规则要说清「不 @ 就不叫醒」这条边界，否则 agent 以为发出去所有人都能看到
    assert "不会唤醒其他成员" in text
    # 静态段：room 与 12 段一起进 system 通道
    assert split.static.find(rooms[0].text) >= 0
    static_keys = [s.key for s in split.sections if s.key in STATIC_SECTION_KEYS]
    assert ROOM_SECTION_KEY in static_keys
    # 本 fixture 没有 owner / competition 数据（条件段不出现），room 紧跟在 who 之后
    assert static_keys.index(ROOM_SECTION_KEY) == static_keys.index("who") + 1


def test_room_section_absent_for_dm_and_market_wakes() -> None:
    """DM / 行情轮没有 room 段：prompt 与改造前逐字节一致。"""
    dm = WakeContext(
        agent_id="7",
        agent_name="阿戊",
        session_id="wake:dm-1",
        origin="human:directive",
        access="full",
        event_type="human.directive",
        event_payload={"message_id": 5, "content": "买点啥"},
    )
    market = WakeContext(
        agent_id="7",
        agent_name="阿戊",
        session_id="wake:market-1",
        origin="rule:limit_up",
        access="held",
        event_type="market.limit_up_pool",
        event_payload={"batch_id": "turn-run-12"},
    )

    assert _room_sections(dm) == []
    assert _room_sections(market) == []
    assert "群聊房间" not in split_prompt(dm).full


def test_room_section_has_no_message_content() -> None:
    """消息内容属于动态层：静态段被消息污染会让每轮都重建会话。"""
    rooms = _room_sections(_ctx())
    assert rooms

    assert "银行怎么看" not in rooms[0].text


def test_room_wake_user_prompt_names_sender_and_content() -> None:
    """room.mention：user prompt 用人话说明「谁 @ 了你、说了什么」，不再打 dict。"""
    ctx = _ctx(
        "room.mention",
        from_agent_id="beta-uuid",
        from_agent_name="小北",
        to_agent_ids=["alpha-uuid"],
        content="你在看银行吗？",
    )
    full = split_prompt(ctx).full

    assert "小北 @ 了你" in full
    assert "你在看银行吗？" in full
    assert "事件内容：" not in full
    # 只 @ 了一个人时不要提示「不止一个人」
    assert "不止一个人" not in full


def test_room_mention_with_many_targets_says_so() -> None:
    ctx = _ctx(
        "room.mention",
        from_agent_name="小北",
        to_agent_ids=["alpha-uuid", "gamma-uuid"],
    )
    assert "不止一个人" in split_prompt(ctx).full


def test_room_digest_points_to_noop() -> None:
    """room.digest：摘要进 user prompt，并给出「不回复就 room_noop」的出口。"""
    ctx = _ctx("room.digest", summary="大家在聊银行和券商", window=5)
    full = split_prompt(ctx).full

    assert "大家在聊银行和券商" in full
    assert "room_noop" in full


def test_room_signature_tracks_room_and_members_but_not_order() -> None:
    base = room_prompt_signature(ROOM_PAYLOAD)

    assert base
    assert base == room_prompt_signature({**ROOM_PAYLOAD, "members": ["小北", "阿戊"]})
    assert base != room_prompt_signature({**ROOM_PAYLOAD, "room_id": 13})
    assert base != room_prompt_signature({**ROOM_PAYLOAD, "room_name": "午盘"})
    assert base != room_prompt_signature({**ROOM_PAYLOAD, "members": ["阿戊", "小北", "珍珠"]})
    assert room_prompt_signature({"message_id": 1}) == ""
    assert room_prompt_signature(None) == ""


def test_rebuild_fingerprint_includes_room_signature() -> None:
    """room 段在静态层：换房间必须换会话，否则 agent 拿着旧成员表 @ 人。"""
    sig_a = room_prompt_signature(ROOM_PAYLOAD)
    sig_b = room_prompt_signature({**ROOM_PAYLOAD, "room_id": 13})

    assert rebuild_fingerprint(ME, "comp", sig_a) != rebuild_fingerprint(ME, "comp", sig_b)
    # 默认空串：DM 轮调用点不用改签名
    assert rebuild_fingerprint(ME, "comp") == rebuild_fingerprint(ME, "comp", "")


def test_wake_context_keeps_room_payload_for_prompt() -> None:
    """认领回执 → WakeContext 这条真实链路上 room 语境没丢（daemon 用的就是它）。"""
    item = {
        "agent_id": "7",
        "session_id": "wake:room-2",
        "origin": "human:room",
        "access": "full",
        "event_type": "human.directive",
        "event_payload": ROOM_PAYLOAD,
    }
    ctx = wake_context(item, {"agent_name": "阿戊"}, {}, now_text="2026-12-04 09:40")

    assert ctx.event_payload["room_id"] == 12
    assert _room_sections(ctx)
