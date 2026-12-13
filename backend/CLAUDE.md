# 后端规范（backend/CLAUDE.md）

> 在 `backend/` 目录下开发时，本规范优先级高于根 CLAUDE.md 的通用条款。违反本规范的代码不算完成。

## 1. 目录结构：DDD 四层 + 9 业务领域

```
backend/app/
├── core/                 # 配置、日志、依赖注入（非业务领域）
├── shared/               # 共享内核：kernel / security(防护层) / infra / events(事件中枢)
├── marketdata/           # 市场数据
├── analysis/             # 分析
├── strategy/             # 策略（Role/Playbook/Plan）
├── trading/              # 交易（订单状态机 + 风控）
├── agent/                # 编排（Agent Bridge + MCP Server 注册 + 订阅/唤醒）
├── identity/             # 身份接入（apikey 认证/授权/配额）
├── competition/          # 竞技（赛制/战绩/排行榜）
├── system/               # 系统调度（dispatcher + 定时任务）
└── notification/         # 通知（站内信 / 通道 / Push 唤醒）
```

每领域四层：

```
marketdata/
├── domain/        # 纯业务实体 + port（零框架依赖）
├── application/   # 用例（GetKline / SyncZtPool / …）
├── infrastructure/ # adapter 实现 port（数据源 / 仓储 / 网关）
└── api/           # REST 路由 + MCP 工具
```

**依赖单向**：`api → application → domain ← infrastructure`。`domain` 不得 import fastapi/sqlalchemy/httpx 等任何框架。
**`application` 不得 import 别的域的 `infrastructure`**：要复用对端的取数装配，走 owner 域的
application 公开面，或把装配上提到组合根（api 路由 / `main.py`）——见
`.claude/skills/arena-backend/reference/layering.md`。两道守卫：`check-layering.py`（带 4 条历史
存量白名单）与 `tests/test_layering_application_imports.py`（同一规矩的 pytest 守卫，加白名单会让它红）。

## 2. 命名规范

- **application service 用动词**：`GetKline` / `SyncZtPool` / `PlaceOrder` / `CancelOrder`。
- **domain 实体用名词**：`Stock` / `Order` / `Plan` / `Event`。
- **adapter 命名 `XxxAdapter`**：`EastmoneyAdapter` / `ClsAdapter` / `PostgresEventStore`。
- **port 命名 `XxxPort`**（domain 里定义的接口，infrastructure 实现）。
- 文件名 snake_case，类名 PascalCase，函数 snake_case。

## 3. 工具 / API 返回统一结构

所有 MCP 工具和读接口返回统一四段：

```json
{
  "fact": "……",        // 事实（代码算出来的数值/结果）
  "gap": "……",          // 缺失/不确定（拿不到就明说，不填 0）
  "evidence": "……",     // 依据（数据来源、口径）
  "as_of": "2026-11-12T10:30:00+08:00"   // 事实时点
}
```

**铁律**：不把「拿不到数据」当成「数据为 0」——缺就返回 `gap` 并说明。涨停价、连板数、账户净值以数据库为准。

## 4. 时间语义（必读 docs/time-semantics.md）

- 数据强制双时间戳 `as_of` + `ingested_at`，**禁止拿 `now()` 冒充 `as_of`**。
- "昨日"按交易日历回溯，不按 `datetime - 1 day`。
- 采集任务遵守采集对齐（涨停池 15:05 后、龙虎榜 16:00 后、竞价 09:25 后）。
- 时间字段 `timestamptz`，交易日字段 `trade_date`。

## 5. 错误处理

- 领域错误抛**领域异常**（`DomainError` 子类），api 层统一捕获转 HTTP/MCP 错误码。
- 外部数据源失败**不抛到 agent**，转成 `gap` 或降级结果，但必须落结构化日志（带 trace_id，warning/error）。
- 交易写入（下单/撤单/改仓位）必须经风控前置检查，越权/超限**直接拒单**。

## 6. 风控（trading 领域）

