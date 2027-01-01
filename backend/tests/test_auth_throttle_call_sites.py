"""`SqlAuthThrottle` 调用点枚举守卫（第 5 轮评审 P3-3 协调者加裁；第 7 轮 C6-1/J7-P3-1 改 AST 扫描）。

`cleanup_expired()` 每批**自带 `commit()`**，谁调它、在什么写入之后调它，决定事务边界；
第 5 轮 P2-1 的病根正是「全仓没有任何调度入口调 `cleanup_expired`，文档口径落空」。
这类形状靠口头约定守不住——加一道穷举：实例化 / `record_failure` / `consume` /
`cleanup_expired` 的全部调用点必须与本文件的登记表逐一对得上，**新增或消失都判红**。
登记表不是仪式：加一行调用点就必须在这里同时回答「它进的是请求路径的机会式清扫，
还是调度作业；调用点之前有没有业务写（有 → `defer_cleanup=True` 或换作业）」。

第 7 轮评审把「扫描」本身修对（Codex 路 C6-1 / dsh 路 J7-P3-1，同一文件的两种失效，
协调端判定合并为一条）：旧版逐行原文跑 regex，注释与 docstring 里的示例文字同样计入
登记数——评审者在 app 源码加一行 `# Documentation-only example: throttle.record_failure(`
即令登记红（假阳性），而把 refresh 真实构造改成 `defer_cleanup=False`、保留 docstring，
旧守卫仍绿（恒真断言——真实事务回归 `test_reuse_transaction_not_split_by_throttle_cleanup`
会红，说明缺口是**这条守卫没守住它宣称的不变量**，不是回归全丢）；且
`str(Path.relative_to(...))` 在 Windows 上输出反斜杠，与登记表里的正斜杠字面量对不上。
现在两条都按 AST 只数真实 `Call` 节点，路径键统一 `as_posix()`。

纯源码扫描，不连库。摘除点：删掉 main.py 的 `auth-throttle-purge` 作业体调用、
或给某个新路由加一处 `throttle.record_failure` 而不登记 → 本文件红。反向钉（C6-1
红证 (i)）：只在注释/docstring 里写示例 → 本文件**不红**——注释不是调用点。
"""
from __future__ import annotations

import ast
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"

#: 每个模式 → {相对 app/ 的文件（POSIX 分隔符）: 期望的真调用点数}。行号会漂，按
#: 「文件 × 次数」钉，定位靠 rg；文件挪动/拆分必须同步这里，否则计数对不上就是提醒
#: 有人改了节流形状。**只数 AST `Call` 节点**：函数定义、注释、docstring 不算调用点。
REGISTRY: dict[str, dict[str, int]] = {
    # 实例化：4 个请求路径入口（用户注册 routes.py、管理员登录 admin_routes.py、
    # 管理员解锁审计 admin_user_routes.py、用户域统一工厂 user_routes._auth_throttle）
    # + 1 个定期作业（main.purge_auth_throttle_expired，P2-1 的独立清扫入口）。
    "SqlAuthThrottle(": {
        "identity/api/routes.py": 1,
        "identity/api/admin_user_routes.py": 1,
        "identity/api/admin_routes.py": 1,
        "identity/api/user_routes.py": 1,
        "main.py": 1,
    },
    # 失败计数：登录（用户/管理员）各账户+IP 两笔；refresh 锁定期外补记两分支各一笔。
    # 前四个调用点所在事务此前**没有**业务写；refresh 的两笔有（撤销+审计），
    # 靠 `_auth_throttle(session, defer_cleanup=True)` 关掉机会式清扫——见下条守卫。
    "throttle.record_failure(": {
        "identity/application/users.py": 2,
        "identity/application/admin_auth.py": 2,
        "identity/api/user_routes.py": 2,
    },
    # 固定窗口配额消费（注册 IP / 配对码兑换），同为「无先行业务写」的调用点。
    ".consume(": {
        "identity/api/routes.py": 1,
        "identity/api/user_routes.py": 1,
    },
    # 清扫的调用入口：`_maybe_cleanup` 内部两处（机会式，record/consume 开头）+
    # main.py 定期作业一处。**任何新增**都意味着多了一个会 commit 的提交点，
    # 必须先核对调用方事务里有没有半截业务写。
    ".cleanup_expired(": {
        "identity/infrastructure/throttle.py": 2,
        "main.py": 1,
    },
}


