"""`SqlAuthThrottle` 调用点枚举守卫（第 5 轮评审 P3-3 协调者加裁）。

`cleanup_expired()` 每批**自带 `commit()`**，谁调它、在什么写入之后调它，决定事务边界；
第 5 轮 P2-1 的病根正是「全仓没有任何调度入口调 `cleanup_expired`，文档口径落空」。
这类形状靠口头约定守不住——加一道穷举：实例化 / `record_failure` / `consume` /
`cleanup_expired` 的全部调用点必须与本文件的登记表逐一对得上，**新增或消失都判红**。
登记表不是仪式：加一行调用点就必须在这里同时回答「它进的是请求路径的机会式清扫，
还是调度作业；调用点之前有没有业务写（有 → `defer_cleanup=True` 或换作业）」。

纯源码扫描，不连库。摘除点：删掉 main.py 的 `auth-throttle-purge` 作业体调用、
或给某个新路由加一处 `throttle.record_failure` 而不登记 → 本文件红。
"""
from __future__ import annotations

import re
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"

#: 每个模式 → {相对 app/ 的文件: 期望出现次数}。行号会漂，按「文件 × 次数」钉，
#: 定位靠 rg；文件挪动/拆分必须同步这里，否则计数对不上就是提醒有人改了节流形状。
REGISTRY: dict[str, dict[str, int]] = {
    # 实例化：4 个请求路径入口（用户注册 routes.py、管理员登录 admin_routes.py、
    # 管理员解锁审计 admin_user_routes.py、用户域统一工厂 user_routes._auth_throttle）
    # + 1 个定期作业（main.purge_auth_throttle_expired，P2-1 的独立清扫入口）。
    r"SqlAuthThrottle\(": {
        "identity/api/routes.py": 1,
        "identity/api/admin_user_routes.py": 1,
        "identity/api/admin_routes.py": 1,
        "identity/api/user_routes.py": 1,
        "main.py": 1,
    },
    # 失败计数：登录（用户/管理员）各账户+IP 两笔；refresh 锁定期外补记两分支各一笔。
    # 前四个调用点所在事务此前**没有**业务写；refresh 的两笔有（撤销+审计），
    # 靠 `_auth_throttle(session, defer_cleanup=True)` 关掉机会式清扫——见下条守卫。
    r"throttle\.record_failure\(": {
        "identity/application/users.py": 2,
        "identity/application/admin_auth.py": 2,
        "identity/api/user_routes.py": 2,
    },
    # 固定窗口配额消费（注册 IP / 配对码兑换），同为「无先行业务写」的调用点。
    r"\.consume\(": {
        "identity/api/routes.py": 1,
        "identity/api/user_routes.py": 1,
    },
    # 清扫的调用入口：`_maybe_cleanup` 内部两处（机会式，record/consume 开头）+
    # main.py 定期作业一处。**任何新增**都意味着多了一个会 commit 的提交点，
    # 必须先核对调用方事务里有没有半截业务写。
    r"\.cleanup_expired\(": {
        "identity/infrastructure/throttle.py": 2,
        "main.py": 1,
    },
}


def _scan(pattern: str) -> dict[str, int]:
    rx = re.compile(pattern)
    counts: dict[str, int] = {}
    for path in sorted(APP_DIR.rglob("*.py")):
        n = sum(1 for line in path.read_text(encoding="utf-8").splitlines() if rx.search(line))
        if n:
            counts[str(path.relative_to(APP_DIR))] = n
    return counts


def test_throttle_call_sites_match_registry() -> None:
    for pattern, expected in REGISTRY.items():
        actual = _scan(pattern)
        assert actual == expected, (
            f"`{pattern}` 调用点与登记表不一致：\n"
            f"  登记：{expected}\n  实际：{actual}\n"
            "新增调用点要连同「事务里有没有先行业务写、清扫提交点是否安全」一起评审后登记；"
            "删除调用点要确认清扫/计数入口仍有覆盖。"
        )


def test_refresh_throttle_stays_defer_cleanup() -> None:
    """refresh 路径的实例化必须继续带 `defer_cleanup=True`（P3-3 的前提）。

    登记表只钉「谁调用」，这一条钉「怎么构造」：`user_routes` 里 refresh 实际取用的
    throttle 必须关掉机会式清扫——它的 `record_failure` 跑在「撤销 + 审计」之后。
    """
    src = (APP_DIR / "identity/api/user_routes.py").read_text(encoding="utf-8")
    assert "defer_cleanup=True" in src, (
        "refresh 路径拿掉 defer_cleanup=True 会让 record_failure 的清扫提交撕裂"
        "「撤销与审计同一事务」（P3-3 回滚）——要么恢复，要么把清扫挪进调度作业并改口径"
    )
