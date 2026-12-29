"""承诺 reason code → 用户可读中文（展示层用；判定只看 code）。

新 code 忘了配文案时回退成 code 本身——宁可露出机器码，也不编一句听起来像结论的话。
"""
from __future__ import annotations

from app.agent.domain import commitment as c

REASON_TEXT: dict[str, str] = {
    c.REASON_SCHEDULING_INVALID: "承诺定义不成立，未排程",
    c.REASON_SCHEDULING_TOOL_NOT_AUTHORIZED: "引用了未授权的工具，未排程",
    c.REASON_SCHEDULING_NOT_PERSISTED: "没有落库的议程行，不能算已安排",
    c.REASON_SCHEDULING_VERBAL_ONLY: "只是口头答应，没有排程",
    c.REASON_SCHEDULING_FILE_ONLY: "只写进了文件，没有排程",
    c.REASON_SCHEDULING_MISSING_AGENDA_ID: "回执里没有议程 ID",
    c.REASON_SCHEDULING_CADENCE_MISMATCH: "回执节奏与承诺不一致",
    c.REASON_SCHEDULING_TRIGGER_UNVERIFIED: "回执没有可核对的触发时点",
    c.REASON_SCHEDULING_TRIGGER_MISMATCH: "回执时点与承诺不一致",
    c.REASON_SCHEDULING_TRIGGER_NOT_TRADING: "触发时点不是交易日",
    c.REASON_SCHEDULING_NEXT_TRIGGER_NOT_TRADING: "下一次触发不在交易日",
    c.REASON_SCHEDULING_NO_NEXT_TRIGGER: "下一次触发已经过期",
    c.REASON_SCHEDULING_ALREADY_DUE: "报备的下一次触发已经到点",
    c.REASON_FULFILLED: "已核验执行",
    c.REASON_PARTIAL: "部分要求已执行",
    c.REASON_NOT_DUE: "还没到执行时点",
    c.REASON_DUE: "已到执行时点",
    c.REASON_NEAR_DEADLINE: "接近截止时间",
    c.REASON_EXPIRED: "已过执行窗口",
    c.REASON_CANCELED: "已取消",
    c.REASON_SUPERSEDED: "已被新的承诺替代",
    c.REASON_IDENTITY_MISMATCH: "承诺实例与当前记录不匹配",
    c.REASON_TOOL_NOT_AUTHORIZED: "引用了未授权的工具",
    c.REASON_NO_WAKE: "这一次没有产生唤醒",
    c.REASON_NO_RUN: "唤醒没有对应的运行",
    c.REASON_WAKE_TRACE_UNAVAILABLE: "唤醒轨迹不可用，无法核实",
    c.REASON_TOOL_TRACE_UNAVAILABLE: "工具轨迹不可用，无法核实",
    c.REASON_ARTIFACT_TRACE_UNAVAILABLE: "产物轨迹不可用，无法核实",
    c.REASON_LISTENER_OFFLINE: "执行端离线，无法核实",
    c.REASON_TRIGGER_DELIVERED_LATE: "唤醒投递晚于截止",
    c.REASON_RUN_OUTSIDE_WINDOW: "有同一触发的运行落在执行窗口外",
    c.REASON_RUN_RUNNING: "本轮仍在运行",
    c.REASON_RUN_FAILED: "本轮运行失败",
    c.REASON_RUN_TIMEOUT: "本轮运行超时",
    c.REASON_RUN_BLOCKED: "本轮运行被阻塞",
    c.REASON_RETRY_EXHAUSTED: "重试次数已用尽",
    c.REASON_TOOL_NOT_CALLED: "没有调用要求的工具",
    c.REASON_TOOL_RESULT_MISSING: "工具调用没有返回结果",
    c.REASON_TOOL_FAILED: "工具调用失败",
    c.REASON_TOOL_NOT_FOUND: "工具不存在",
    c.REASON_TOOL_NO_DATA: "工具没有取到数据",
    c.REASON_TOOL_TIMEOUT: "工具调用超时",
    c.REASON_TOOL_OFFLINE: "工具调用时执行端离线",
    c.REASON_TOOL_FORBIDDEN: "工具调用没有权限",
    c.REASON_DATA_AS_OF_MISSING: "工具结果没有数据时点",
    c.REASON_DATA_NOT_IN_WINDOW: "工具数据不在承诺的数据窗内",
    c.REASON_ARTIFACT_MISSING: "没有找到要求的产物",
    c.REASON_ARTIFACT_NOT_IN_WINDOW: "产物不在本次执行窗口内",
    c.REASON_AGENDA_DONE: "议程已被关闭",
    c.REASON_AGENDA_DONE_NOT_SUFFICIENT: "关闭议程本身不足以证明执行",
    c.REASON_CLAIM_UNVERIFIED: "只有自述，没有执行证据",
    c.REASON_SILENT_SKIP: "本轮结束了但没有调用要求的工具",
    c.REASON_INVALID_DEFINITION: "承诺定义不成立",
    c.REASON_OCCURRENCE_MISMATCH: "到期实例与承诺不匹配",
}

STATUS_TEXT: dict[str, str] = {
    "pending": "未到期",
    "due": "待执行",
    "due_soon": "即将截止",
    "fulfilled": "已核验执行",
    "partial": "部分完成",
    "failed": "执行失败",
    "unproven": "无法核实",
    "missed": "已错过",
    "canceled": "已取消",
    "superseded": "已替代",
    "declared_done": "自称完成（未核验）",
    "invalid": "记录异常",
}


def reason_text(code: str) -> str:
    return REASON_TEXT.get(code, code)


def status_text(status: str) -> str:
    return STATUS_TEXT.get(status, status)
