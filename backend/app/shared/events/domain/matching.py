"""订阅匹配（唯一实现）：`publish` 与后台「重放」共用。

发布是「新事件该唤醒谁」，后台重放是「既有事件该唤醒谁」——同一条判定。两份各写一遍
必然漂移（新增一个 `where` 算子只改一处，重放就开始投给不该投的人），所以匹配规则
（`match_type` + `where` + `target_agent_id` 定向 + 回灌防护）只在这里存在。

纯领域逻辑，零框架依赖：`catalog.match_type` 是通配规则，事件与订阅都是领域模型。
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import replace
from datetime import datetime
from enum import StrEnum
from functools import lru_cache
from typing import Any
from uuid import UUID

from app.shared.events.domain.catalog import EVENT_SEVERITY, match_type
from app.shared.events.domain.models import EventRecord, WakePolicyRecord
from app.shared.kernel.uuid_values import optional_uuid

# 回灌防护窗口（`security.md` §四：agent 自激）
REFLOW_GUARD_SECONDS = 60

# 订阅清单的探针事件来源：既不是 `rule` 也不是 `agent:{id}`，
# 回灌防护（`is_reflow`）因此不会误伤任何一条订阅。
PROBE_ORIGIN = "admin:subscription-probe"

#: 订阅预算里的严重度上限键（`wake_policy.budget.max_severity`，0–2，缺省 = 不过滤）。
SEVERITY_CAP_KEY = "max_severity"

# --- `where` 正则的防 ReDoS 上限 --------------------------------------------------
# 发布链路是同步的：一条回溯爆炸的正则会把整个事件匹配/发布卡死，所以正则能力
# 必须带硬上限。标准库 `re` 没有 timeout，这里用「模式长度 + 文本截断 + 危险结构
# 静态拒绝」三重限制（判定是保守近似，见 `_has_redos_risk`）。
#: 正则模式长度上限（字符）。
MAX_REGEX_PATTERN_LENGTH = 256
#: 单段待匹配文本的截断长度（字符）：资讯 payload 的正文摘要本身就截到 200 字，
#: 512 足够覆盖标题/摘要/来源，又不会让回溯在有界文本上跑太久。
MAX_REGEX_TEXT_LENGTH = 512
#: `contains` 子串长度上限（字符）：再长的子串几乎不可能命中，直接拒。
MAX_CONTAINS_LENGTH = 256
#: 文本字段递归展开的最大深度（`topics` 是 `{"sectors": [{"name": ...}]}` 这种嵌套结构）。
_TEXT_WALK_DEPTH = 3


def _has_redos_risk(pattern: str) -> bool:
    """静态识别回溯爆炸的高危结构：被量词修饰的分组里还有量词 / 备选分支 / 反向引用。

    `(a+)+` / `(a*)*` / `(.+)+` / `(a|aa)+` 都会指数回溯。正则语言的「回溯次数」
    本身不可静态判定，这里做保守的语法近似：宁可拒绝一个能用但可疑的模式，也不让
    发布链路卡死。字符类里的量词是字面量，跳过；转义字符不参与结构判断。
    """
    stack: list[tuple[bool, bool]] = []  # 每层分组：(组内顶层有量词, 组内顶层有备选)
    i, n = 0, len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            nxt = pattern[i + 1] if i + 1 < n else ""
            if nxt in "123456789":  # 反向引用可以和量词组合出超线性回溯，直接拒
                return True
            i += 2
            continue
        if ch == "[":
            i += 1
            if i < n and pattern[i] == "^":
                i += 1
            if i < n and pattern[i] == "]":  # `[]]` 里的 `]` 是字面量
                i += 1
            while i < n and pattern[i] != "]":
                if pattern[i] == "\\":
                    i += 1
                i += 1
            i += 1
            continue
        if ch == "(":
            i += 1
            if i < n and pattern[i] == "?":
                i += 1
                if i < n and pattern[i] == "P":
                    if i + 1 < n and pattern[i + 1] == "=":  # `(?P=name)` 命名反向引用
                        return True
                    close = pattern.find(">", i)
                    i = n if close == -1 else close + 1
                elif i < n and pattern[i] == "<":
                    i += 1
                    if i < n and pattern[i] in "=!":
                        i += 1  # 定长后顾 `(?<=` / `(?<!`
                    else:
                        close = pattern.find(">", i)  # `(?<name>` 命名分组
                        i = n if close == -1 else close + 1
                elif i < n and pattern[i] in "=!:>":
                    i += 1
            stack.append((False, False))
            continue
        if ch == "|":
            if stack:
                stack[-1] = (stack[-1][0], True)
            i += 1
            continue
        if ch == ")":
            inner_quant, inner_alt = stack.pop() if stack else (False, False)
            quantified = i + 1 < n and pattern[i + 1] in "*+?{"
            if quantified and (inner_quant or inner_alt):
                return True
            if stack:
                parent_quant, parent_alt = stack[-1]
                stack[-1] = (
                    parent_quant or inner_quant or quantified,
                    parent_alt or inner_alt,
                )
            i += 1
            continue
        if ch in "*+?":
            if stack:
                stack[-1] = (True, stack[-1][1])
            i += 1
            continue
        if ch == "{":
            # 不是所有 `{` 都是量词（非法量词会被 re.compile 拒），这里一律当量词偏保守。
            if stack:
                stack[-1] = (True, stack[-1][1])
            i += 1
            continue
        i += 1
    return False


@lru_cache(maxsize=256)
def _compile_where_regex(pattern: str, ignorecase: bool) -> re.Pattern[str]:
    """编译 `where` 正则；超长 / 高危结构 / 语法错误统一抛 `ValueError`。

    校验入口（`check_where_regex`）与匹配入口共用这一份，保证「校验通过 = 匹配可用」。
    """
    if len(pattern) > MAX_REGEX_PATTERN_LENGTH:
        raise ValueError(f"where 正则不能超过 {MAX_REGEX_PATTERN_LENGTH} 字符")
    if _has_redos_risk(pattern):
        raise ValueError(
            "where 正则含高危结构（嵌套量词 / 量词修饰的备选分支 / 反向引用），"
            "可能回溯爆炸，请拆开改写"
        )
    try:
        return re.compile(pattern, re.IGNORECASE if ignorecase else 0)
    except re.error as exc:
        raise ValueError(f"where 正则非法：{exc}") from exc


def check_where_regex(pattern: str) -> None:
    """写订阅时的正则校验：超长 / 高危 / 编译失败都抛 `ValueError`。

    **必须拒绝而不是静默降级**——降级成「不过滤」会让用户以为过滤生效、实际全量
    透传，比报错危险得多。类型检查在调用方（payload 里可能不是字符串）。
    """
    _compile_where_regex(pattern, False)


def _iter_text_values(value: Any, depth: int = 0) -> Iterator[str]:
    """递归取 payload 字段里的文本值：字符串本身、字符串数组、`topics` 这类嵌套对象。"""
    if isinstance(value, str):
        yield value
    elif depth >= _TEXT_WALK_DEPTH:
        return
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_text_values(item, depth + 1)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _iter_text_values(item, depth + 1)


def _regex_matches(actual: Any, pattern: Any, ignorecase: bool) -> bool:
    """对文本字段做 `re.search` 部分匹配；非字符串字段 / 坏模式一律不匹配（fail-closed）。"""
    if not isinstance(pattern, str):
        return False
    try:
        compiled = _compile_where_regex(pattern, ignorecase)
    except ValueError:
        # 校验在前；走到这里说明订阅行绕过校验写进了库（手工改库），宁可漏唤醒也不透传。
        return False
    return any(
        compiled.search(text[:MAX_REGEX_TEXT_LENGTH])
        for text in _iter_text_values(actual)
    )


def _contains_matches(actual: Any, needle: Any, ignorecase: bool) -> bool:
    """子串匹配；`ignorecase` 用 `casefold` 比较（中文本无大小写，主要给英文关键词）。"""
    if not isinstance(needle, str):
        return False
    if ignorecase:
        folded = needle.casefold()
        return any(folded in text.casefold() for text in _iter_text_values(actual))
    return any(needle in text for text in _iter_text_values(actual))


class MatchOutcome(StrEnum):
    """一次订阅匹配的结论。拆开「不匹配」的原因，后台重放要能说清为什么没投。"""

    MATCH = "match"
    UNSUBSCRIBED = "unsubscribed"  # type / where 不匹配
    TARGETED_AWAY = "targeted_away"  # 定向事件投给了别人
    REFLOW = "reflow"  # agent 自己发的事件，60 秒内不回灌给它自己
    SEVERITY_CAPPED = "severity_capped"  # 事件级别比订阅的 max_severity 更低优先（更吵）


def where_matches(payload: dict[str, Any], where: dict[str, Any]) -> bool:
    """`where` 过滤。

    值语法（同一字段的多个条件同时成立，与历史行为一致）：

    - 等值：`{"code": "600000"}`
    - `{"in": [...]}`：值在集合内
    - `{"gte"/"lte"/"gt"/"lt": 值}`：数值/时间范围比较
    - `{"regex": "..."}`：对文本字段做 `re.search` 部分匹配（字符串、字符串数组、
      `topics` 这类嵌套对象里的文本；数值字段不匹配）。默认区分大小写。
    - `{"contains": "..."}`：子串匹配，免转义；`ignorecase` 同样适用。
    - `{"regex"/"contains": "...", "ignorecase": true}`：显式忽略大小写（英文关键词
      用；中文无大小写，默认行为不受影响）。

    `regex` 的防护见 `_compile_where_regex`：模式 ≤256 字、文本截断到 512 字、
    静态拒绝高危回溯结构；`contains` 是线性扫描，只限子串 ≤256 字。坏模式（绕过
    校验写进库）按「不匹配」处理，宁可漏唤醒也不全量透传。
    """
    for key, expected in where.items():
        actual = payload.get(key)
        if isinstance(expected, dict):
            if "in" in expected and actual not in expected["in"]:
                return False
            ignorecase = expected.get("ignorecase") is True
            for op, bound in expected.items():
                if op in ("in", "ignorecase"):
                    continue
                if op == "regex":
                    if not _regex_matches(actual, bound, ignorecase):
                        return False
                    continue
                if op == "contains":
                    if not _contains_matches(actual, bound, ignorecase):
                        return False
                    continue
                try:
                    if op == "gte" and not actual >= bound:
                        return False
                    if op == "lte" and not actual <= bound:
                        return False
                    if op == "gt" and not actual > bound:
                        return False
                    if op == "lt" and not actual < bound:
                        return False
                except TypeError:
                    return False
            continue
        if actual != expected:
            return False
    return True


def targeted_away(payload: dict[str, Any], agent_id: UUID) -> bool:
    """payload 带 `target_agent_id` 时是定向事件，只投给指定 agent。"""
    target = payload.get("target_agent_id")
    if target is None:
        return False
    return optional_uuid(target) != agent_id


def severity_cap(budget: dict[str, Any]) -> int | None:
    """读订阅的 `max_severity`；脏值 / 缺省返回 None（= 不过滤，不因坏配置吞事件）。

    只认 `0–2` 的整数：`True`/`False` 虽然 `isinstance(int)` 成立，但不是级别。
    """
    value = budget.get(SEVERITY_CAP_KEY)
    if type(value) is not int or not 0 <= value <= 2:
        return None
    return value


def is_reflow(policy: WakePolicyRecord, event: EventRecord, now: datetime) -> bool:
    """agent 自己发的事件 60 秒内不回灌给同一 agent。"""
    if event.origin != f"agent:{policy.agent_id}":
        return False
    return (now - event.created_at).total_seconds() < REFLOW_GUARD_SECONDS


def match_subscription(
    policy: WakePolicyRecord, event: EventRecord, *, now: datetime
) -> MatchOutcome:
    """该订阅是否该因这条事件被唤醒（发布与重放的唯一判定）。"""
    if not any(match_type(pattern, event.type) for pattern in policy.subscribe_on):
        return MatchOutcome.UNSUBSCRIBED
    if policy.subscribe_where and not where_matches(event.payload, policy.subscribe_where):
        return MatchOutcome.UNSUBSCRIBED
    # 级别上限是订阅自己的噪音闸：比上限更吵的事件照旧落库，只是不叫醒这个 agent。
    # 本仓库 severity 数值越小越紧急（0=P0 / 1=P1 / 2=P2），`max_severity` 取数值上限：
    # 设 1 保留 P0+P1、丢 P2；设 0 只留 P0。P0（severity=0）对任何合法上限都 <=，永远保留。
    cap = severity_cap(policy.budget)
    if cap is not None and event.severity > cap:
        return MatchOutcome.SEVERITY_CAPPED
    if targeted_away(event.payload, policy.agent_id):
        return MatchOutcome.TARGETED_AWAY
    if is_reflow(policy, event, now):
        return MatchOutcome.REFLOW
    return MatchOutcome.MATCH


def matched_pattern(policy: WakePolicyRecord, event_type: str) -> str | None:
    """`on` 里命中该事件类型的那个 pattern；没命中返回 None。

    后台闭环视图要显示「命中的是 `market.*` 还是精确类型」，通配规则仍然只有
    `catalog.match_type` 一份，这里只是把命中的那一条找出来给界面用。
    """
    return next(
        (pattern for pattern in policy.subscribe_on if match_type(pattern, event_type)),
        None,
    )


def subscription_covers(
    policy: WakePolicyRecord, event_type: str, *, now: datetime
) -> bool:
    """该订阅的 `on` 是否覆盖 `event_type`（后台「谁订阅了 X」的唯一判定）。

    复用 `match_subscription`，不另写一份通配规则——`market.*` 展开成什么类型
    只有一处能回答。两个维度刻意对不齐：

    - `where` 是「这类事件里只投符合条件的那部分」，条件要落在**具体事件的 payload**
      上；清单页只有类型、没有那条事件，所以探针把 `where` 抹掉，条件本身随订阅
      原样返回给管理员自己判断（否则带 `where` 的订阅会被静默藏起来）。
    - 定向 / 回灌防护同样依赖 payload 与 origin，探针的 `{}` + `PROBE_ORIGIN`
      让它们恒为 False。
    - `max_severity` 依赖**具体事件**的 severity，而清单页只有类型；探针把上限也
      抹掉，否则「订了 P2 类型、上限设 1」会被误报成「没订阅」。
    """
    probe = EventRecord(
        id=0,
        type=event_type,
        severity=EVENT_SEVERITY.get(event_type, 2),
        subject_type="probe",
        subject_id="",
        payload={},
        dedupe_key="",
        origin=PROBE_ORIGIN,
        trace_id="",
        as_of=now,
        created_at=now,
    )
    probe_budget = {
        key: value for key, value in policy.budget.items() if key != SEVERITY_CAP_KEY
    }
    return (
        match_subscription(
            replace(policy, subscribe_where={}, budget=probe_budget), probe, now=now
        )
        is MatchOutcome.MATCH
    )


def expand_patterns(patterns: Iterable[str]) -> list[str]:
    """把订阅里的通配展开成注册表里真实存在的事件类型（保持 `catalog` 顺序）。

    `market.*` 到底覆盖哪些类型只能由 `EVENT_SEVERITY` 回答，后端展开给前端看，
    前端不硬编类型全集。
    """
    wanted = list(patterns)
    return [
        event_type
        for event_type in EVENT_SEVERITY
        if any(match_type(pattern, event_type) for pattern in wanted)
    ]
