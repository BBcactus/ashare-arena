"""唤醒分布诊断：谁在什么时候被唤醒、盘后为什么安静、预算与时长是否撞墙。

用法（在 `backend/` 下，只读、可重复跑）：

    .venv/Scripts/python.exe -m scripts.diagnose_wakes
    .venv/Scripts/python.exe -m scripts.diagnose_wakes --days 14

输出七节文本表：环境概览 / 今日按小时唤醒 / 盘后唤醒 / 盘后事件源 / 订阅现状 /
预算消耗 / 会话时长。只发 SELECT：连接后第一句 `SET TRANSACTION READ ONLY`，
写操作会被 PostgreSQL 直接拒绝，不会因为手滑改到开发库。

口径（见 `docs/agent-wake-flow.md`）：
- 「一次唤醒」= `run_record` 一行（listener 真正开跑），不是 `wake_queue` 入队行；
  入队是否真的变成唤醒，看第二节的队列行数对比。
- 「盘后」= 北京时间 15:00–24:00；「今日」= 北京时间自然日。
- `run_record.token_used` 由 listener 在 `wake/done` 回填；全 0 表示 listener 没上报，
  不代表没花 token（本轮诊断的真实结论之一）。
- 事件源缺失是**代码层**结论（有没有发布点），脚本只能给出事件计数；两者要一起看。
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.shared.infra.db import dispose_engine, session_scope

CN = ZoneInfo("Asia/Shanghai")

# 交易时段（只用于给小时桶打标签，不参与统计）


def _label_for_hour(hour: int) -> str:
    if hour < 9:
        return "盘前"
    if hour <= 11:
        return "集合竞价/早盘"
    if hour == 12:
        return "午休"
    if hour <= 14:
        return "午盘"
    if hour == 15:
        return "盘后(15:00+)"
    if hour < 23:
        return "盘后"
    return "夜间"


def _display_width(value: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in value)


def _pad(value: Any, width: int, align: str) -> str:
    text_value = "" if value is None else str(value)
    gap = max(0, width - _display_width(text_value))
    if align == "right":
        return " " * gap + text_value
    return text_value + " " * gap


def _print_table(headers: Sequence[str], rows: Iterable[Sequence[Any]], aligns: Sequence[str] | None = None) -> None:
    """按东亚字符宽度对齐的纯文本表；不引第三方依赖。"""
    rows = [list(row) for row in rows]
    aligns = list(aligns or ["left"] * len(headers))
    widths = [_display_width(str(h)) for h in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], _display_width("" if cell is None else str(cell)))
    line = "  ".join(_pad(h, w, "left") for h, w in zip(headers, widths))
    print(line)
    print("  ".join("-" * w for w in widths))
    for row in rows:
        print("  ".join(_pad(cell, w, aligns[i]) for i, (cell, w) in enumerate(zip(row, widths))))


def _print_section(title: str) -> None:
    print()
    print(f"=== {title} ===")


async def _overview(session, day_start: datetime, now_cn: datetime) -> None:
    _print_section("0. 环境概览")
    row = (
        await session.execute(
            text(
                """
                SELECT now() AS db_now,
                       current_setting('TimeZone') AS db_tz,
                       (SELECT count(*) FROM agent WHERE deleted_at IS NULL) AS agents,
                       (SELECT count(*) FROM wake_policy) AS policies
                """
            )
        )
    ).mappings().one()
    print(f"北京时间 now   : {now_cn:%Y-%m-%d %H:%M:%S} ({now_cn:%A})")
    print(f"数据库 now     : {row['db_now']}  (TimeZone={row['db_tz']})")
    print(f"今日起点(UTC)  : {day_start.astimezone(ZoneInfo('UTC')):%Y-%m-%d %H:%M:%S}")
    print(f"存活 agent     : {row['agents']}    wake_policy 行: {row['policies']}")


async def _agents(session) -> list[dict[str, Any]]:
    rows = (
        await session.execute(
            text(
                """
                SELECT id, name, role, status
                FROM agent WHERE deleted_at IS NULL ORDER BY id
                """
            )
        )
    ).mappings().all()
    return [dict(row) for row in rows]


async def _hourly(session, agents: list[dict[str, Any]], day_start: datetime, day_end: datetime) -> None:
    _print_section("1. 今日唤醒按小时分布（run_record.started_at，北京时间）")
    rows = (
        await session.execute(
            text(
                """
                SELECT agent_id,
                       EXTRACT(hour FROM started_at AT TIME ZONE 'Asia/Shanghai')::int AS hr,
                       count(*) AS n
                FROM run_record
                WHERE started_at >= :day_start AND started_at < :day_end
                GROUP BY 1, 2
                """
            ),
            {"day_start": day_start, "day_end": day_end},
        )
    ).mappings().all()
    by_agent: dict[int, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    for row in rows:
        by_agent[row["agent_id"]][row["hr"]] = row["n"]

    names = [agent["name"] for agent in agents]
    headers = ["小时", "时段", *names, "合计"]
    table: list[list[Any]] = []
    totals = [0] * len(agents)
    for hour in range(24):
        cells = [f"{hour:02d}:00", _label_for_hour(hour)]
        subtotal = 0
        for index, agent in enumerate(agents):
            value = by_agent[agent["id"]].get(hour, 0)
            totals[index] += value
            subtotal += value
            cells.append(value or "·")
        cells.append(subtotal or "·")
        table.append(cells)
    table.append(["合计", "", *[total or "·" for total in totals], sum(totals) or "·"])
    _print_table(headers, table, ["left", "left", *["right"] * (len(agents) + 1)])

    queued = (
        await session.execute(
            text(
                """
                SELECT agent_id, count(*) AS n
                FROM wake_queue
                WHERE created_at >= :day_start AND created_at < :day_end
                GROUP BY 1
                """
            ),
            {"day_start": day_start, "day_end": day_end},
        )
    ).mappings().all()
    queue_by_agent = {row["agent_id"]: row["n"] for row in queued}
    runs = (
        await session.execute(
            text(
                """
                SELECT agent_id, count(*) AS n, count(DISTINCT session_id) AS sessions
                FROM run_record
                WHERE started_at >= :day_start AND started_at < :day_end
                GROUP BY 1
                """
            ),
            {"day_start": day_start, "day_end": day_end},
        )
    ).mappings().all()
    run_by_agent = {row["agent_id"]: row for row in runs}
    print()
    _print_table(
        ["agent", "入队 wake_queue", "去重唤醒会话", "开跑次数", "重跑（超时/重试）"],
        [
            [
                agent["name"],
                queue_by_agent.get(agent["id"], 0),
                (run_by_agent.get(agent["id"]) or {}).get("sessions", 0),
                (run_by_agent.get(agent["id"]) or {}).get("n", 0),
                (run_by_agent.get(agent["id"]) or {}).get("n", 0)
                - (run_by_agent.get(agent["id"]) or {}).get("sessions", 0),
            ]
            for agent in agents
        ],
        ["left", "right", "right", "right", "right"],
    )
    print("注：入队 → 去重会话 的差额是合并/未认领；去重会话 → 开跑次数 的差额是同一次唤醒重跑。")


async def _post_market(
    session,
    agents: list[dict[str, Any]],
    day_start: datetime,
    day_end: datetime,
    days: int,
) -> None:
    _print_section("2. 盘后唤醒（今日 15:00 之后 + 历史最后唤醒）")
    pm_start = datetime.combine(day_start.astimezone(CN).date(), time(15, 0), CN)
    rows = (
        await session.execute(
            text(
                """
                SELECT agent_id, count(*) AS n, max(started_at) AS last_start
                FROM run_record
                WHERE started_at >= :pm_start AND started_at < :day_end
                GROUP BY 1
                """
            ),
            {"pm_start": pm_start, "day_end": day_end},
        )
    ).mappings().all()
    pm = {row["agent_id"]: row for row in rows}
    last_rows = (
        await session.execute(
            text("SELECT agent_id, max(started_at) AS last_start FROM run_record GROUP BY 1")
        )
    ).mappings().all()
    last_all = {row["agent_id"]: row["last_start"] for row in last_rows}

    def _cn(value: datetime | None) -> str:
        return value.astimezone(CN).strftime("%m-%d %H:%M:%S") if value else "—"

    table = []
    for agent in agents:
        row = pm.get(agent["id"])
        table.append(
            [
                agent["name"],
                row["n"] if row else 0,
                _cn(row["last_start"]) if row else "—",
                _cn(last_all.get(agent["id"])),
            ]
        )
    _print_table(["agent", "今日盘后唤醒", "今日最后唤醒", "历史最后唤醒"], table, ["left", "right", "left", "left"])

    post_rows = (
        await session.execute(
            text(
                """
                SELECT r.agent_id, r.session_id, r.origin, r.access, r.state, r.outcome,
                       r.started_at, e.type AS event_type
                FROM run_record r
                LEFT JOIN wake_queue q ON q.id::text = split_part(r.session_id, ':', 2)
                LEFT JOIN event e ON e.id = q.event_id
                WHERE r.started_at >= :pm_start AND r.started_at < :day_end
                ORDER BY r.started_at
                """
            ),
            {"pm_start": pm_start, "day_end": day_end},
        )
    ).mappings().all()
    print()
    print(f"今日 15:00–24:00 的唤醒明细：{len(post_rows)} 条")
    if post_rows:
        _print_table(
            ["agent_id", "session", "时刻", "来源", "权限", "状态", "结果", "触发事件"],
            [
                [
                    row["agent_id"],
                    row["session_id"],
                    row["started_at"].astimezone(CN).strftime("%H:%M:%S"),
                    row["origin"],
                    row["access"],
                    row["state"],
                    row["outcome"] or "—",
                    row["event_type"] or "—",
                ]
                for row in post_rows
            ],
        )

    history = (
        await session.execute(
            text(
                """
                SELECT (started_at AT TIME ZONE 'Asia/Shanghai')::date AS d, count(*) AS n
                FROM run_record
                WHERE started_at >= :since
                  AND (started_at AT TIME ZONE 'Asia/Shanghai')::time >= time '15:00'
                GROUP BY 1 ORDER BY 1 DESC
                """
            ),
            {"since": day_start - timedelta(days=days)},
        )
    ).mappings().all()
    print()
    print(f"近 {days} 天每天 15:00 后的唤醒次数：")
    _print_table(["交易日", "盘后唤醒"], [[row["d"], row["n"]] for row in history], ["left", "right"])


async def _event_sources(session, day_start: datetime, day_end: datetime, days: int) -> None:
    _print_section("3. 盘后事件源（事件是唤醒的上游；没有事件就一定没有唤醒）")
    today = (
        await session.execute(
            text(
                """
                SELECT type, count(*) AS n, min(created_at) AS first_at, max(created_at) AS last_at
                FROM event
                WHERE created_at >= :day_start AND created_at < :day_end
                GROUP BY 1 ORDER BY 2 DESC, 1
                """
            ),
            {"day_start": day_start, "day_end": day_end},
        )
    ).mappings().all()
    print("今日事件类型（全部）：")
    _print_table(
        ["事件类型", "条数", "最早", "最晚"],
        [
            [
                row["type"],
                row["n"],
                row["first_at"].astimezone(CN).strftime("%H:%M:%S"),
                row["last_at"].astimezone(CN).strftime("%H:%M:%S"),
            ]
            for row in today
        ],
        ["left", "right", "left", "left"],
    )

    pm_start = datetime.combine(day_start.astimezone(CN).date(), time(15, 0), CN)
    pm_today = (
        await session.execute(
            text(
                """
                SELECT type, count(*) AS n
                FROM event
                WHERE created_at >= :pm_start AND created_at < :day_end
                GROUP BY 1 ORDER BY 2 DESC, 1
                """
            ),
            {"pm_start": pm_start, "day_end": day_end},
        )
    ).mappings().all()
    print()
    print(f"今日 15:00 后事件：{sum(row['n'] for row in pm_today)} 条")
    if pm_today:
        _print_table(["事件类型", "条数"], [[row["type"], row["n"]] for row in pm_today], ["left", "right"])

    since = day_start - timedelta(days=days)
    recent_pm = (
        await session.execute(
            text(
                """
                SELECT (created_at AT TIME ZONE 'Asia/Shanghai')::date AS d, type, count(*) AS n
                FROM event
                WHERE created_at >= :since
                  AND (created_at AT TIME ZONE 'Asia/Shanghai')::time >= time '15:00'
                GROUP BY 1, 2 ORDER BY 1 DESC, 3 DESC
                """
            ),
            {"since": since},
        )
    ).mappings().all()
    print()
    print(f"近 {days} 天 15:00 后事件（按日 × 类型）：")
    _print_table(
        ["日期", "事件类型", "条数"],
        [[row["d"], row["type"], row["n"]] for row in recent_pm],
        ["left", "left", "right"],
    )

    schedule = (
        await session.execute(
            text(
                """
                SELECT count(*) AS n, max(created_at) AS last_at
                FROM event WHERE type LIKE 'schedule.%'
                """
            )
        )
    ).mappings().one()
    print()
    print(
        "schedule.* 事件（全表）："
        f"{schedule['n']} 条，最后一条 "
        + (schedule["last_at"].astimezone(CN).strftime("%Y-%m-%d %H:%M:%S") if schedule["last_at"] else "—")
    )
    print("→ 若为 0：平台没有任何 schedule.* 发布点，盘后只能靠 agenda / 人工 / 零星行情事件。")


async def _subscriptions(session, agents: list[dict[str, Any]], day_start: datetime, days: int) -> None:
    _print_section("4. 订阅现状与「盘后会不会产事件」")
    rows = (
        await session.execute(
            text(
                """
                SELECT p.agent_id, a.name,
                       p."on" AS subscribe_on, p."where" AS subscribe_where,
                       p.priority, p.budget
                FROM wake_policy p LEFT JOIN agent a ON a.id = p.agent_id
                ORDER BY p.agent_id
                """
            )
        )
    ).mappings().all()
    for row in rows:
        on = list(row["subscribe_on"] or [])
        wildcards = [item for item in on if item.endswith(".*")]
        print(f"\nagent {row['agent_id']} {row['name'] or '（行已不存在）'}  priority={row['priority']}")
        print(f"  订阅 {len(on)} 条，其中通配 {len(wildcards)} 条：{', '.join(wildcards) or '无'}")
        print(f"  where={row['subscribe_where'] or {}}  budget={row['budget'] or {}}")

    since = day_start - timedelta(days=days)
    domains = (
        await session.execute(
            text(
                """
                SELECT split_part(type, '.', 1) AS domain, count(*) AS n
                FROM event
                WHERE created_at >= :since
                  AND (created_at AT TIME ZONE 'Asia/Shanghai')::time >= time '15:00'
                GROUP BY 1 ORDER BY 2 DESC, 1
                """
            ),
            {"since": since},
        )
    ).mappings().all()
    domain_counts = {row["domain"]: row["n"] for row in domains}
    universe = sorted(
        {item.split(".", 1)[0] for row in rows for item in (row["subscribe_on"] or [])}
    )
    print()
    print(f"近 {days} 天 15:00 后产事件的域（订阅通配 `域.*` 是否能覆盖）：")
    _print_table(
        ["域", "盘后事件数", "哪些 agent 的订阅覆盖该域"],
        [
            [
                domain,
                domain_counts.get(domain, 0),
                ", ".join(
                    str(row["agent_id"])
                    for row in rows
                    if any(
                        item == f"{domain}.*" or item.startswith(f"{domain}.")
                        for item in (row["subscribe_on"] or [])
                    )
                )
                or "无",
            ]
            for domain in universe
        ],
        ["left", "right", "left"],
    )
    print("\n注：域有事件但没人订阅 = 触发者问题；域根本没有盘后事件 = 事件源问题。")


async def _budget(session, agents: list[dict[str, Any]], day_start: datetime, day_end: datetime) -> None:
    _print_section("5. 预算消耗（今日）")
    tokens = (
        await session.execute(
            text(
                """
                SELECT agent_id, coalesce(sum(token_used), 0) AS tokens, count(*) AS runs,
                       count(*) FILTER (WHERE coalesce(token_used, 0) > 0) AS runs_with_tokens
                FROM run_record
                WHERE started_at >= :day_start AND started_at < :day_end
                GROUP BY 1
                """
            ),
            {"day_start": day_start, "day_end": day_end},
        )
    ).mappings().all()
    token_by_agent = {row["agent_id"]: row for row in tokens}
    wakes = (
        await session.execute(
            text(
                """
                SELECT agent_id, count(*) AS n
                FROM wake_queue
                WHERE created_at >= :day_start AND created_at < :day_end
                GROUP BY 1
                """
            ),
            {"day_start": day_start, "day_end": day_end},
        )
    ).mappings().all()
    wake_by_agent = {row["agent_id"]: row["n"] for row in wakes}
    policies = {
        row["agent_id"]: row["budget"] or {}
        for row in (
            await session.execute(text("SELECT agent_id, budget FROM wake_policy"))
        ).mappings().all()
    }

    table = []
    for agent in agents:
        budget = policies.get(agent["id"], {})
        token_row = token_by_agent.get(agent["id"])
        used_tokens = int(token_row["tokens"]) if token_row else 0
        token_cap = int(budget.get("max_tokens_per_day", 0) or 0)
        used_wakes = wake_by_agent.get(agent["id"], 0)
        wake_cap = int(budget.get("max_wakes_per_day", 0) or 0)
        table.append(
            [
                agent["name"],
                used_tokens,
                token_cap or "—",
                f"{used_tokens / token_cap:.2%}" if token_cap else "—",
                used_wakes,
                wake_cap or "—",
                f"{used_wakes / wake_cap:.0%}" if wake_cap else "—",
                token_row["runs_with_tokens"] if token_row else 0,
            ]
        )
    _print_table(
        ["agent", "今日 token", "token 上限", "用量%", "今日唤醒", "唤醒上限", "用量%", "上报 token 的 run"],
        table,
        ["left", "right", "right", "right", "right", "right", "right", "right"],
    )

    stats = (
        await session.execute(
            text(
                """
                SELECT count(*) AS total,
                       count(*) FILTER (WHERE (budget->>'max_tokens_per_day')::bigint = 800000) AS at_800k,
                       count(*) FILTER (WHERE (budget->>'max_tokens_per_day')::bigint = 100000000) AS at_100m,
                       count(*) FILTER (WHERE NOT (budget ? 'max_tokens_per_day')) AS missing_token_cap
                FROM wake_policy
                """
            )
        )
    ).mappings().one()
    print()
    print(
        "wake_policy 存量："
        f"共 {stats['total']} 行，token 上限=800_000 的 {stats['at_800k']} 行，"
        f"=100_000_000 的 {stats['at_100m']} 行，缺该键的 {stats['missing_token_cap']} 行"
    )

    nonzero = (
        await session.execute(text("SELECT count(*) FROM run_record WHERE coalesce(token_used, 0) <> 0"))
    ).scalar_one()
    if nonzero == 0:
        print("⚠ run_record.token_used 全表为 0：listener 从未上报 token，token 预算目前只是配置、没有执行点。")


async def _durations(session, day_start: datetime, day_end: datetime) -> None:
    _print_section("6. 会话时长（run_record，今日）")
    summary = (
        await session.execute(
            text(
                """
                SELECT count(*) AS n,
                       percentile_cont(0.5) WITHIN GROUP (
                           ORDER BY extract(epoch FROM (ended_at - started_at))
                       ) AS p50,
                       percentile_cont(0.9) WITHIN GROUP (
                           ORDER BY extract(epoch FROM (ended_at - started_at))
                       ) AS p90,
                       max(extract(epoch FROM (ended_at - started_at))) AS max_seconds,
                       count(*) FILTER (WHERE state = 'timeout') AS timeouts,
                       count(*) FILTER (WHERE ended_at IS NULL) AS unfinished
                FROM run_record
                WHERE started_at >= :day_start AND started_at < :day_end
                """
            ),
            {"day_start": day_start, "day_end": day_end},
        )
    ).mappings().one()
    def _sec(value: Any) -> str:
        return f"{float(value):.1f}s" if value is not None else "—"

    print(
        f"n={summary['n']}  p50={_sec(summary['p50'])}  p90={_sec(summary['p90'])}  "
        f"max={_sec(summary['max_seconds'])}  timeout={summary['timeouts']}  "
        f"未结束={summary['unfinished']}"
    )
    longest = (
        await session.execute(
            text(
                """
                SELECT agent_id, session_id, state, origin, started_at, ended_at,
                       extract(epoch FROM (ended_at - started_at)) AS seconds
                FROM run_record
                WHERE started_at >= :day_start AND started_at < :day_end
                ORDER BY seconds DESC NULLS LAST
                LIMIT 8
                """
            ),
            {"day_start": day_start, "day_end": day_end},
        )
    ).mappings().all()
    print()
    _print_table(
        ["agent_id", "session", "时长(s)", "开始", "结束", "状态", "来源"],
        [
            [
                row["agent_id"],
                row["session_id"],
                f"{row['seconds']:.0f}" if row["seconds"] is not None else "—",
                row["started_at"].astimezone(CN).strftime("%H:%M:%S"),
                row["ended_at"].astimezone(CN).strftime("%H:%M:%S") if row["ended_at"] else "—",
                row["state"],
                row["origin"],
            ]
            for row in longest
        ],
        ["left", "left", "right", "left", "left", "left", "left"],
    )

    timeouts = (
        await session.execute(
            text(
                """
                SELECT agent_id, session_id, origin, started_at, ended_at,
                       extract(epoch FROM (ended_at - started_at)) AS seconds
                FROM run_record WHERE state = 'timeout'
                ORDER BY started_at DESC LIMIT 10
                """
            )
        )
    ).mappings().all()
    print()
    print("最近的 timeout 行（平台侧收尸；listener 自己的 900s 静默超时不落库）：")
    _print_table(
        ["agent_id", "session", "时长(s)", "开始", "来源"],
        [
            [
                row["agent_id"],
                row["session_id"],
                f"{row['seconds']:.0f}" if row["seconds"] is not None else "—",
                row["started_at"].astimezone(CN).strftime("%m-%d %H:%M:%S"),
                row["origin"],
            ]
            for row in timeouts
        ],
        ["left", "left", "right", "left", "left"],
    )
    print(
        "\n注：平台 `ReapTimeouts(policy=TimeoutPolicy)` 每 60s 扫一次，按任务类型分档收："
        "agent_wake 默认 6h / model_call 1h / task_run 30min，认不出类型落 "
        "`task_timeout_default_seconds`（默认 6h）；心跳 90s 过期是独立判据。"
        "分档配置见 `TASK_TIMEOUT_TIERS`（item 114）。"
    )


async def _run(*, days: int) -> int:
    now_cn = datetime.now(CN)
    day_start = datetime.combine(now_cn.date(), time.min, CN)
    day_end = day_start + timedelta(days=1)
    try:
        async with session_scope() as session:
            # 连接建立后第一句：本事务只读，误写会被 PostgreSQL 拒绝
            await session.execute(text("SET TRANSACTION READ ONLY"))
            await _overview(session, day_start, now_cn)
            agents = await _agents(session)
            await _hourly(session, agents, day_start, day_end)
            await _post_market(session, agents, day_start, day_end, days)
            await _event_sources(session, day_start, day_end, days)
            await _subscriptions(session, agents, day_start, days)
            await _budget(session, agents, day_start, day_end)
            await _durations(session, day_start, day_end)
        return 0
    finally:
        # 与查询同一事件循环释放连接池，避免 asyncpg "Event loop is closed" 噪声
        await dispose_engine()


def main() -> None:
    parser = argparse.ArgumentParser(description="唤醒分布诊断（只读）")
    parser.add_argument("--days", type=int, default=7, help="历史回看天数（默认 7）")
    args = parser.parse_args()
    try:
        sys.exit(asyncio.run(_run(days=args.days)))
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
