"""人工补录历史 ST 区间（选股 S1，设计 §4.3）。

**默认 dry-run，只算不写**：先打印将要插入/更新/冲突的行数，确认后加 `--apply`。

CSV 列（表头必须存在，顺序不限）：

    code,start_date,end_date,is_st,name,source

- `code`：6 位个股代码；
- `start_date` / `end_date`：`YYYY-MM-DD`，区间**两端都含**（设计 §4.3 点查用 `BETWEEN`）；
  `end_date` 留空 = 仍在生效（每只票最多一条开放区间，和库里已有的开放区间冲突时会报错）；
- `is_st`：`true/false/1/0/是/否`；
- `name`：该区间内的证券名称（点查按 PIT 名称过滤时要用）；
- `source`：可空，默认 `manual`。

为什么只能人工补：历史 ST 没有完整回溯源，上线前只能从公告/交易所名录补关键区间；
上线后由 `security-status`（08:30）+ `security-master`（15:06）每日观测自动维护。

冲突处理（宁可跳过也不制造同票同日两行）：与库里已有区间重叠、或同一 CSV 内两条区间
重叠（同一 `(code, start_date)` 视为更正、允许覆盖）→ 该行跳过并计数，退出码 1。
`--force` 可越过「与已有区间重叠」的检查（仍做 CSV 内校验），用于人工确认过的覆盖。
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.marketdata.infrastructure.models import Security, StockStatusHistory
from app.shared.infra.db import dispose_engine, session_scope
from app.shared.kernel.time import now_utc

REQUIRED_COLUMNS = ("code", "start_date", "end_date", "is_st", "name")
TRUTHY = {"1", "true", "t", "yes", "y", "是", "st"}


@dataclass(frozen=True, slots=True)
class ManualInterval:
    code: str
    start_date: date
    end_date: date | None
    is_st: bool
    name: str
    source: str = "manual"


@dataclass(frozen=True, slots=True)
class ExistingInterval:
    code: str
    start_date: date
    end_date: date | None


def _parse_date(raw: str | None) -> date | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"日期格式应为 YYYY-MM-DD，收到 {text!r}") from exc


def _parse_bool(raw: str | None) -> bool:
    text = (raw or "").strip().lower()
    if text in TRUTHY:
        return True
    if text in {"0", "false", "f", "no", "n", "否", ""}:
        return False
    raise ValueError(f"is_st 只能是 true/false/1/0/是/否，收到 {raw!r}")


def read_intervals(path: Path) -> tuple[list[ManualInterval], list[str]]:
    """读 CSV 并做逐行校验；返回 (合法行, 错误说明)。"""
    rows: list[ManualInterval] = []
    errors: list[str] = []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = [column for column in REQUIRED_COLUMNS if column not in (reader.fieldnames or [])]
        if missing:
            return [], [f"CSV 缺列：{', '.join(missing)}"]
        for line_no, raw in enumerate(reader, start=2):
            code = (raw.get("code") or "").strip()
            name = (raw.get("name") or "").strip()
            if not code.isdigit() or len(code) != 6:
                errors.append(f"第 {line_no} 行 code 不是 6 位数字：{code!r}")
                continue
            if not name:
                errors.append(f"第 {line_no} 行 name 为空")
                continue
            try:
                start = _parse_date(raw.get("start_date"))
                end = _parse_date(raw.get("end_date"))
                is_st = _parse_bool(raw.get("is_st"))
            except ValueError as exc:
                errors.append(f"第 {line_no} 行：{exc}")
                continue
            if start is None:
                errors.append(f"第 {line_no} 行 start_date 为空")
                continue
            if end is not None and end < start:
                errors.append(f"第 {line_no} 行 end_date={end} 早于 start_date={start}")
                continue
            rows.append(
                ManualInterval(
                    code=code,
                    start_date=start,
                    end_date=end,
                    is_st=is_st,
                    name=name,
                    source=(raw.get("source") or "manual").strip() or "manual",
                )
            )
    return rows, errors


def _overlap(a: ManualInterval | ExistingInterval, b: ManualInterval | ExistingInterval) -> bool:
    """两个闭区间是否重叠；`end=None` 视为正无穷。"""
    a_end = a.end_date or date.max
    b_end = b.end_date or date.max
    return a.start_date <= b_end and b.start_date <= a_end


def find_conflicts(
    rows: list[ManualInterval], existing: list[ExistingInterval], *, force: bool = False
) -> tuple[list[ManualInterval], list[str]]:
    """过滤掉与已有区间/CSV 内其它行重叠的行。

    同一 `(code, start_date)` 视为**更正**，不算冲突（`--apply` 走 upsert 覆盖）。
    `force=True` 只跳过「与已有区间重叠」，CSV 内部重叠仍然拦（那是输入自相矛盾）。
    """
    accepted: list[ManualInterval] = []
    conflicts: list[str] = []
    existing_by_code: dict[str, list[ExistingInterval]] = {}
    for item in existing:
        existing_by_code.setdefault(item.code, []).append(item)
    for row in rows:
        same_key = [
            other
            for other in accepted
            if other.code == row.code and other.start_date == row.start_date
        ]
        if same_key:
            # 同一键后出现的行覆盖前面的行（CSV 视为按顺序更正）。
            accepted = [
                other
                for other in accepted
                if not (other.code == row.code and other.start_date == row.start_date)
            ]
        clash = next(
            (
                other
                for other in accepted
                if other.code == row.code and _overlap(other, row)
            ),
            None,
        )
        if clash is not None:
            conflicts.append(
                f"{row.code} {row.start_date}~{row.end_date or '开放'} 与 CSV 内 "
                f"{clash.start_date}~{clash.end_date or '开放'} 重叠"
            )
            continue
        if not force:
            db_clash = next(
                (
                    other
                    for other in existing_by_code.get(row.code, ())
                    if other.start_date != row.start_date and _overlap(other, row)
                ),
                None,
            )
            if db_clash is not None:
                conflicts.append(
                    f"{row.code} {row.start_date}~{row.end_date or '开放'} 与库内 "
                    f"{db_clash.start_date}~{db_clash.end_date or '开放'} 重叠"
                )
                continue
        accepted.append(row)
    return accepted, conflicts


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="人工补录历史 ST 区间（默认 dry-run）")
    parser.add_argument("--file", required=True, help="CSV 路径（列见模块 docstring）")
    parser.add_argument("--apply", action="store_true", help="真正写库；不加只打印计划")
    parser.add_argument(
        "--force",
        action="store_true",
        help="越过「与库内已有区间重叠」的检查（CSV 内部重叠仍拦）；人工确认后用",
    )
    return parser.parse_args(argv)


async def _run(args: argparse.Namespace) -> int:
    path = Path(args.file)
    if not path.exists():
        print(f"CSV 不存在：{path}", file=sys.stderr)
        return 2
    rows, errors = read_intervals(path)
    for error in errors:
        print(f"ERROR {error}", file=sys.stderr)
    if not rows:
        print("没有可写入的行", file=sys.stderr)
        return 1
    codes = sorted({row.code for row in rows})
    try:
        if args.apply:
            return await _apply(rows, codes, errors, force=args.force)
        async with session_scope() as session:
            existing = await _existing_intervals(session, codes)
        accepted, conflicts = find_conflicts(rows, existing, force=args.force)
        for conflict in conflicts:
            print(f"CONFLICT {conflict}", file=sys.stderr)
        print(
            f"dry-run：CSV {len(rows)} 行，可写入 {len(accepted)} 行，冲突 {len(conflicts)} 行。"
            "确认后加 --apply。"
        )
        for row in accepted[:20]:
            print(
                f"  {row.code} [{row.start_date}, {row.end_date or '∞'}] "
                f"is_st={row.is_st} name={row.name} source={row.source}"
            )
        if len(accepted) > 20:
            print(f"  … 另有 {len(accepted) - 20} 行")
        return 1 if (errors or conflicts) else 0
    finally:
        await dispose_engine()


async def _existing_intervals(session, codes: list[str]) -> list[ExistingInterval]:
    hist = StockStatusHistory.__table__
    rows = (
        await session.execute(
            select(hist.c.code, hist.c.start_date, hist.c.end_date).where(
                hist.c.code.in_(codes)
            )
        )
    ).mappings().all()
    return [
        ExistingInterval(
            code=str(row["code"]),
            start_date=row["start_date"],
            end_date=row["end_date"],
        )
        for row in rows
    ]


async def _apply(
    rows: list[ManualInterval], codes: list[str], errors: list[str], *, force: bool
) -> int:
    async with session_scope() as session:
        active = set(
            (
                await session.scalars(
                    select(Security.code).where(
                        Security.code.in_(codes), Security.status == "active"
                    )
                )
            ).all()
        )
        unknown = [code for code in codes if code not in active]
        for code in unknown:
            print(f"WARN {code} 不在 securities/非 active，跳过", file=sys.stderr)
        rows = [row for row in rows if row.code in active]
        existing = await _existing_intervals(session, sorted({row.code for row in rows}))
        accepted, conflicts = find_conflicts(rows, existing, force=force)
        for conflict in conflicts:
            print(f"CONFLICT {conflict}", file=sys.stderr)
        if not accepted:
            print("没有可写入的行", file=sys.stderr)
            return 1
        moment = now_utc()
        hist = StockStatusHistory.__table__
        payload = [
            {
                "code": row.code,
                "start_date": row.start_date,
                "end_date": row.end_date,
                "is_st": row.is_st,
                "name": row.name,
                "source": row.source,
                "observed_at": moment,
                "ingested_at": moment,
            }
            for row in accepted
        ]
        stmt = insert(hist).values(payload)
        await session.execute(
            stmt.on_conflict_do_update(
                index_elements=[hist.c.code, hist.c.start_date],
                set_={
                    "end_date": stmt.excluded.end_date,
                    "is_st": stmt.excluded.is_st,
                    "name": stmt.excluded.name,
                    "source": stmt.excluded.source,
                    "observed_at": stmt.excluded.observed_at,
                    "ingested_at": stmt.excluded.ingested_at,
                },
            )
        )
    print(
        f"已写入 {len(accepted)} 行（source=manual）；跳过冲突 {len(conflicts)} 行、"
        f"未知代码 {len(unknown)} 行"
    )
    return 1 if (errors or conflicts or unknown) else 0


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_run(_parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