def _callee_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _receiver_name(call: ast.Call) -> str | None:
    """被调属性挂在谁身上：`throttle.record_failure(...)` → `"throttle"`。

    取一层即可：登记表里唯一带接收者约束的模式用 `throttle` / `self.throttle` 这类
    简单形态；再复杂的表达式接收者返回 None，按「不匹配」处理——宁可漏数逼人来对账，
    不把形状不明的调用悄悄记进表。
    """
    func = call.func
    if isinstance(func, ast.Attribute):
        value = func.value
        if isinstance(value, ast.Name):
            return value.id
        if isinstance(value, ast.Attribute):
            return value.attr
    return None


#: 登记表 key → AST 判据。匹配语义与旧版逐行 regex 对齐（`throttle.record_failure(`
#: 仍要求接收者名为 throttle），差别只在：注释与 docstring 不再是调用点。
_MATCHERS: dict[str, object] = {
    "SqlAuthThrottle(": lambda c: _callee_name(c.func) == "SqlAuthThrottle",
    "throttle.record_failure(": lambda c: _callee_name(c.func) == "record_failure"
    and _receiver_name(c) == "throttle",
    ".consume(": lambda c: isinstance(c.func, ast.Attribute)
    and c.func.attr == "consume",
    ".cleanup_expired(": lambda c: isinstance(c.func, ast.Attribute)
    and c.func.attr == "cleanup_expired",
}


def _scan(matcher) -> dict[str, int]:
    counts: dict[str, int] = {}
    for path in sorted(APP_DIR.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        n = sum(
            1
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and matcher(node)
        )
        if n:
            counts[path.relative_to(APP_DIR).as_posix()] = n
    return counts


def test_throttle_call_sites_match_registry() -> None:
    for pattern, expected in REGISTRY.items():
        actual = _scan(_MATCHERS[pattern])
        assert actual == expected, (
            f"`{pattern}` 调用点与登记表不一致：\n"
            f"  登记：{expected}\n  实际：{actual}\n"
            "新增调用点要连同「事务里有没有先行业务写、清扫提交点是否安全」一起评审后登记；"
            "删除调用点要确认清扫/计数入口仍有覆盖。"
        )


def _refresh_defer_cleanup_calls(tree: ast.AST) -> list[ast.Call]:
    """`refresh` 路由函数体内 `_auth_throttle(..., defer_cleanup=True)` 的调用节点。"""
    hits: list[ast.Call] = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if fn.name != "refresh":
            continue
        for node in ast.walk(fn):
            if not (isinstance(node, ast.Call) and _callee_name(node.func) == "_auth_throttle"):
                continue
            for kw in node.keywords:
                if (
                    kw.arg == "defer_cleanup"
                    and isinstance(kw.value, ast.Constant)
                    and kw.value.value is True
                ):
                    hits.append(node)
                    break
    return hits


def test_refresh_throttle_stays_defer_cleanup() -> None:
    """refresh 路径的实例化必须继续带 `defer_cleanup=True`（P3-3 的前提）。

    登记表只钉「谁调用」，这一条钉「怎么构造」：`user_routes.refresh` 函数体里实际取用
    的 throttle 必须关掉机会式清扫——它的 `record_failure` 跑在「撤销 + 审计」之后。

    第 7 轮 J7-P3-1 修的是这条守卫自己：旧断言写「整文件源码包含子串
    `defer_cleanup=True`」，而同文件 `refresh` docstring 的词条「**计数用
    `defer_cleanup=True`**」本来就含同串纯文本——把 :488 真实调用改成 `False` 也永远
    绿，恒真。现按 AST 匹配：只认 `refresh` 函数体内的真调用、关键字必须是常量
    `True`；注释、docstring、字符串字面量都不算。

    摘除点：把 refresh 里的 `_auth_throttle(session, defer_cleanup=True)` 改成
    `False`（保留 docstring 原句）→ 本用例红；删掉该调用点同样红。
    """
    src = (APP_DIR / "identity" / "api" / "user_routes.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    hits = _refresh_defer_cleanup_calls(tree)
    assert len(hits) == 1, (
        f"refresh 路由体内必须恰有一处 `_auth_throttle(..., defer_cleanup=True)` 真调用"
        f"（AST 匹配，实得 {len(hits)} 处；docstring 字样不计）。拿掉它或改成 False 会让 "
        "record_failure 开头机会式清扫的 `commit()` 撕裂「撤销与审计同一事务」"
        "（P3-3 回滚）——要么恢复，要么把清扫挪进调度作业并改口径"
    )
