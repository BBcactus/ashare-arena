"""把「龙头战法」库（PG）里的行情数据搬到本项目（PG）。

用法（在 `backend/` 下）：
    .venv/Scripts/python.exe -m scripts.import_from_longtou --what pools,emotion,lhb
    .venv/Scripts/python.exe -m scripts.import_from_longtou --what kline --codes 600519
    .venv/Scripts/python.exe -m scripts.import_from_longtou --list

设计：
- 源库连接串从 `LONGTOU_DATABASE_URL` 环境变量读，默认读 `D:/龙头战法/server/.env` 的
  `DATABASE_URL`；目标库读本项目 `.env` 的 `DATABASE_URL`；
- 每张表用「源库 SELECT → 目标库临时表 COPY → INSERT ... ON CONFLICT DO NOTHING」，
  分批 20000 行，可反复执行（幂等），不会覆盖本项目已有的当日数据；
- 列映射显式写死在 `TABLES` 里，缺列留 NULL，**不做单位换算以外的臆造**。
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from dataclasses import dataclass
from pathlib import Path

import asyncpg

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.core.config import settings

LONGTOU_ENV = Path("D:/龙头战法/server/.env")
NOW = "now()"


def _target_url() -> str:
    return str(settings.database_url).replace("postgresql+asyncpg://", "postgresql://")


def _source_url() -> str:
    url = os.environ.get("LONGTOU_DATABASE_URL")
    if url:
        return url
    if LONGTOU_ENV.exists():
        for line in LONGTOU_ENV.read_text(encoding="utf-8").splitlines():
            if line.startswith("DATABASE_URL="):
                return line.split("=", 1)[1].strip()
    raise SystemExit("找不到龙头战法库连接串：设 LONGTOU_DATABASE_URL 或确认 D:/龙头战法/server/.env")


@dataclass
class Mapping:
    """一张表的搬运定义：`select` 里的列顺序必须与 `columns` 一一对应。"""

    source: str
    target: str
    columns: tuple[str, ...]
    select: str
    where: str = ""
    order: str = ""
    batch: int = 20000
    update_cols: tuple[str, ...] = ()  # 非空则 upsert 这些列，否则冲突跳过


TABLES: dict[str, Mapping] = {
    "pools": Mapping(
        source="zt_pool",
        target="zt_pool",
        columns=(
            "code", "trade_date", "name", "price", "change_pct", "limit_days",
            "first_limit_time", "last_limit_time", "seal_amount", "float_cap", "seal_ratio",
            "break_count", "turnover_pct", "amount", "sector", "zt_stat", "status", "ingested_at",
        ),
        select=(
            "select code, trade_date, name, price, change_pct, board_count,"
            " (trade_date + first_seal) at time zone 'Asia/Shanghai',"
            " (trade_date + last_seal) at time zone 'Asia/Shanghai',"
            " seal_amount, float_cap, seal_ratio, break_count, turnover, amount, sector, zt_stat,"
            " 'final', now() from zt_pool"
        ),
        order="order by trade_date, code",
    ),
    "zb": Mapping(
        source="zb_pool",
        target="zb_pool",
        columns=(
            "code", "trade_date", "name", "price", "change_pct", "first_limit_time",
            "open_times", "turnover_pct", "amount", "sector", "status", "ingested_at",
        ),
        select=(
            "select code, trade_date, name, price, change_pct,"
            " (trade_date + first_seal) at time zone 'Asia/Shanghai',"
            " break_count, turnover, amount, sector, 'final', now() from zb_pool"
        ),
        order="order by trade_date, code",
    ),
    "dt": Mapping(
        source="dt_pool",
        target="dt_pool",
        columns=(
            "code", "trade_date", "name", "price", "change_pct", "limit_days",
            "turnover_pct", "sector", "status", "ingested_at",
        ),
        select=(
            "select code, trade_date, name, price, change_pct, days, turnover, sector,"
            " 'final', now() from dt_pool"
        ),
        order="order by trade_date, code",
    ),
    "emotion": Mapping(
        source="emotion_daily",
        target="emotion_daily",
        columns=(
            "trade_date", "zt_count", "zb_count", "dt_count", "zb_rate", "max_board", "ladder",
            "promote_rate", "premium_avg", "sentiment", "metrics", "computed_at", "ingested_at",
        ),
        select=(
            "select trade_date, zt_count, zb_count, dt_count, zb_rate, max_board, ladder,"
            " promote_rate, premium_avg, sentiment, metrics, computed_at, now()"
            " from emotion_daily"
        ),
        order="order by trade_date",
    ),
    "index": Mapping(
        source="index_kline",
        target="index_kline",
        columns=("code", "trade_date", "open", "high", "low", "close", "volume", "amount",
                 "change_pct", "ingested_at"),
        select=(
            "select code, trade_date, open, high, low, close, volume, amount, change_pct, now()"
            " from index_kline"
        ),
        order="order by code, trade_date",
    ),
    "index_meta": Mapping(
        source="index_meta",
        target="index_meta",
        columns=("code", "name", "secid", "kind", "ingested_at"),
        select="select code, name, secid, 'index', now() from index_meta",
        order="order by code",
    ),
    "flows": Mapping(
        source="stock_flow",
        target="stock_flow",
        columns=("code", "trade_date", "main_net", "main_pct", "super_net", "super_pct",
                 "big_net", "big_pct", "small_net", "small_pct", "ingested_at"),
        select=(
            "select code, trade_date, main_net, main_pct, super_net, super_pct, big_net,"
            " big_pct, small_net, small_pct, now() from stock_flow"
        ),
        order="order by trade_date, code",
    ),
    "themes": Mapping(
        source="stock_theme",
        target="stock_theme",
        columns=("code", "trade_date", "name", "industry", "region", "themes", "source", "ingested_at"),
        select=(
            "select code, trade_date, name, industry, region, themes, source, now() from stock_theme"
        ),
        order="order by trade_date, code",
    ),
    "theme_daily": Mapping(
        source="theme_daily",
        target="theme_daily",
        columns=("trade_date", "theme", "zt_count", "max_board", "board_sum", "codes", "ingested_at"),
        select="select trade_date, theme, zt_count, max_board, board_sum, codes, now() from theme_daily",
        order="order by trade_date, theme",
    ),
    "seal": Mapping(
        source="seal_snapshot",
        target="seal_snapshot",
        columns=("trade_date", "slot", "code", "name", "price", "seal_amount", "float_cap",
                 "seal_ratio", "break_count", "first_limit_time", "board_count", "ts", "late",
                 "source", "ingested_at"),
        select=(
            "select trade_date, slot, code, name, price, seal_amount, float_cap, seal_ratio,"
            " break_count, (trade_date + first_seal) at time zone 'Asia/Shanghai', board_count,"
            " ts, late, source, now() from seal_snapshot"
        ),
        order="order by trade_date, slot, code",
    ),
    "minute": Mapping(
        source="kline_minute",
        target="kline_minute",
        columns=("code", "trade_date", "bar_time", "klt", "open", "high", "low", "close",
                 "volume", "amount", "source", "ingested_at"),
        select=(
            "select code, trade_date, bar_time, klt, open, high, low, close, volume, amount,"
            " source, now() from kline_minute"
        ),
        order="order by trade_date, code, bar_time",
    ),
    "margin": Mapping(
        source="margin_north_daily",
        target="margin_north_daily",
        columns=("trade_date", "margin_balance", "margin_finance", "margin_securities",
                 "margin_stock_count", "north_deal_amount", "north_quota_balance", "ingested_at"),
        select=(
            "select trade_date, margin_rzrq, margin_rzye, margin_rqye, margin_stocks,"
            " north_deal_amt, north_quota_balance, now() from margin_north_daily"
        ),
        order="order by trade_date",
    ),
    "pool_flow": Mapping(
        source="pool_flow",
        target="pool_flow",
        columns=("trade_date", "kind", "board_code", "main_net", "zt_main_net", "share_pct", "ingested_at"),
        select=(
            "select trade_date, kind, code, main_net, zt_main_net, share_pct, now() from pool_flow"
        ),
        order="order by trade_date, kind, code",
    ),
    "lhb": Mapping(
        source="lhb_record",
        target="lhb_record",
        columns=("trade_date", "trade_id", "code", "name", "trade_market", "close_price",
                 "change_pct", "turnover_rate", "accum_amount", "net_buy", "reason", "buy_amt",
                 "sell_amt", "is_primary", "ingested_at"),
        select=(
            "select trade_date, trade_id, code, name, trade_market, close_price, change_rate,"
            " turnover_rate, amount, net_amt, explanation, buy_amt, sell_amt,"
            " coalesce(is_primary, true), now() from lhb_record"
            " where abs(coalesce(change_rate, 0)) < 1000 and abs(coalesce(turnover_rate, 0)) < 1000"
        ),
        order="order by trade_date, trade_id",
    ),
    "lhb_seat": Mapping(
        source="lhb_seat",
        target="lhb_seat",
        columns=("trade_date", "trade_id", "side", "rank", "code", "seat_code", "seat_name",
                 "seat_type", "buy", "sell", "net", "total_buy_rio", "rise_prob_3d", "ingested_at"),
        select=(
            "select trade_date, trade_id, side, rank, code, seat_code, seat_name, seat_type,"
            " buy_amt, sell_amt, net_amt, total_buy_rio, rise_prob_3d, now() from lhb_seat"
        ),
        order="order by trade_date, trade_id, side, rank",
    ),
    "lhb_org": Mapping(
        source="lhb_org",
        target="lhb_org",
        columns=("trade_date", "code", "explanation", "buy_amt", "sell_amt", "net_amt", "ratio",
                 "buy_times", "sell_times", "is_primary", "ingested_at"),
        select=(
            "select trade_date, code, explanation, buy_amt, sell_amt, net_amt, ratio, buy_times,"
            " sell_times, coalesce(is_primary, true), now() from lhb_org"
        ),
        order="order by trade_date, code",
    ),
    "lhb_stat": Mapping(
        source="lhb_stock_stat",
        target="lhb_stock_stat",
        columns=("trade_date", "code", "primary_trade_id", "inst_net_amt", "inst_gap",
                 "seat_inst_net_amt", "north_net_amt", "active_net_amt", "normal_net_amt",
                 "top_buy_seat", "concentration", "seat_check", "ingested_at"),
        select=(
            "select trade_date, code, primary_trade_id, inst_net_amt, inst_gap,"
            " seat_inst_net_amt, north_net_amt, active_net_amt, normal_net_amt, top_buy_seat,"
            " concentration, seat_check::text, now() from lhb_stock_stat"
        ),
        order="order by trade_date, code",
    ),
    "lhb_market": Mapping(
        source="lhb_market_stat",
        target="lhb_market_stat",
        columns=("trade_date", "lhb_count", "record_count", "net_amt", "inst_net_amt",
                 "active_net_amt", "capital_score", "capital_state", "top_net", "metrics",
                 "ingested_at"),
        select=(
            "select trade_date, lhb_count, record_count, net_amt, inst_net_amt, active_net_amt,"
            " capital_score, capital_state, top_net, metrics, now() from lhb_market_stat"
        ),
        order="order by trade_date",
    ),
    "lhb_seat_stats": Mapping(
        source="lhb_seat_stats",
        target="lhb_seat_stats",
        columns=("seat_code", "as_of_date", "seat_name", "window_days", "n_buy", "n_sell",
                 "net_sum", "ret1_mean", "ret3_mean", "win1", "lianban_hit", "inst_cooccur",
                 "hhi", "score", "grade", "tags", "ingested_at"),
        select=(
            "select seat_code, as_of_date, seat_name, window_days, n_buy, n_sell, net_sum,"
            " ret1_mean, ret3_mean, win1, lianban_hit, inst_cooccur, hhi, score, grade,"
            " to_jsonb(tags)::text, now() from lhb_seat_stats"
        ),
        order="order by as_of_date, seat_code",
    ),
    "lhb_seat_alias": Mapping(
        source="lhb_seat_alias",
        target="lhb_seat_alias",
        columns=("seat_code", "alias", "style", "confidence", "source", "valid_from",
                 "valid_to", "note", "created_at", "ingested_at"),
        select=(
            "select seat_code, alias, style, confidence, source, valid_from, valid_to, note,"
            " created_at, now() from lhb_seat_alias"
        ),
        order="order by seat_code",
    ),
    "lhb_alias_seat": Mapping(
        source="lhb_alias_seat",
        target="lhb_alias_seat",
        columns=("alias", "seat_code", "seat_name", "source", "confidence", "note",
                 "created_at", "ingested_at"),
        select=(
            "select alias, seat_code, seat_name, source, confidence, note, created_at, now()"
            " from lhb_alias_seat"
        ),
        order="order by alias, seat_code",
    ),
    "lhb_alias_profile": Mapping(
        source="lhb_alias_profile",
        target="lhb_alias_profile",
        columns=("alias", "alias_type", "style", "description", "seat_count", "window_days",
                 "n_buy", "n_sell", "n_days", "n_codes", "buy_sum", "sell_sum", "net_sum",
                 "avg_net", "ret1_mean", "ret3_mean", "gap1_mean", "win1", "lianban_hit",
                 "inst_cooccur", "max_net", "max_net_code", "max_net_date", "activity_rank",
                 "score", "grade", "tags", "top_seats", "top_codes", "last_active", "source",
                 "confidence", "updated_at", "ingested_at"),
        select=(
            "select alias, alias_type, style, description, seat_count, window_days, n_buy, n_sell,"
            " n_days, n_codes, buy_sum, sell_sum, net_sum, avg_net, ret1_mean, ret3_mean,"
            " gap1_mean, win1, lianban_hit, inst_cooccur, max_net, max_net_code, max_net_date,"
            " activity_rank, score, grade, to_jsonb(tags)::text, top_seats, top_codes,"
            " last_active, source, confidence, updated_at, now() from lhb_alias_profile"
        ),
        order="order by alias",
    ),
    "zt_reason": Mapping(
        source="zt_reason",
        target="zt_reason",
        columns=("trade_date", "code", "name", "reason", "tags", "limit_up_type", "high_days",
                 "first_seal", "source", "updated_at", "ingested_at"),
        select=(
            "select trade_date, code, name, reason, tags, limit_up_type, high_days, first_seal,"
            " source, updated_at, now() from zt_reason"
        ),
        order="order by trade_date, code",
    ),
    "intraday": Mapping(
        source="market_intraday",
        target="market_intraday",
        columns=("trade_date", "captured_at", "zt_count", "zb_count", "dt_count", "zb_rate",
                 "max_board", "payload", "ingested_at"),
        select=(
            "select trade_date, captured_at, zt_count, zb_count, dt_count, zb_rate, max_board,"
            " payload, now() from market_intraday"
        ),
        order="order by trade_date, captured_at",
    ),
    "overseas": Mapping(
        source="overseas_kline",
        target="overseas_kline",
        columns=("secid", "us_date", "open", "high", "low", "close", "change_pct", "volume",
                 "amount", "ingested_at"),
        select=(
            "select secid, us_date, open, high, low, close, change_pct, volume, amount, now()"
            " from overseas_kline"
        ),
        order="order by secid, us_date",
    ),
    "sector": Mapping(
        source="sector_daily",
        target="sector_daily",
        columns=("board_code", "trade_date", "board_name", "kind", "amount", "share",
                 "up_count", "down_count", "main_net", "zt_count", "ingested_at"),
        select=(
            "select board_code, trade_date, board_name, kind, amount, share_bp / 10000.0,"
            " up_count, down_count, main_net, zt_count, now() from sector_daily"
        ),
        order="order by trade_date, kind, board_code",
        update_cols=("amount", "share"),
    ),
    "board_flow": Mapping(
        source="board_flow",
        target="sector_flow_daily",
        columns=("board_code", "trade_date", "main_net", "main_pct", "small_net", "mid_net",
                 "big_net", "super_net", "close", "change_pct", "source", "ingested_at"),
        select=(
            "select board_code, trade_date, main_net, main_pct, small_net, mid_net, big_net,"
            " super_net, close, change_pct, source, now() from board_flow"
        ),
        order="order by trade_date, board_code",
    ),
    "members": Mapping(
        source="sector_members",
        target="sector_member",
        columns=("board_code", "code", "board_name", "weight", "ingested_at"),
        select="select board_code, code, null, null, now() from sector_members",
        order="order by board_code, code",
    ),
    "kline": Mapping(
        source="kline_daily",
        target="kline_daily",
        columns=("code", "trade_date", "open", "high", "low", "close", "volume", "amount",
                 "change_pct", "hfq_open", "hfq_high", "hfq_low", "hfq_close", "ingested_at"),
        select=(
            "select code, trade_date, coalesce(raw_open, open), coalesce(raw_high, high),"
            " coalesce(raw_low, low), coalesce(raw_close, close), volume, amount,"
            " coalesce(raw_change_pct, change_pct), hfq_open, hfq_high, hfq_low, hfq_close, now()"
            " from kline_daily"
            " where abs(coalesce(raw_change_pct, change_pct, 0)) < 1000"
        ),
        order="order by code, trade_date",
        batch=10000,
        update_cols=("hfq_open", "hfq_high", "hfq_low", "hfq_close"),
    ),
    "news": Mapping(
        source="news",
        target="news",
        columns=("id", "source", "title", "content", "topics", "published_at", "ingested_at"),
        select=(
            "select id, source, title, content,"
            " jsonb_build_object('sectors', sectors, 'stocks', stocks, 'level', level),"
            " to_timestamp(ts), now() from news"
        ),
        order="order by ts",
        batch=2000,
    ),
    "auction": Mapping(
        source="auction_daily",
        target="auction_daily",
        columns=("code", "trade_date", "auction_price", "auction_volume", "auction_amount",
                 "match_ratio", "prev_close", "change_pct", "limit_up", "is_limit",
                 "captured_at", "ingested_at"),
        select=(
            "select code, trade_date, price, volume, amount, turnover, prev_close, change_pct,"
            " limit_up, is_limit, captured_at, now() from auction_daily"
        ),
        order="order by trade_date, code",
        batch=5000,
    ),
}

DEFAULT_WHAT = (
    "pools", "zb", "dt", "emotion", "index", "index_meta", "flows", "themes", "theme_daily",
    "seal", "minute", "margin", "pool_flow", "lhb", "lhb_seat", "lhb_org", "lhb_stat",
    "lhb_market", "lhb_seat_stats", "zt_reason", "intraday", "overseas", "sector", "board_flow",
    "members", "news", "auction", "lhb_seat_alias", "lhb_alias_seat", "lhb_alias_profile",
)

# 目标表主键（用于 ON CONFLICT DO NOTHING）
CONFLICT_KEYS: dict[str, str] = {
    "zt_pool": "(trade_date, code)",
    "zb_pool": "(trade_date, code)",
    "dt_pool": "(trade_date, code)",
    "emotion_daily": "(trade_date)",
    "index_kline": "(code, trade_date)",
    "index_meta": "(code)",
    "stock_flow": "(code, trade_date)",
    "stock_theme": "(code, trade_date)",
    "theme_daily": "(trade_date, theme)",
    "seal_snapshot": "(trade_date, slot, code)",
    "kline_minute": "(code, bar_time, klt)",
    "margin_north_daily": "(trade_date)",
    "pool_flow": "(trade_date, kind, board_code)",
    "lhb_record": "(trade_date, trade_id)",
    "lhb_seat": "(trade_date, trade_id, side, rank)",
    "lhb_org": "(trade_date, code, explanation)",
    "lhb_stock_stat": "(trade_date, code)",
    "lhb_market_stat": "(trade_date)",
    "lhb_seat_stats": "(seat_code, as_of_date)",
    "zt_reason": "(trade_date, code)",
    "market_intraday": "(trade_date, captured_at)",
    "overseas_kline": "(secid, us_date)",
    "sector_daily": "(board_code, kind, trade_date)",
    "sector_flow_daily": "(board_code, trade_date)",
    "news": "(id)",
    "auction_daily": "(code, trade_date)",
    "sector_member": "(board_code, code)",
    "kline_daily": "(code, trade_date)",
    "lhb_seat_alias": "(seat_code)",
    "lhb_alias_seat": "(alias, seat_code)",
    "lhb_alias_profile": "(alias)",
}


async def copy_table(
    src: asyncpg.Connection,
    dst: asyncpg.Connection,
    mapping: Mapping,
    *,
    where: str = "",
) -> int:
    """分批搬运：源 SELECT → 目标临时表 COPY → INSERT ON CONFLICT DO NOTHING。"""
    key = CONFLICT_KEYS[mapping.target]
    temp = f"stg_{mapping.target}"
    await dst.execute(
        f"create temp table if not exists {temp} (like {mapping.target} including defaults)"
    )
    select_sql = mapping.select
    if where:
        select_sql += (" where " if " where " not in select_sql else " and ") + where
    if mapping.order:
        select_sql += " " + mapping.order
    copied = 0
    async with src.transaction():
        async for batch in _batches(src, select_sql, mapping.batch):
            await dst.execute(f"truncate {temp}")
            await dst.copy_records_to_table(
                temp, records=batch, columns=list(mapping.columns)
            )
            action = "do nothing"
            if mapping.update_cols:
                sets = ", ".join(f"{col} = excluded.{col}" for col in mapping.update_cols)
                action = f"do update set {sets}"
            await dst.execute(
                f"insert into {mapping.target} ({', '.join(mapping.columns)})"
                f" select {', '.join(mapping.columns)} from {temp}"
                f" on conflict {key} {action}"
            )
            copied += len(batch)
    return copied


async def _batches(conn: asyncpg.Connection, sql: str, size: int):
    """迭代器游标（server-side）+ 手工攒批：避免把 1800 万行一次读进内存。"""
    buffer: list[tuple] = []
    async for row in conn.cursor(sql, prefetch=size):
        buffer.append(tuple(row))
        if len(buffer) >= size:
            yield buffer
            buffer = []
    if buffer:
        yield buffer


async def _run(args: argparse.Namespace) -> int:
    what = args.what
    if what == "all":
        what = ",".join(DEFAULT_WHAT)
    names = [item.strip() for item in what.split(",") if item.strip()]
    unknown = [name for name in names if name not in TABLES]
    if unknown:
        print(f"未知 --what: {unknown}（可选 {sorted(TABLES)}）", file=sys.stderr)
        return 2

    src = await asyncpg.connect(_source_url(), timeout=30)
    dst = await asyncpg.connect(_target_url(), timeout=30)
    try:
        for name in names:
            mapping = TABLES[name]
            where = ""
            if name == "kline" and args.codes:
                codes = ", ".join(f"'{code.strip()}'" for code in args.codes.split(","))
                where = f"code in ({codes})"
            try:
                count = await copy_table(src, dst, mapping, where=where)
            except Exception as exc:  # noqa: BLE001 - 单表失败不影响其它表
                print(f"== {name}: 失败 {type(exc).__name__}: {exc}")
                continue
            print(f"== {name}: {mapping.source} → {mapping.target} 搬运 {count} 行")
    finally:
        await src.close()
        await dst.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="从龙头战法库导入行情数据")
    parser.add_argument("--what", default="all", help=f"逗号分隔：{','.join(TABLES)} 或 all")
    parser.add_argument("--codes", default=None, help="只搬这些股票代码（kline 用，逗号分隔）")
    parser.add_argument("--list", action="store_true", help="列出可搬运的表")
    args = parser.parse_args(argv)
    if args.list:
        for name, mapping in TABLES.items():
            print(f"{name:16s} {mapping.source} → {mapping.target}")
        return 0
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
