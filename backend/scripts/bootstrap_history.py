"""历史数据一键回补：个股日线（`kline_daily`）。

本项目的历史行情**不随仓库分发**，初次部署由部署方自己从东财回补（见 `docs/data-bootstrap.md`）。
这个脚本就是那个入口：`--years 3` 拉最近三年的日线，`ON CONFLICT DO NOTHING` 只补缺，
所以**可以随时 Ctrl-C，重跑只补没写进去的部分**。

用法（在 `backend/` 下）：

    python -m scripts.bootstrap_history --dry-run          # 只算请求量与耗时，不发请求
    python -m scripts.bootstrap_history --years 3          # 全市场，约 1–2 小时
    python -m scripts.bootstrap_history --years 1 --codes 600000,000001
    python -m scripts.bootstrap_history --years 3 --refresh-current  # 已齐票也重拉补窗口空洞

全市场 5900 只、一只一个请求、默认 0.9s 节流，跑完约 1.5–2 小时；某个代码失败只记 gap，
不中断整轮。日常增量不靠这个脚本：`main.py` 里 15:10 的 `kline-daily` 定时任务会补当日。

**旧伤库修复**：2026-12-02 之前的版本在收盘后会把当日快照写成每只票唯一一行，历史缺口
从此被永久排除在逐只回补之外。本脚本默认 `--force`：**不看 `latest`**，整个 universe 每只
都逐只重拉 `[beg, end]`（写入按 `(code, trade_date)` 幂等，重拉不重复）。这是一次性修复，
会重拉全市场（约 1–2 小时）；日常增量/排查可用 `--no-force` 保留「只差当天由快照补」的优化。
中途被 Ctrl-C 或单次预算截断后，重跑会**从队列头重新开始**（不记忆进度），已写的行幂等跳过。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from datetime import date, timedelta
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.core.config import settings
from app.marketdata.infrastructure.container import MarketDataContainer
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.time import now_cn

#: 单只请求之间的节流（秒）。与现有采集器同一档，5900 只 ≈ 88 分钟纯等待。
DEFAULT_THROTTLE = 0.9
#: 没有库可查时的全市场规模估算，只用于 dry-run 打印。
FALLBACK_UNIVERSE = 5900

logger = logging.getLogger(__name__)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="回补个股日线历史（只补缺，可中断可重跑）")
    parser.add_argument("--years", type=int, default=3, help="回补最近几年，默认 3")
    parser.add_argument(
        "--codes", default=None, help="逗号分隔的 6 位代码；默认 securities 里全部 active"
    )
    parser.add_argument("--dry-run", action="store_true", help="只打印请求量与预估耗时，不发请求")
    parser.add_argument(
        "--throttle", type=float, default=DEFAULT_THROTTLE, help=f"单只节流秒数，默认 {DEFAULT_THROTTLE}"
    )
    parser.add_argument(
        "--force",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "强制逐只回补（默认开）：不看库内 latest，整个 universe 每只都重拉 [beg, end]，"
            "用于修复「每只只有当天一行」的旧伤库；写入按 (code, trade_date) 幂等。"
            "排查/日常增量用 --no-force 保留「只差当天由快照补」的优化"
        ),
    )
    parser.add_argument(
        "--refresh-current",
        action="store_true",
        help=(
            "连「最新日线已到 end」的票也逐只重拉一遍（默认关）。只补 [beg, end] 窗口内"
            "的空洞：写入仍是 ON CONFLICT DO NOTHING，不会覆盖已存在的脏值"
        ),
    )
    args = parser.parse_args(argv)
    if args.years < 1:
        parser.error("--years 至少 1")
    return args


def _parse_codes(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    codes = [item.strip() for item in raw.split(",") if item.strip()]
    bad = [code for code in codes if len(code) != 6 or not code.isdigit()]
    if bad:
        raise SystemExit(f"代码格式不对（要 6 位数字）：{bad}")
    return codes


async def _active_codes() -> list[str] | None:
    try:
        async with session_scope() as session:
            return await SqlSyncRepository(session).active_security_codes()
    except Exception as exc:  # noqa: BLE001 - dry-run 不该因为没库就报错
        logger.warning("读 securities 失败，按全市场规模估算：%s", exc)
        return None


def _window(years: int) -> tuple[date, date]:
    end = now_cn().date()
    return end - timedelta(days=365 * years), end


async def _run(args: argparse.Namespace) -> int:
    beg, end = _window(args.years)
    codes = _parse_codes(args.codes)

    if args.dry_run:
        universe: list[str] | None = codes or await _active_codes()
        count = len(universe) if universe else FALLBACK_UNIVERSE
        source = "指定代码" if codes else ("securities" if universe else "全市场规模估算")
        minutes = count * (args.throttle + 0.15) / 60
        print(
            json.dumps(
                {
                    "dry_run": True,
                    "beg": beg.isoformat(),
                    "end": end.isoformat(),
                    "codes": count,
                    "codes_from": source,
                    "requests": count,
                    "estimated_minutes": round(minutes, 1),
                },
                ensure_ascii=False,
            )
        )
        return 0

    container = MarketDataContainer(settings)
    await container.start()
    try:
        result = await container.collect_daily_kline.execute(
            beg=beg,
            end=end,
            codes=codes,
            throttle=args.throttle,
            force=args.force,
            refresh_current=args.refresh_current,
        )
    finally:
        await container.stop()

    print(json.dumps(result.to_payload(), ensure_ascii=False, indent=2))
    if result.gaps:
        print(f"有 {len(result.gaps)} 个代码取数失败（重跑会再补）：{result.gaps[:5]}", file=sys.stderr)
    return 0 if result.inserted or result.fetched else 1


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    # Windows 控制台默认 GBK，中文/emoji 打印会糊成乱码；统一走 UTF-8。
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    return asyncio.run(_run(_parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
