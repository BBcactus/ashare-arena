#!/usr/bin/env python3
"""前端查询参数名对拍：同一路由混用两个名字 / 后端没声明。

为什么需要：FastAPI 对未声明的查询参数**静默忽略**。前端写 `page_no=2`、
后端只认 `page` 时，HTTP 200、数据永远第 1 页，没有任何报错。

设计取舍：
- **复用** `backend/tests/test_query_param_contract.py` 的前端扫描器与 FastAPI
  路由内省（`_frontend_calls` / `_routes_matching` / `_query_aliases`），
  不在这里重写一套 TS 解析——两份实现迟早漂移。
- 脚本本身需要后端依赖（fastapi / pytest / app），所以会自动切换到后端 venv；
  找不到 venv 时退出码 2，绝不静默放行。
- 只查两类：① 同一路径骨架下同一「参数名族」出现两个名字；② 前端 key 不在
  后端声明并集里。动态拼键、`fetch` 裸调用等盲区写在 SKILL.md / gates.md。

用法：
    python .claude/skills/arena-frontend/scripts/check-wire-names.py
    python ... --no-baseline
    python ... --write-baseline
    python ... --scan-dir /tmp/injected-frontend   # 自测用，不改业务代码

退出码：0 干净；1 有新增违规；2 环境问题。
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
BASELINE = SCRIPTS / "baseline.txt"
REEXEC_ENV = "ARENA_WIRE_NAMES_REEXEC"

#: 同一语义的常见写法。只用于检查 1；检查 2（后端未声明）不依赖这张表。
ALIAS_FAMILIES: dict[str, set[str]] = {
    "page": {"page", "page_no", "page_num", "page_number", "page_index", "pageno", "pagenum", "p"},
    "page_size": {"page_size", "pagesize", "per_page", "perpage", "size", "limit_size"},
    "trade_date": {"trade_date", "trade_date_", "tradedate", "date", "day", "trade_day"},
    "keyword": {"q", "keyword", "kw", "query", "search"},
    "agent_id": {"agent_id", "agentid", "agent"},
    "account_id": {"account_id", "accountid"},
    "contest_id": {"contest_id", "contestid"},
    "role_id": {"role_id", "roleid"},
    "event_id": {"event_id", "eventid"},
}

KIND_ALIAS = "alias-collision"
KIND_SPELLING = "spelling-collision"
KIND_MISSING = "missing-param"
KIND_NO_ROUTE = "route-not-found"


def _ensure_utf8_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


def find_root() -> Path:
    """向上找同时含 backend 契约测试与 frontend/src 的目录。"""
    for parent in (SCRIPTS, *SCRIPTS.parents):
        if (parent / "backend/tests/test_query_param_contract.py").is_file() and (
            parent / "frontend/src"
        ).is_dir():
            return parent
    sys.exit("找不到仓库根目录（需要 backend/tests/test_query_param_contract.py 与 frontend/src）")


def _venv_pythons(root: Path) -> list[Path]:
    found: list[Path] = []
    env_python = os.environ.get("ARENA_PYTHON")
    if env_python:
        found.append(Path(env_python))
    for base in (root,):
        found.extend(
            [base / "backend/.venv/Scripts/python.exe", base / "backend/.venv/bin/python"]
        )
    # worktree 没有 .venv 时，借主 checkout 的（`git worktree list` 第一条）。
    try:
        out = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        out = ""
    for line in out.splitlines():
        if not line.startswith("worktree "):
            continue
        other = Path(line[len("worktree ") :].strip())
        if other == root:
            continue
        found.extend(
            [other / "backend/.venv/Scripts/python.exe", other / "backend/.venv/bin/python"]
        )
    return found


def delegate_to_venv(root: Path) -> int | None:
    """用带后端依赖的 venv 重跑自己，返回子进程退出码；当前解释器够用时返回 None。

    不用 `os.execv`：Windows + Git Bash 下实测会静默返回 0，既不执行也不报错。
    """
    if os.environ.get(REEXEC_ENV) == "1":
        return None
    current = Path(sys.executable).resolve()
    for candidate in _venv_pythons(root):
        try:
            candidate = candidate.resolve()
        except OSError:
            continue
        if candidate == current or not candidate.is_file():
            continue
        env = dict(os.environ)
        env[REEXEC_ENV] = "1"
        proc = subprocess.run(
            [str(candidate), str(Path(__file__).resolve()), *sys.argv[1:]], env=env, check=False
        )
        return proc.returncode
    if importlib.util.find_spec("fastapi") is None:
        print(
            "找不到带后端依赖的 Python。请在 backend 目录建 .venv（见 docs/deploy-local.md），"
            "或设置 ARENA_PYTHON 指向解释器。",
            file=sys.stderr,
        )
        return 2
    return None


def load_baseline(path: Path) -> set[str]:
    if not path.is_file():
        return set()
    keys: set[str] = set()
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            keys.add(line)
    return keys


def write_baseline(path: Path, keys: set[str]) -> None:
    header = [
        "# check-wire-names.py baseline（存量债，不计为新违规）",
        "# 格式：<相对仓库根路径>::<规则>::<细节>；不含行号。",
        "# 新增条目必须在 PR 里说明为什么是存量、本片为什么不修。",
        "",
    ]
    path.write_text("\n".join(header + sorted(keys)) + "\n", encoding="utf-8")


def _normalize(key: str) -> str:
    return key.replace("_", "").lower()


def _family_of(key: str) -> str | None:
    lowered = key.lower()
    for family, members in ALIAS_FAMILIES.items():
        if lowered in members:
            return family
    return None


def collect_alias_collisions(calls: list[tuple[str, str, list[str]]]) -> set[str]:
    """同一路径骨架下，同一参数族出现两个名字 → 违规 key。"""
    by_route: dict[str, dict[str, set[str]]] = {}
    for _file, skeleton, keys in calls:
        bucket = by_route.setdefault(skeleton, {})
        for key in keys:
            family = _family_of(key)
            if family:
                bucket.setdefault(family, set()).add(key)

    problems: set[str] = set()
    for skeleton, families in sorted(by_route.items()):
        for family, spellings in sorted(families.items()):
            if len(spellings) > 1:
                detail = "+".join(sorted(spellings))
                problems.add(f"(route)::{skeleton}::{KIND_ALIAS}::{family}::{detail}")
        # 去下划线后同名：page_size / pageSize 这类拼写漂移。
        normalized: dict[str, set[str]] = {}
        for spellings in families.values():
            for spelling in spellings:
                normalized.setdefault(_normalize(spelling), set()).add(spelling)
        for forms in normalized.values():
            if len(forms) > 1:
                detail = "+".join(sorted(forms))
                problems.add(f"(route)::{skeleton}::{KIND_SPELLING}::{detail}")
    return problems


def main() -> int:
    _ensure_utf8_stdout()
    parser = argparse.ArgumentParser(description="前端查询参数名与后端签名对拍")
    parser.add_argument("--write-baseline", action="store_true", help="把当前违规写入 baseline")
    parser.add_argument("--no-baseline", action="store_true", help="忽略 baseline，全量报告")
    parser.add_argument("--scan-dir", type=Path, help="改扫另一个前端 src 目录（自测注入用）")
    args = parser.parse_args()

    root = find_root()
    delegated = delegate_to_venv(root)
    if delegated is not None:
        return delegated

    backend = root / "backend"
    sys.path.insert(0, str(backend))
    try:
        from tests import test_query_param_contract as contract
    except Exception as exc:  # noqa: BLE001 - 任何导入失败都要转成环境提示  # pragma: no cover
        print(f"[环境] 导入后端契约测试失败：{exc}", file=sys.stderr)
        print("       需要后端依赖（fastapi / pytest）与可导入的 app.main。", file=sys.stderr)
        return 2

    scan_dir = args.scan_dir.resolve() if args.scan_dir else None
    if scan_dir is not None:
        if not scan_dir.is_dir():
            print(f"[环境] --scan-dir 不存在：{scan_dir}", file=sys.stderr)
            return 2
        contract.FRONTEND = scan_dir

    calls = contract._frontend_calls()
    if not calls:
        print("[环境] 一个前端调用点都没扫到；扫描器或 --scan-dir 有问题。", file=sys.stderr)
        return 2

    # 检查 1：同一路由两个名字（纯静态，不依赖后端路由表）。
    violations: set[str] = collect_alias_collisions(calls)

    # 检查 2：前端 key 必须出现在匹配路由的 Query alias 并集里。
    for file, skeleton, keys in calls:
        rel = f"frontend/src/{file}" if scan_dir is None else file
        hits = contract._routes_matching(skeleton)
        if not hits:
            violations.add(f"{rel}::{KIND_NO_ROUTE}::{skeleton}")
            continue
        allowed: set[str] = set()
        for _path, aliases in hits:
            allowed |= aliases
        for key in keys:
            if key not in allowed:
                violations.add(f"{rel}::{KIND_MISSING}::{skeleton}::{key}")

    baseline = set() if args.no_baseline else load_baseline(BASELINE)
    if args.write_baseline:
        write_baseline(BASELINE, violations)
        print(f"[baseline] 已写入 {len(violations)} 条 → {BASELINE}")
        return 0

    new = sorted(violations - baseline)
    stale = sorted(baseline - violations)

    print(f"扫描调用点：{len(calls)}")
    print(f"baseline：{len(baseline)} 条；本次命中 {len(violations)} 条；新增 {len(new)} 条")
    if stale:
        print(f"提示：baseline 有 {len(stale)} 条已不再命中，可跑 --write-baseline 收敛。")

    for item in new:
        print(f"  NEW  {item}")
    for item in sorted(violations & baseline):
        print(f"  base {item}")

    if not new:
        print("OK：没有新增的参数名问题。")
        return 0
    print("\n参数名不一致会静默拿到默认值，见 docs/standards/api-contract.md §2。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
