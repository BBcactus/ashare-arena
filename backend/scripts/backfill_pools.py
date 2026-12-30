"""历史涨停/炸板池补数工具（默认 dry-run，不写库；只补库内空档）。

背景：东财 `push2ex` 三池只回约 15 个交易日，`limit_up_seal_60d` 的 60 日窗口
（2026-09-17..12-17）因此有 41 个交易日 unknown：09-17..10-15 三池全无行，
10-16..11-20 有旧导入行但无 `task_run` 原生采集凭据。本工具用同花顺历史三池接口
（`source="ths"`，非东财原生源）按日期补 `zt_pool` / `zb_pool` 的空档：

- **默认 dry-run**：只读盘点 + 抓取 + 校验 + 输出摘要，不调用 `upsert_pools`/`commit`；
- **apply 双重闸门**：必须同时传 `--apply` 与逐字匹配的 `--confirm 'source:kinds:from..to'`，
  且 `marketdata_provenance_enabled` 必须开启（否则 source 标会丢，拒绝写库）；
- 已有行（当日该池行数 > 0）不覆盖，只补空档；任一目标抓取/自证失败按 all-or-nothing
  整体不写；写入串行 upsert 后单次 commit，异常交由事务回滚；
- **不写 `task_run`**：不冒充原生东财采集证据，评估器 `_pool_coverage` 门不放宽；
- 同花顺 `limit_days` 是区间板数不是连续连板数：`zt` 写入前按 `kline_daily` 自证纠偏；
- 口径限制见 `app.marketdata.domain.pool_backfill.BACKFILL_SOURCES`（缺北交所、缺
  amount/sector、炸板次数/部分日期封单额有口径差）。

用法（在 `backend/` 下，先看 dry-run）：
    .venv/Scripts/python.exe -m scripts.backfill_pools --from 2026-09-17 --to 2026-10-15
    .venv/Scripts/python.exe -m scripts.backfill_pools --from 2026-09-17 --to 2026-10-15 --json
    # 写库（本任务未执行；需 owner 单独批准后人工确认）：
    .venv/Scripts/python.exe -m scripts.backfill_pools --from 2026-09-17 --to 2026-10-15 \\
        --apply --confirm 'ths:zt,zb:2026-09-17..2026-10-15'

退出码：0 = 成功/dry-run 无缺；1 = 参数拒绝、抓取/自证失败（未写库）或写库异常。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import httpx

from app.core.config import settings
from app.marketdata.application.backfill_pools import BackfillPools
from app.marketdata.domain.pool_backfill import (
    build_backfill_plan,
    normalize_kinds,
    require_apply_confirmation,
)
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.marketdata.infrastructure.ths_pool import ThsPoolAdapter
from app.shared.infra.db import (
    dispose_engine,
    get_session_factory,
    session_scope,
)
from app.shared.kernel.errors import DomainError, InvalidArgument
from app.shared.kernel.result import ToolResult

DEFAULT_KINDS = "zt,zb"
DEFAULT_SOURCE = "ths"


def _parse_day(text: str) -> date:
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"日期必须是 YYYY-MM-DD：{text!r}") from exc


def _split_kinds(text: str) -> list[str]:
    return [part.strip() for part in text.split(",") if part.strip()]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="历史涨停/炸板池补数（默认 dry-run 不写库；只补库内空档）"
    )
    parser.add_argument(
        "--from",
        dest="start",
        required=True,
        type=_parse_day,
        metavar="YYYY-MM-DD",
        help="补数起始交易日（含）",
    )
    parser.add_argument(
        "--to",
        dest="end",
        required=True,
        type=_parse_day,
        metavar="YYYY-MM-DD",
        help="补数结束交易日（含，必须早于今天）",
    )
    parser.add_argument(
        "--kinds",
        default=DEFAULT_KINDS,
        help=f"池类型，逗号分隔（默认 {DEFAULT_KINDS}；支持 zt,zb）",
    )
    parser.add_argument(
        "--source",
        default=DEFAULT_SOURCE,
        help=f"历史来源白名单（默认 {DEFAULT_SOURCE}，仅 ths）",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="真正写库（默认不写）；必须同时给逐字匹配的 --confirm",
    )
    parser.add_argument(
        "--confirm",
        default=None,
        help="apply 确认串，例如 'ths:zt,zb:2026-09-17..2026-10-15'（dry-run 可忽略）",
    )
    parser.add_argument(
        "--page-delay",
        type=float,
        default=0.2,
        help="同花顺翻页间隔秒数（默认 0.2，避免触发限流）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以 JSON 输出完整结果（含逐日摘要与对账 digest）",
    )
    parser.add_argument(
        "--drop-unverified",
        action="store_true",
        help="自证失败的行丢弃并记录，不整体中止（THS 偶发脏行；默认关闭）",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="覆盖区间内已有行（先删该日该池旧行再写；用于替换不可信 legacy 数据）",
    )
    return parser


async def _run(
    *,
    start: date,
    end: date,
    kinds: tuple[str, ...],
    source: str,
    apply: bool,
    confirmation: str | None,
    page_delay: float,
    drop_unverified: bool = False,
    overwrite: bool = False,
) -> ToolResult:
    try:
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            pool_source = ThsPoolAdapter.historical(client, page_delay=page_delay)
            if apply:
                # 写库：整个补数在同一事务里，成功才 commit，异常由 session_scope 回滚
                async with session_scope() as session:
                    repo = SqlSyncRepository(session)
                    return await BackfillPools(pool_source, repo).execute(
                        start=start,
                        end=end,
                        kinds=kinds,
                        source=source,
                        apply=True,
                        confirmation=confirmation,
                        drop_unverified=drop_unverified,
                        overwrite=overwrite,
                    )
            # dry-run：只读查询，结束显式 rollback，绝不 commit
            session = get_session_factory()()
            try:
                repo = SqlSyncRepository(session)
                return await BackfillPools(pool_source, repo).execute(
                    start=start,
                    end=end,
                    kinds=kinds,
                    source=source,
                    apply=False,
                    confirmation=None,
                    drop_unverified=drop_unverified,
                    overwrite=overwrite,
                )
            finally:
                await session.rollback()
                await session.close()
    finally:
        # 与查询在同一个事件循环里释放连接池，避免 asyncpg "Event loop is closed" 噪声
        await dispose_engine()


def _print_report(result: ToolResult) -> None:
    fact: dict[str, Any] = result.fact
    src = fact.get("source", {})
    plan = fact.get("plan", {})
    print(
        f"[{fact.get('mode', '?')}] source={src.get('name')} "
        f"confidence={src.get('confidence')}"
    )
    print(
        f"区间 {plan.get('start')}..{plan.get('end')} 交易日={len(plan.get('trading_days', []))} "
        f"非交易跳过={len(plan.get('skipped_non_trading', []))} "
        f"kinds={plan.get('kinds')}"
    )
    print(f"confirmation token: {plan.get('confirmation')}")
    existing = fact.get("existing", [])
    if existing:
        print(f"库内盘点（{len(existing)} 天）：")
        for row in existing:
            print(
                f"  {row['trade_date']} counts={row['counts']} missing={row['missing']}"
            )
    targets = fact.get("targets", [])
    print(f"目标空档：{len(targets)} 个 (日, 池)")
    for row in fact.get("fetched", []):
        print(
            f"  fetched {row['trade_date']} {row['kind']}: rows={row['rows']} "
            f"digest={row['digest'][:12]}…"
        )
    check = fact.get("limit_days_check") or {}
    if check.get("compared") or check.get("mismatched"):
        print(
            f"zt limit_days 自证：compared={check.get('compared')} "
            f"mismatched={check.get('mismatched')}（按 kline_daily 纠偏）"
        )
        for sample in check.get("samples", []):
            print(
                f"  {sample['trade_date']} {sample['code']} {sample['name']}: "
                f"ths={sample['ths_boards']} derived={sample['derived_limit_days']} "
                f"({sample['zt_stat']})"
            )
    for row in fact.get("failures", []):
        print(f"  FAIL fetch {row['trade_date']} {row['kind']}: {row['error']}")
    for row in fact.get("verify_failures", []):
        print(f"  FAIL verify {row['trade_date']} {row['code']}: {row['error']}")
    for row in fact.get("written", []):
        print(f"  written {row['trade_date']} {row['kind']}: rows={row['rows']}")
    for row in fact.get("would_write", []):
        if not fact.get("applied"):
            print(f"  would_write {row['trade_date']} {row['kind']}: rows={row['rows']}")
    if fact.get("note"):
        print(f"说明：{fact['note']}")
    if fact.get("evidence_gate"):
        print(f"证据门：{fact['evidence_gate']}")
    if result.gap:
        print(f"gap：{result.gap}")
    print(f"evidence：{result.evidence}")
    print(f"as_of：{result.as_of}")


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.page_delay < 0:
        parser.error("--page-delay 不能为负")
    try:
        kinds = normalize_kinds(_split_kinds(args.kinds))
        # 预检只校验参数/确认串；交易日由执行期按库内 kline_daily 实际日期确定
        plan = build_backfill_plan(
            start=args.start,
            end=args.end,
            kinds=kinds,
            source=args.source,
            require_trading_days=False,
        )
        if args.apply:
            require_apply_confirmation(plan, args.confirm)
            if not settings.marketdata_provenance_enabled:
                raise InvalidArgument(
                    "marketdata_provenance_enabled 已关闭：apply 会丢失 source 标，拒绝写库"
                )
        result = asyncio.run(
            _run(
                start=plan.start,
                end=plan.end,
                kinds=plan.kinds,
                source=plan.source,
                apply=bool(args.apply),
                confirmation=args.confirm,
                page_delay=args.page_delay,
                drop_unverified=args.drop_unverified,
                overwrite=args.overwrite,
            )
        )
    except DomainError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    if args.as_json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        _print_report(result)
    if not result.ok:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
