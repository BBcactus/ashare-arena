"""外盘指数日线读数：REST `/market/overseas` 与 MCP `overseas_get` 共用的用例。

口径（为什么这么写，见 `docs/mcp-tools.md` 行情类的 `overseas_get`）：
- **只读库 `overseas_kline`**（16:20 定时同步写入，见 `sync_extras.SyncOverseasKline`），
  请求路径不现场打东财——否则一次读接口就变成一次上游采集，盘中还会拿到半根 K 线；
- `pct_chg` 是 **ratio**（0.0203 = +2.03%），一律用 `close/prev_close - 1` 现算：
  库里 `change_pct` 的历史导入行是百分数、实时采集行是比例（差 100 倍），直接下发
  会让 agent 把 +2% 读成 +200%；
- 这是**收盘/日线级**数据。`is_final` 按各市场收盘在北京时间的位置判定（恒指 16:00 /
  日经 14:00 / 韩股 14:30 / 德英次日 00:30 / 美股次日 05:00），没定格时 `as_of`
  取采集时刻 `ingested_at`，不拿「收盘时刻」冒充已经发生的时点；
- 缺标的/缺库不报 500：该标的字段给 `null`，原因写进 `fact.gaps`。
"""
from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import date, datetime, time, timedelta

from app.marketdata.application.board_history import OVERSEAS_LABELS
from app.marketdata.domain import index_catalog
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.result import ToolResult
from app.shared.kernel.time import combine_cn, now_cn

RepoScope = Callable[[], AbstractAsyncContextManager[object]]

_OVERSEAS_DEFS = index_catalog.overseas_defs()

#: 库里配置的全部外盘/港股/期货/汇率标的（REST 缺省集合），顺序即返回顺序。
ALL_SECIDS: tuple[str, ...] = tuple(item.key for item in _OVERSEAS_DEFS)

#: 核心外盘（MCP `overseas_get` 默认一组）：道指 / 纳指100 / 标普500 / 恒生 /
#: 日经225 / 德国DAX / 英国富时100。VIX 在库里没有配置（东财 kline 不返回），跳过。
CORE_SECIDS: tuple[str, ...] = (
    "100.DJIA",
    "100.NDX",
    "100.SPX",
    "100.HSI",
    "100.N225",
    "100.GDAXI",
    "100.FTSE",
)

#: 短名/中文名 → 东财 secid。名称级别名只有一个来源：`domain/index_catalog.py`；
#: 这里展开成旧接口用的 dict，避免再手抄一份。
OVERSEAS_ALIASES: dict[str, str] = {
    alias: item.secid
    for item in _OVERSEAS_DEFS
    for alias in (item.key, *item.aliases)
}

_SECID_RE = re.compile(r"^\d{1,3}\.[A-Z0-9]+$")

#: 各市场收盘在北京时间的位置：(交易日偏移天数, 收盘时刻)，同样来自指数目录。
#: 换算基准是**当地冬令时**收盘——它是全年较晚的那个，宁可晚判 final，
#: 也不把盘中值当收盘（夏令时期间会晚判 1 小时，不影响 `is_final` 的诚实性）。
CLOSE_AT: dict[str, tuple[int, time]] = {
    item.secid: item.close_at for item in _OVERSEAS_DEFS if item.close_at is not None
}
US_CLOSE: tuple[int, time] = (1, time(5, 0))

MAX_COUNT = 520


def close_moment(secid: str, trade_date: date) -> datetime:
    """某交易日在该市场的收盘时刻（北京时间）。"""
    defn = index_catalog.find_index(secid)
    if defn is not None:
        moment = index_catalog.close_moment(defn, trade_date)
        if moment is not None:
            return moment
    offset, close_at = CLOSE_AT.get(secid, US_CLOSE)
    return combine_cn(trade_date + timedelta(days=offset), close_at)


def _previous_weekday(day: date) -> date:
    day -= timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def expected_trade_date(secid: str, now: datetime) -> date:
    """按该市场收盘时刻推算「此刻理应已收盘的最新交易日」（只跳周末）。

    各市场的节假日不在本地日历里，所以调用方对 `stale` 留 1 个工作日的容差
    （见 `_is_stale`），避免感恩节/黄金周把正常标的标成过期。
    """
    defn = index_catalog.find_index(secid)
    if defn is not None:
        return index_catalog.expected_trade_date(defn, now)
    offset, close_at = CLOSE_AT.get(secid, US_CLOSE)
    candidate = now.date() - timedelta(days=offset)
    if now < combine_cn(candidate + timedelta(days=offset), close_at):
        candidate -= timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate -= timedelta(days=1)
    return candidate


def _is_stale(secid: str, latest: date, now: datetime) -> bool:
    """落后预期交易日 ≥2 个工作日才算过期（1 天容差给海外节假日）。"""
    return latest < _previous_weekday(expected_trade_date(secid, now))


def resolve_symbols(
    symbols: str | Sequence[str] | None, *, default: Sequence[str] = ALL_SECIDS
) -> list[str]:
    """把 `symbols=100.NDX,HSI,道指` 解析成 secid 列表（去空、去重、保序）。"""
    if symbols is None:
        return list(default)
    tokens: Sequence[str] = symbols.split(",") if isinstance(symbols, str) else symbols
    resolved: list[str] = []
    unknown: list[str] = []
    for token in tokens:
        key = str(token).strip()
        if not key:
            continue
        secid = _resolve_one(key)
        if secid is None:
            unknown.append(key)
        elif secid not in resolved:
            resolved.append(secid)
    if unknown:
        raise InvalidArgument(
            f"无法识别的外盘代码：{', '.join(unknown)}"
            "（示例：100.NDX / HSI / IXIC / 道指；不带 symbols 取全部已配置指数）"
        )
    if not resolved:
        raise InvalidArgument("symbols 不能为空；省略该参数取全部已配置外盘指数")
    return resolved


