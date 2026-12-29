# 分层边界

> 正文：`backend/CLAUDE.md`（四层 + 技术栈）、`docs/architecture.md`（9 领域）。
> 本页只写「看到什么算违规」和「想跨域怎么办」。

## 依赖方向

```
api ──▶ application ──▶ domain ◀── infrastructure
```

**单向**：内层不知道外层。`domain` 是纯 Python——没有 `Column`、没有 `Base`、没有
`HTTPException`、没有 `AsyncSession`。

## 各层能 / 不能

| 层 | 能做 | 典型违规 |
|---|---|---|
| `domain` | 实体、值对象、枚举、`Protocol` 定义的 port、纯函数 | `from sqlalchemy import Column`、`from fastapi import HTTPException`、`import httpx` |
| `application` | 编排用例（动词命名）、调本域 port、调 `shared` | `from app.trading.infrastructure.repository import ...`（跨域摸 infra） |
| `infrastructure` | 实现 domain port、DB / 外部 API 适配 | 在 adapter 里写业务规则（该下沉到 domain） |
| `api` | 路由、pydantic 入参 / 出参、调 application | `if pct > 0.1` 这类业务判断、直接 `session.execute` |

## 跨域怎么办

### 只读：`table()` 投影

```python
# ✅ 只读，投影出需要的列，不 import 对方 ORM 模型
stmt = select(
    other_table.c.id, other_table.c.name
).select_from(other_table).where(other_table.c.id.in_(ids))
```

为什么：import 对方 `models` 会把对方的 SQLAlchemy 元数据拖进来，跨域耦合 + 循环 import。

守卫示例：`backend/tests/test_analysis_import_hygiene.py` 扫描 analysis 包，静态 import 与
`importlib.import_module` / `__import__` 的动态目标指向 `app.marketdata.infrastructure.*`
即红；其它域可照此加守卫。投影列建议显式声明类型：这是**契约与方言无关性**的要求
（Postgres/asyncpg 运行时不依赖它——不声明类型的列同样返回 Decimal/date/反序列化后的
JSON 对象），不是运行时正确性的前提。

### 要复用对端已经写好的装配：owner 域公开面，或上提到组合根

对端已经有一条多表装配（唤醒行情快照、agent 环境快照、配置中心的两把总闸……），
`table()` 投影等于把它重写一遍。这时只有两条合规走法，**都不是**在 A 域 `application`
里 `new` B 域的仓储：

```python
# ✅ 走法 1：入口放在 owner 域的 application 层，只做再导出，实现仍只有一处
# backend/app/agent/application/agent_gates.py
from app.agent.infrastructure.local_tools import is_local_tools_allowed
from app.agent.infrastructure.web_gate import is_web_allowed

__all__ = ["is_local_tools_allowed", "is_web_allowed"]

# 调用方（identity 的用例）依赖 agent 的公开面，不认识 agent 的 infra
# backend/app/identity/application/prompt_identity.py
from app.agent.application.agent_gates import is_local_tools_allowed, is_web_allowed
```

```python
# ✅ 走法 2：装配上提到组合根（api 路由 / `main.py`），application 只收算好的数据
# backend/app/shared/events/api/routes.py —— api 层不受 application 的依赖方向限制
quote = await GetWakeQuoteSnapshot(SqlWakeSnapshotRepository(session), ...).execute(...)
await freeze_prompt_claim(session, item, quote_snapshot=payload_or_none(quote))
# `agent/application/prompt_claim.py` 里不再出现 `app.analysis.infrastructure`
```

为什么这不算「把违规挪个地方」：门禁拦的是**跨域**摸对端存储实现；
`owner 域 application → 本域 infrastructure` 是既有常态（见上面的分层表），组合根装配
更是它的本职。封装层必须是**再导出**而不是抄一份判定——
`backend/tests/test_layering_application_imports.py` 用 `is` 同一性断言钉住，
两份逻辑迟早漂移，漂移的往往是权限闸门。

跨域调对端的**用例**（`app.<别域>.application.…`）不在本门禁范围：那是用例之间的编排，
只有 `infrastructure`（表 / ORM 元数据 / 外部容器）不许跨域。

### 写：只发事件

```python
# ✅ 发布事件，由订阅方自己落地
await event_bus.publish(
    type="trading.order_filled",
    subject_type="order", subject_id=order.id,
    payload={...}, dedupe_key=f"filled:{order.id}",
)
```

事件字段：`type / severity / subject_type / subject_id / payload / dedupe_key / origin / trace_id / created_at`。
消费语义 at-least-once + `dedupe_key` 幂等（见 `docs/event-catalog.md`）。

## 已知存量（4 处，别再加）

`application` 层 import 别的域 `infrastructure` 的历史遗留，白名单在
`scripts/baseline.txt`：

| 文件 | 跨域 |
|---|---|
| `backend/app/identity/application/skill_package.py` | → `app.strategy.infrastructure.seed` |
| `backend/app/strategy/application/backtest.py` | → `app.marketdata.infrastructure.models` |
| `backend/app/system/application/data_repair.py` | → `app.analysis.infrastructure.repository` |
| `backend/app/system/application/scheduler.py` | → `app.marketdata.infrastructure.container` |

新代码不许加第 5 处。要动这些文件时顺手拆（组合根 / 一次性脚本 / 种子读取都该走 port）。

## 自检

```bash
python .claude/skills/arena-backend/scripts/check-layering.py
(cd backend && python -m pytest tests/test_layering_application_imports.py -q)
```

脚本输出 `0 个新增违规, 4 个存量` + 退出码 0 才算过。第二道是同一规矩的 pytest 守卫
（扫 `agent` / `identity` / `system` 三域 `application`，含动态 import），并把存量清单与
`scripts/baseline.txt` 逐条对齐——**想靠加白名单变绿会直接把守卫写红**。
