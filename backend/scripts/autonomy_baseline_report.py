"""自主化 A/B 实验基线/分组指标报告 CLI（Phase 5）。

用法（在 backend/ 下）：

    python -m scripts.autonomy_baseline_report --experiment-key autonomy_v1 --json
    python -m scripts.autonomy_baseline_report --since 2026-12-01T00:00:00+08:00 \
        --until 2026-12-31T00:00:00+08:00 --json

`--dry-run` 只校验参数并输出请求摘要，不连接数据库；适合部署前冒烟。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime
from typing import Any

from app.agent.application.autonomy_experiment import DEFAULT_EXPERIMENT_KEY
from app.agent.application.autonomy_experiment_report import GetAutonomyExperimentReport
from app.shared.kernel.time import to_utc


def _parse_time(value: str | None, field: str) -> datetime | None:
    if not value:
        return None
    try:
        return to_utc(datetime.fromisoformat(value))
    except ValueError as exc:
        raise SystemExit(f"{field} 不是合法 ISO 8601 时间: {value!r}") from exc


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="生成自主化 A/B 实验按 arm 分组的客观指标报告"
    )
    parser.add_argument("--experiment-key", default=DEFAULT_EXPERIMENT_KEY)
    parser.add_argument("--since", default=None, help="窗口起点（ISO 8601，含）")
    parser.add_argument("--until", default=None, help="窗口终点（ISO 8601，含）")
    parser.add_argument("--json", action="store_true", help="输出完整 JSON")
    parser.add_argument(
        "--dry-run", action="store_true", help="只校验参数并打印请求摘要，不连数据库"
    )
    return parser


def _human_summary(report: dict[str, Any]) -> str:
    lines = [
        f"实验: {report.get('experiment_key')}",
        f"生成时间: {report.get('generated_at')}",
        f"样本: {json.dumps(report.get('sample_sizes', {}), ensure_ascii=False)}",
    ]
    for arm in ("control", "treatment"):
        metrics = report.get("by_arm", {}).get(arm, {})
        lines.append(f"[{arm}]")
        lines.append(
            "  activity: "
            + json.dumps(metrics.get("activity", {}), ensure_ascii=False)
        )
        lines.append(
            "  platform_guidance: "
            + json.dumps(metrics.get("platform_guidance", {}), ensure_ascii=False)
        )
        lines.append(
            "  unclosed_promises: "
            + json.dumps(metrics.get("unclosed_promises", {}), ensure_ascii=False)
        )
        lines.append(
            "  trading_and_risk: "
            + json.dumps(metrics.get("trading_and_risk", {}), ensure_ascii=False)
        )
        lines.append(
            "  style_diversity: "
            + json.dumps(metrics.get("style_diversity", {}), ensure_ascii=False)
        )
    warnings = report.get("warnings") or []
    if warnings:
        lines.append("warnings:")
        lines.extend(f"  - {item}" for item in warnings)
    return "\n".join(lines)


async def _run(
    experiment_key: str,
    since: datetime | None,
    until: datetime | None,
) -> dict[str, Any]:
    return await GetAutonomyExperimentReport().execute(
        experiment_key=experiment_key, since=since, until=until
    )


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    since = _parse_time(args.since, "since")
    until = _parse_time(args.until, "until")
    if since and until and since > until:
        print("since 不能晚于 until", file=sys.stderr)
        return 2
    if args.dry_run:
        payload = {
            "dry_run": True,
            "experiment_key": args.experiment_key,
            "since": since.isoformat() if since else None,
            "until": until.isoformat() if until else None,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    try:
        report = asyncio.run(_run(args.experiment_key, since, until))
    except Exception as exc:  # noqa: BLE001 - CLI 需要稳定退出码与可读错误
        print(f"生成报告失败: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    else:
        print(_human_summary(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