- **前置检查**：涨跌停价 / 价格笼子（科创创业） / 单票上限 / 总仓位 / 当日亏损 / 流动性 / 禁买池 / 重复单（详见 docs/risk-control.md 四道关）。
- **熔断**：角色级（单 agent 超限）+ 全局级（`freeze_all` / `deleverage` / `flatten`）+ kill_switch 紧急停止。
- **订单状态机**：`submitted → partial → filled / cancelled`，**无 `rejected`**——风控拒单在前置发生，拒单不入队（见 docs/trading-engine.md）。

## 7. 事件中枢（shared/events）

- 一切平台 ↔ agent 通信走 `shared/events` 持久化事件流（见 docs/agent-bridge.md）。
- 事件字段：`type/severity/subject_type/subject_id/payload/dedupe_key/origin/trace_id/created_at`。
- 消费语义：at-least-once + 幂等去重（`dedupe_key` unique）。

## 8. 新增一个功能的标准流程

1. 确定归属领域（查 docs/architecture.md）。
2. domain 层定义实体 + port。
3. application 层写用例（动词命名）。
4. infrastructure 层写 adapter 实现 port。
5. api 层暴露 REST 路由 +（如 agent 可用）MCP 工具，返回 `{fact,gap,evidence,as_of}`。
6. 迁移：`cd backend && alembic revision --autogenerate`，**只加不改**历史迁移。
7. 跑 `pytest` + `mypy`，说"已落地"前先验证。

### 测试库（必读）

测试会写 `oms_order` / `oms_trade` / `oms_ledger` / `oms_position` 等交易表，
**不许连生产库**（2026-12-08 事故：在生产库上跑全量 pytest，假行情 + `matcher_force_session`
撮合出了真实账户的止损成交）。`tests/conftest.py` 导入期会拦：目标库名是 `ashare_arena`
且没显式放行时，整个会话直接 exit(3)。

```bash
export ARENA_TEST_DATABASE_URL=postgresql+asyncpg://ashare_arena_app:***@127.0.0.1:5432/ashare_arena_test
createdb -O ashare_arena_app ashare_arena_test        # 首次
DATABASE_URL=$ARENA_TEST_DATABASE_URL alembic upgrade head
pytest -m "not env_data"                              # 测试库天然空库，env_data 自动 skip

# 只读自检确需生产库：
ARENA_TEST_ALLOW_PROD_DB=1 pytest tests/test_xxx.py
```

## 9. 技术栈约定

- Python 3.12 + FastAPI + SQLAlchemy 2.0(async) + Alembic + PostgreSQL(asyncpg) + pydantic v2 + apscheduler + httpx + pandas + mcp。
- **Redis / arq 是目标态依赖，当前代码不连**：`redis_url` 只是配置项（`app/core/config.py`），缓存是进程内 TTLCache（`app/shared/infra/cache.py`）；单进程可用，多进程部署前再补。
- 抓取用 `httpx.AsyncClient`（异步）；pandas 等 CPU 密集操作用 `anyio.to_thread.run_sync` 丢线程池。
- 环境变量读 `app/core/config.py` 的 Settings，不散落 `os.environ`。

## 10. 可观测性与审计（见 docs/observability.md）

- **全程带 trace_id**：每笔业务链路从采集到下单贯穿同一 trace_id，跨领域/队列/进程不丢（`TraceContext` 在 `shared/kernel`）。
- **结构化日志**：structlog，统一字段 `ts/level/trace_id/span_id/module/event/ctx`；关键环节 info，可恢复 warning，需处理 error。
- **指标**：prometheus-client，技术指标（QPS/延迟/错误率）+ 业务指标（下单数/唤醒数/风控拒绝数）。
- **审计 append-only**：agent 每个「改变状态」的操作（下单/撤单/改计划/订阅/创建事件/报名…）调 `shared/audit.record()` 落 `audit_log`，只 insert 不 update/delete；纯读不记审计。
- 审计字段：`actor_type/actor_id/action/subject_type/subject_id/trace_id/result(success|rejected|failed)/detail(jsonb)/source`。
