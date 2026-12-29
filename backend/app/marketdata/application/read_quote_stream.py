"""行情流只读用例（M2）：`stream_read` + 唤醒入口摘要。

归属 marketdata/application：依赖本域 domain（`QuoteStreamRing` + `quote_stream_view`）与
注入的端口，不 import 其他域 infrastructure；DB/agent 范围由组合根装配（REST 路由 / 认领路由）。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from app.marketdata.domain.quote_stream import STREAM_INTERVAL_SECONDS, QuoteStreamRing
from app.marketdata.domain.quote_stream_view import (
    STREAM_FEATURE_VERSION,
    STREAM_READ_DEFAULT_WINDOW_SECONDS,
    STREAM_READ_FIELDS,
    STREAM_READ_MAX_CODES,
    STREAM_READ_MAX_WINDOW_SECONDS,
    STREAM_READ_MIN_WINDOW_SECONDS,
    STREAM_READ_RAW_MAX_CODES,
    STREAM_READ_RAW_MAX_POINTS_PER_CODE,
    STREAM_READ_RAW_MAX_WINDOW_SECONDS,
    STREAM_READ_SCHEMA_VERSION,
    STREAM_READ_STALE_SECONDS,
    StreamFeatureProvider,
    StreamSummaryConfig,
    build_stream_code_view,
    build_stream_market_view,
    build_stream_summary,
    choose_sample_seconds,
    normalize_codes,
    summary_payload_for_item,
)
from app.shared.kernel.result import ToolResult, missing, ok
from app.shared.kernel.time import is_continuous_trading, now_cn, to_cn, trade_date_of

logger = logging.getLogger(__name__)

EVIDENCE = (
    "行情流只读视图=进程内有界 ring（腾讯 3 秒拍，M1b 采集；M2 只读视图）"
    "；缺数据写 gaps，不补 0"
)
SUMMARY_EVIDENCE = "唤醒行情流摘要=进程内有界 ring 的入口快照（非查询上限；更多用 stream_read）"


def _parse_fields(fields: str | Sequence[str] | None) -> tuple[tuple[str, ...] | None, str | None]:
    """解析 fields；非法返回 `(None, 错误提示)`。"""
    if fields is None:
        return STREAM_READ_FIELDS, None
    if isinstance(fields, str):
        raw = [part.strip() for part in fields.split(",") if part.strip()]
    else:
        raw = [str(part).strip() for part in fields if str(part).strip()]
    if not raw:
        return None, "[invalid_argument.fields] fields 不能为空｜下一步：传 tick,book（或只传其中之一）"
    unknown = [part for part in raw if part not in STREAM_READ_FIELDS]
    if unknown:
        return None, (
            f"[invalid_argument.unknown_field] 不支持的字段 {','.join(unknown)}"
            "｜下一步：fields 只接受 tick,book"
        )
    # 固定顺序去重，避免调用方顺序影响缓存/测试。
    return tuple(field for field in STREAM_READ_FIELDS if field in raw), None


class ReadQuoteStream:
    """`stream_read` 用例：只读 ring，参数/窗口/raw 上限都显式给 gap，不静默截断。"""

    def __init__(
        self,
        ring: QuoteStreamRing | None,
        *,
        enabled: bool = True,
        clock=now_cn,
        focus_scope: Any | None = None,
        stale_after_seconds: float = STREAM_READ_STALE_SECONDS,
        feature_provider: StreamFeatureProvider | None = None,
    ) -> None:
        self._ring = ring
        self._enabled = enabled
        self._clock = clock
        self._focus_scope = focus_scope
        self._stale_after_seconds = stale_after_seconds
        self._feature_provider = feature_provider

    async def execute(
        self,
        *,
        codes: str | Sequence[str] | None = None,
        scope: str | None = None,
        window_seconds: int = STREAM_READ_DEFAULT_WINDOW_SECONDS,
        fields: str | Sequence[str] | None = None,
        raw: bool = False,
        sample_seconds: int | None = None,
        agent_id: UUID | None = None,
        now: datetime | None = None,
    ) -> ToolResult:
        moment = to_cn(now or self._clock())
        if not self._enabled or self._ring is None:
            return missing(
                "quote_stream.disabled｜行情流未启用或 ring 未装配；"
                "本轮可改用 quote_get 等实时工具",
                evidence=EVIDENCE,
                as_of=moment,
            )
        if not (STREAM_READ_MIN_WINDOW_SECONDS <= window_seconds <= STREAM_READ_MAX_WINDOW_SECONDS):
            return missing(
                f"[invalid_argument.window_seconds] window_seconds={window_seconds} 超出"
                f" {STREAM_READ_MIN_WINDOW_SECONDS}–{STREAM_READ_MAX_WINDOW_SECONDS}"
                "｜下一步：缩短到 30–1800 秒",
                evidence=EVIDENCE,
                as_of=moment,
            )
        parsed_fields, field_error = _parse_fields(fields)
        if field_error is not None:
            return missing(field_error, evidence=EVIDENCE, as_of=moment)
        assert parsed_fields is not None
        if sample_seconds is not None:
            if raw:
                return missing(
                    "[invalid_argument.raw_sample_conflict] raw=true 时不能指定 sample_seconds"
                    "｜下一步：raw 短窗看原始拍，聚合看 raw=false",
                    evidence=EVIDENCE,
                    as_of=moment,
                )
            if sample_seconds < 3 or sample_seconds > window_seconds:
                return missing(
                    f"[invalid_argument.sample_seconds] sample_seconds={sample_seconds} 必须在"
                    f" 3–{window_seconds} 之间｜下一步：sample_seconds 不能大于窗口",
                    evidence=EVIDENCE,
                    as_of=moment,
                )

        code_tokens = _split_codes(codes)
        effective_scope = scope
        if effective_scope is None:
            effective_scope = "market" if not code_tokens else "codes"
        if effective_scope not in ("codes", "agent", "market"):
            return missing(
                f"[invalid_argument.scope] scope={effective_scope} 不支持"
                "｜下一步：scope 只接受 codes、agent、market",
                evidence=EVIDENCE,
                as_of=moment,
            )
        if effective_scope in ("agent", "market") and code_tokens:
            return missing(
                "[invalid_argument.conflicting_argument] 给了 codes 时不能同时指定"
                f" scope={effective_scope}｜下一步：去掉 codes 或改用 scope=codes",
                evidence=EVIDENCE,
                as_of=moment,
            )
        if raw and effective_scope == "market":
            return missing(
                "[invalid_argument.raw_market_unsupported] raw=true 只支持 codes/agent 短窗"
                "｜下一步：raw 仅用于指定代码的 3–30 秒原始拍",
                evidence=EVIDENCE,
                as_of=moment,
            )
        if raw and window_seconds > STREAM_READ_RAW_MAX_WINDOW_SECONDS:
            return missing(
                f"[invalid_argument.raw_window_too_large] raw=true 时 window_seconds 上限"
                f" {STREAM_READ_RAW_MAX_WINDOW_SECONDS}（当前 {window_seconds}）"
                "｜下一步：raw 缩到 ≤30 秒，或用 raw=false 聚合",
                evidence=EVIDENCE,
                as_of=moment,
            )

        if effective_scope == "market":
            view = build_stream_market_view(
                self._ring,
                now=moment,
                window_seconds=window_seconds,
                stale_after_seconds=self._stale_after_seconds,
            )
            fact = {
                "scope": "market",
                "source": view.get("source"),
                "as_of": view.get("as_of") or moment,
                "trade_date": view.get("trade_date"),
                "last_seq": view.get("last_seq"),
                "window_start": view["window_start"],
                "window_end": view["window_end"],
                "window_seconds": window_seconds,
                "fields": list(parsed_fields),
                "raw": False,
                "sample_seconds": None,
                "downsampled_reason": None,
                "freshness": view["freshness"],
                "seq": view["seq"],
                "ring": view["ring"],
                "market": view,
                "series": [],
                "gaps": view["gaps"],
                "view_version": STREAM_READ_SCHEMA_VERSION,
                "feature_version": STREAM_FEATURE_VERSION,
            }
            return ok(
                fact,
                evidence=EVIDENCE,
                as_of=view.get("as_of") or moment,
            )

        invalid_codes: list[str] = []
        if effective_scope == "agent":
            if agent_id is None:
                return missing(
                    "[invalid_argument.agent_required] scope=agent 需要已认证 agent 身份"
                    "｜下一步：用 agent apikey 调用，或显式传 codes",
                    evidence=EVIDENCE,
                    as_of=moment,
                )
            if self._focus_scope is None:
                return missing(
                    "stream.scope_unavailable｜未装配 agent 重点范围查询",
                    evidence=EVIDENCE,
                    as_of=moment,
                )
            try:
                raw_codes = list(
                    await self._focus_scope.focus_codes(agent_id, moment)
                )
            except Exception as exc:  # noqa: BLE001 — 范围失败不暴露内部细节
                logger.warning("stream_read 重点范围查询失败 agent=%s err=%s", agent_id, exc)
                return missing(
                    f"stream.scope_unavailable:{type(exc).__name__}｜重点范围查询失败",
                    evidence=EVIDENCE,
                    as_of=moment,
                )
            valid_codes, invalid_codes = normalize_codes(raw_codes)
        else:
            if not code_tokens:
                return missing(
                    "[invalid_argument.missing_argument] 需要 codes，或指定 scope=agent/market"
                    "｜下一步：codes=600000,000001 或 scope=market",
                    evidence=EVIDENCE,
                    as_of=moment,
                )
            valid_codes, invalid_codes = normalize_codes(code_tokens)

        if invalid_codes:
            return missing(
                f"[invalid_argument.malformed_codes] 非法代码：{','.join(invalid_codes[:5])}"
                "｜下一步：传 6 位 A 股代码，逗号分隔",
                evidence=EVIDENCE,
                as_of=moment,
            )
        if not valid_codes:
            return missing(
                "stream.scope_empty｜重点范围内没有可读标的（无持仓/在途委托/自选）",
                evidence=EVIDENCE,
                as_of=moment,
            )
        if len(valid_codes) > STREAM_READ_MAX_CODES:
            return missing(
                f"[invalid_argument.too_many_codes] codes={len(valid_codes)} 超过上限"
                f" {STREAM_READ_MAX_CODES}｜下一步：分多次查询，或缩短到 ≤20 只",
                evidence=EVIDENCE,
                as_of=moment,
            )
        if raw and len(valid_codes) > STREAM_READ_RAW_MAX_CODES:
            return missing(
                f"[invalid_argument.raw_codes_too_many] raw=true 最多"
                f" {STREAM_READ_RAW_MAX_CODES} 只（当前 {len(valid_codes)}）"
                "｜下一步：raw 分多次查，或用 raw=false",
                evidence=EVIDENCE,
                as_of=moment,
            )

        effective_step, downsample_reason = choose_sample_seconds(
            window_seconds=window_seconds,
            code_count=len(valid_codes),
            requested=sample_seconds,
            raw=raw,
        )
        global_gaps: list[str] = []
        if downsample_reason:
            global_gaps.append(f"downsampled:{downsample_reason}:{effective_step}s")
        ring_capacity_seconds = int(self._ring.capacity * STREAM_INTERVAL_SECONDS)
        if window_seconds > ring_capacity_seconds:
            global_gaps.append(
                f"window_clipped:ring_retention:{ring_capacity_seconds}s"
            )
        frames_all = self._ring.frames
        earliest = frames_all[0].as_of if frames_all else None
        window_start = moment - timedelta(seconds=window_seconds)
        if earliest is not None and earliest > window_start:
            global_gaps.append(
                f"history_limited:first_snapshot_at={earliest.isoformat()}"
            )
        ring_last_seq = self._ring.last_seq
        seq_missing = 0
        if frames_all and ring_last_seq is not None:
            seqs = {meta.seq for meta in frames_all}
            seq_missing = max(0, (ring_last_seq - min(seqs) + 1) - len(seqs))
            if seq_missing:
                global_gaps.append(f"seq_gap:{seq_missing}")
        if invalid_codes:
            global_gaps.append(f"invalid_codes:{','.join(invalid_codes[:5])}")

        series: list[dict[str, Any]] = []
        for code in valid_codes:
            view = build_stream_code_view(
                self._ring,
                code,
                now=moment,
                window_seconds=window_seconds,
                fields=parsed_fields,
                raw=raw,
                sample_seconds=effective_step,
                stale_after_seconds=self._stale_after_seconds,
                feature_provider=self._feature_provider,
            )
            if raw and len(view["points"]) > STREAM_READ_RAW_MAX_POINTS_PER_CODE:
                kept = view["points"][-STREAM_READ_RAW_MAX_POINTS_PER_CODE:]
                dropped = len(view["points"]) - len(kept)
                view["points"] = kept
                truncation_gap = (
                    f"truncated:raw_points:dropped={dropped};kept={len(kept)}"
                )
                view["gaps"] = [*view["gaps"], truncation_gap]
                global_gaps.append(f"{truncation_gap}:{code}")
            if not raw:
                view["sample_seconds"] = effective_step
                view["downsampled_reason"] = downsample_reason
                if downsample_reason:
                    tag = f"downsampled:{downsample_reason}:{effective_step}s"
                    if tag not in view["gaps"]:
                        view["gaps"].insert(0, tag)
            series.append(view)

        latest_moments = [v["as_of"] for v in series if v.get("as_of") is not None]
        top_as_of = max(latest_moments) if latest_moments else None
        sources = [v.get("source") for v in series if v.get("source")]
        top_source = sources[0] if sources else (frames_all[-1].source if frames_all else None)
        if frames_all:
            frame_latest = frames_all[-1].as_of
            if top_as_of is None or frame_latest > top_as_of:
                top_as_of = frame_latest
        if top_as_of is None:
            global_gaps.append("no_data")
        else:
            age = max(0.0, (moment - to_cn(top_as_of)).total_seconds())
            if age > self._stale_after_seconds:
                global_gaps.append(f"stale:age={age:.0f}s")

        fact = {
            "scope": effective_scope,
            "source": top_source,
            "as_of": top_as_of or moment,
            "trade_date": (
                self._ring.trade_date.isoformat() if self._ring.trade_date else None
            ),
            "last_seq": ring_last_seq,
            "window_start": window_start,
            "window_end": moment,
            "window_seconds": window_seconds,
            "fields": list(parsed_fields),
            "raw": raw,
            "sample_seconds": None if raw else effective_step,
            "requested_sample_seconds": sample_seconds,
            "downsampled_reason": downsample_reason,
            "requested_codes": len(valid_codes) + len(invalid_codes),
            "returned_codes": len(series),
            "series": series,
            "gaps": _dedupe(global_gaps),
            "seq": {
                "ring_last": ring_last_seq,
                "missing_frames_in_ring": seq_missing,
            },
            "freshness": {
                "status": _top_freshness(
                    to_cn(top_as_of) if top_as_of is not None else None,
                    moment,
                    self._stale_after_seconds,
                ),
                "age_seconds": (
                    round(max(0.0, (moment - to_cn(top_as_of)).total_seconds()), 2)
                    if top_as_of is not None
                    else None
                ),
                "stale_after_seconds": self._stale_after_seconds,
            },
            "view_version": STREAM_READ_SCHEMA_VERSION,
            "feature_version": STREAM_FEATURE_VERSION,
        }
        return ok(fact, evidence=EVIDENCE, as_of=top_as_of or moment)


def _split_codes(codes: str | Sequence[str] | None) -> list[str]:
    if codes is None:
        return []
    if isinstance(codes, str):
        return [part.strip() for part in codes.split(",") if part.strip()]
    return [str(part).strip() for part in codes if str(part).strip()]


def _dedupe(values: Sequence[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        if value and value not in seen:
            seen.add(value)
            out.append(value)
    return out


def _top_freshness(
    as_of: datetime | None, now: datetime, stale_after_seconds: float
) -> str:
    if as_of is None:
        return "missing"
    return "fresh" if (now - as_of).total_seconds() <= stale_after_seconds else "stale"


class BuildWakeStreamSummary:
    """在唤醒认领时装配入口摘要（只读 ring + agent 重点范围；失败不抛）。"""

    def __init__(
        self,
        *,
        ring: QuoteStreamRing | None,
        enabled: bool,
        config: StreamSummaryConfig | None = None,
        focus_scope: Any | None = None,
        calendar: Any | None = None,
        clock=now_cn,
        feature_provider: StreamFeatureProvider | None = None,
        calendar_timeout_seconds: float = 0.5,
    ) -> None:
        self._ring = ring
        self._enabled = enabled
        self._config = config or StreamSummaryConfig()
        self._focus_scope = focus_scope
        self._calendar = calendar
        self._clock = clock
        self._feature_provider = feature_provider
        self._calendar_timeout_seconds = calendar_timeout_seconds

    async def _is_trading_day(self, moment: datetime) -> tuple[bool, str | None]:
        from app.marketdata.domain.trading_days import is_trading_day

        day = trade_date_of(moment)
        if self._calendar is None:
            return is_trading_day(day), None
        try:
            calendar = await asyncio.wait_for(
                self._calendar.get_calendar(),
                timeout=max(0.001, self._calendar_timeout_seconds),
            )
            return bool(calendar.is_trading_day(day)), None
        except Exception as exc:  # noqa: BLE001 — 日历异常回落本地日历，不阻塞唤醒
            logger.warning("唤醒行情流摘要日历不可用，回落本地日历：%s", exc)
            return is_trading_day(day), f"calendar_unavailable:{type(exc).__name__}"

    async def execute(
        self,
        *,
        agent_id: UUID | None,
        now: datetime | None = None,
        focus_codes: Sequence[str] | None = None,
        in_trading_session: bool | None = None,
    ) -> dict[str, Any]:
        moment = to_cn(now or self._clock())
        try:
            if not self._enabled:
                summary = build_stream_summary(
                    self._ring,
                    now=moment,
                    enabled=False,
                    config=self._config,
                )
                return summary_payload_for_item(summary) or {}
            session_open = in_trading_session
            if session_open is None:
                session_open = is_continuous_trading(moment)
                if session_open:
                    trading_day, cal_gap = await self._is_trading_day(moment)
                    session_open = trading_day
                else:
                    cal_gap = None
            else:
                cal_gap = None
            codes = list(focus_codes) if focus_codes is not None else None
            extra_gaps = [cal_gap] if cal_gap else []
            scope_error: str | None = None
            if codes is None and self._focus_scope is not None and agent_id is not None:
                try:
                    codes = list(await self._focus_scope.focus_codes(agent_id, moment))
                except Exception as exc:  # noqa: BLE001 — 范围失败不阻塞唤醒
                    logger.warning(
                        "唤醒行情流摘要重点范围失败 agent=%s err=%s", agent_id, exc
                    )
                    scope_error = f"scope_unavailable:{type(exc).__name__}"
                    codes = []
            summary = build_stream_summary(
                self._ring,
                now=moment,
                focus_codes=codes or (),
                enabled=True,
                in_trading_session=session_open,
                config=self._config,
                scope_error=scope_error,
                feature_provider=self._feature_provider,
                extra_gaps=extra_gaps,
            )
            return summary_payload_for_item(summary) or {}
        except Exception as exc:  # noqa: BLE001 — 摘要锦上添花，绝不拖垮唤醒
            logger.warning("唤醒行情流摘要构建失败 agent=%s err=%s", agent_id, exc)
            fallback = {
                "status": "unavailable",
                "reason": type(exc).__name__,
                "max_chars": self._config.max_chars,
                "max_symbols": self._config.max_symbols,
                "gaps": [type(exc).__name__],
                "lines": [
                    "- 行情流：摘要暂不可用；不影响本轮唤醒"
                ][:1],
                "version": STREAM_READ_SCHEMA_VERSION,
            }
            return fallback


__all__ = ["EVIDENCE", "SUMMARY_EVIDENCE", "BuildWakeStreamSummary", "ReadQuoteStream"]