def _resolve_one(token: str) -> str | None:
    upper = token.upper()
    if _SECID_RE.match(upper):
        return upper
    return OVERSEAS_ALIASES.get(token) or OVERSEAS_ALIASES.get(upper)


def _ratio(close: object, prev_close: object) -> float | None:
    try:
        current, previous = float(close), float(prev_close)
    except (TypeError, ValueError):
        return None
    if previous == 0:
        return None
    return round(current / previous - 1, 6)


class GetOverseas:
    """外盘指数日线：读库、算 ratio 涨跌幅、标 final/stale。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(
        self,
        symbols: str | Sequence[str] | None = None,
        *,
        count: int = 1,
        now: datetime | None = None,
        default: Sequence[str] = ALL_SECIDS,
    ) -> ToolResult:
        if count < 1 or count > MAX_COUNT:
            raise InvalidArgument(f"count 必须在 1..{MAX_COUNT}")
        current = now or now_cn()
        wanted = resolve_symbols(symbols, default=default)
        async with self._repo_scope() as repo:
            grouped = await repo.overseas_bars(wanted, count=count)  # type: ignore[attr-defined]

        items: list[dict] = []
        gaps: list[str] = []
        for secid in wanted:
            bars = grouped.get(secid) or []
            if not bars:
                gaps.append(
                    f"{secid}: overseas_kline 无记录（从未同步或同步失败）"
                    "｜下一步：等 16:20 的 overseas 同步任务，或查 task_run 的失败原因"
                )
                items.append(self._missing_item(secid))
                continue
            items.extend(self._rows(secid, bars, count=count, now=current))

        as_of_values = [item["_as_of"] for item in items if item["_as_of"] is not None]
        as_of = max(as_of_values) if as_of_values else current
        fact = {
            "count": count,
            "items": [_public(item) for item in items],
            "gaps": gaps,
        }
        if not as_of_values:
            # 一个标的都没数据：fact 里仍保留 null 行（agent 要看的是「哪只缺」），
            # 同时把 gap 提到信封层，别让它以为「成功但恰好是空数组」。
            return ToolResult(
                fact=fact,
                gap="；".join(gaps) or "overseas_kline 无数据",
                evidence=_EVIDENCE,
                as_of=current,
            )
        return ToolResult.ok_result(fact, evidence=_EVIDENCE, as_of=as_of)

    def _rows(self, secid: str, bars: list[dict], *, count: int, now: datetime) -> list[dict]:
        """按最新在前返回最多 `count` 根；`bars` 是升序、最多 count+1 根。"""
        name = OVERSEAS_LABELS.get(secid, secid)
        latest = bars[-1]["us_date"]
        stale = _is_stale(secid, latest, now)
        synced_at = max((bar["ingested_at"] for bar in bars), default=None)

        start = max(0, len(bars) - count)
        rows: list[dict] = []
        for index in range(len(bars) - 1, start - 1, -1):
            bar = bars[index]
            previous = bars[index - 1] if index > 0 else None
            # 点位给 float（与 /market/index-snapshot 一致），免得 agent 拿字符串算数
            prev_close = float(previous["close"]) if previous else None
            trade_date = bar["us_date"]
            closed_at = close_moment(secid, trade_date)
            final = now >= closed_at
            ingested_at = bar["ingested_at"]
            rows.append(
                {
                    "symbol": secid,
                    "name": name,
                    "trade_date": trade_date,
                    "close": float(bar["close"]),
                    "pct_chg": _ratio(bar["close"], prev_close),
                    "prev_close": prev_close,
                    # 已定格 = 收盘时刻；未定格 = 这次采集的时刻（数据截至那时）
                    "_as_of": closed_at if final else ingested_at,
                    "as_of": None,
                    "is_final": final,
                    "stale": stale if index == len(bars) - 1 else False,
                    "synced_at": synced_at,
                    "source": "overseas_kline",
                }
            )
        return rows

    @staticmethod
    def _missing_item(secid: str) -> dict:
        return {
            "symbol": secid,
            "name": OVERSEAS_LABELS.get(secid, secid),
            "trade_date": None,
            "close": None,
            "pct_chg": None,
            "prev_close": None,
            "_as_of": None,
            "as_of": None,
            "is_final": False,
            "stale": True,
            "synced_at": None,
            "source": None,
        }


def _public(item: dict) -> dict:
    """去掉内部 `_as_of`，把 as_of 填成同一时刻（jsonable 会在出口转 +08:00）。"""
    out = dict(item)
    out["as_of"] = out.pop("_as_of")
    return out


_EVIDENCE = (
    "overseas_kline（东财日线，16:20 同步）；pct_chg 用 close/prev_close 现算"
    "（库里 change_pct 历史行是百分数，不直接下发）；is_final 按各市场收盘时刻"
    "（恒指 16:00 / 日经 14:00 / 韩股 14:30 / 德英次日 00:30 / 美股次日 05:00，北京时间）判定"
)
