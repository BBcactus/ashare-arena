---
title: 全项目一致性审计（2026-11-23）
aliases: [consistency-audit, 一致性审计]
status: implemented
updated: 2026-12-11
tags: [audit, api, data-model, contract]
code_anchor: backend/app/shared/kernel/query.py
---

# 全项目一致性审计（2026-11-23）

> 起因：`/api/v1/market/**` 的日期参数叫 `date`，`/api/v1/analysis/**` 叫 `trade_date`。
> FastAPI 对未知查询参数**静默忽略**，前端传错名字不报错、只悄悄降级（涨停天梯「切不了日期」查了半天就是这个）。
> 本审计把同类「不报错、只降级」的不统一逐条列出，能机械修的当片修掉，其余标明 breaking 与建议口径。

## 0. 结论速览

- 共 **59 条**，9 个分类；其中 **24 条 breaking**（改对外契约或表结构，本片一律不动）。
- 本片修了 **14 条**：日期参数兼容层（1）、前端标签/单位 bug（7）、MCP 描述（1）、文档补全（5）。
- item 103 追加 **6 条**（B3/B4/C1/C2/C3/C5），C7 判为不可修。**审计 C 类的单位口径现已统一为 ratio**；仓里还剩一条不在本清单里的存量百分数（`/my/overview` 的 `total_pnl_pct`），见 `docs/standards/api-contract.md` §5.2。
- 新增防回归测试 `backend/tests/test_query_param_contract.py`：路由日期参数必须双名、前端所有查询键必须被后端声明（见 §10）。
- **最重要的一条结论**：这次真正会静默出错的是「参数名/字段名对不上」，不是「值算错」；所以修复优先加**别名**，绝不删旧名。

### 三个最该优先排期的 breaking 项

1. ~~**B3 换手率同名不同义**~~ **已修（item 103）**：`candidates.turnover` / `seal_pct` 已迁到 `RATIO` 并回填历史行，全仓 `*_pct` 单一 ratio 口径，`ENGINE_VERSION` 升 `v3`。剩下的同类风险是「新字段又写成百分数」，由 `test_serialization_contract.py` 的 `abs(v) <= 1` 断言挡住。
2. **D1 时间出口两套**：同样的 `as_of`/`created_at`，一部分接口返 `+08:00`，一部分返 `+00:00`。前端目前靠 Intl 兼容没炸，但 agent 直接读 ISO 串做判断时会差 8 小时（历史上已出过「首次封板 01:25」）。建议统一走 `to_beijing_iso`，按域分批改并加契约测试。
3. **F1 参数校验 422 不走 envelope**：FastAPI 的 `RequestValidationError` 仍返回 `{"detail":[...]}`，前端 `readEnvelope` 只认 `message`，用户只看到「请求失败：HTTP 422」。这是错误响应体系唯一的缺口，也是 agent 调 MCP/REST 时最难自诊断的一类。

## 1. 查询参数命名（9 条，breaking 4）

| ID | 文件:行 | 现状 | 应统一成 | breaking | 本片 |
|---|---|---|---|---|---|
| A1 | `backend/app/marketdata/api/routes.py:25,27`；`backend/app/analysis/api/routes.py:31,35` | market wire 名 `date`；analysis wire 名 `trade_date`；Python 参数名都叫 `trade_date` | 规范名 `trade_date`，`date` 作为历史别名**同时接收** | 否（纯新增） | ✅ 已修：`TradeDateParam` 双名兼容 |
| A2 | `backend/app/competition/api/routes.py:165-182`；`backend/app/shared/events/api/routes.py`（`/events`） | 分页 `limit`/`offset` | 列表统一 `page`/`page_size`（或明确「游标型接口」例外） | 是 | 🟡 部分（item 106：竞技 2 个已收 `page/page_size`；`/events` 按「游标型例外」保留，见 api-contract §2.2 例外表） |
| A3 | `backend/app/shared/events/api/admin_events_routes.py:207-208`；`backend/app/system/api/admin_audit_routes.py:170-171`；`backend/app/notification/api/admin_routes.py:113-114` | 事件检索用 `from`/`to`；审计/通知用 `since`/`until` | 统一 `since`/`until`（`from` 是 Python 关键字，本来就要 `from_` 转一次） | 是 | ❌ 排期 |
| A4 | `backend/app/shared/events/api/admin_events_routes.py:204` | 按 agent 筛用 `agent`；其余接口用 `agent_id` | `agent_id` | 是 | ❌ 排期 |
| A5 | `backend/app/agent/api/rooms_routes.py:142-143` | `with=preview|none` | `with_preview=true|false` 或 `include_preview` | 是 | ❌ 排期 |
| A6 | `backend/app/trading/api/admin_risk_routes.py:55-60` | `/admin/risk/status?status=active`，参数名与资源同名 | `state` 或 `breaker_status` | 否（纯可读性） | ❌ 排期 |
| A7 | `backend/app/shared/events/api/admin_events_routes.py:200-201` | 复数 Python 参数 + 单数 alias（`type`/`severity`） | 这是**正例**：对外单数、对内复数，保持 | 否 | 记录 |
| A8 | `backend/app/marketdata/api/routes.py:53` | 批量行情 `?codes=`（复数），单票路径 `{code}` | 语义不同，保持；不要再造 `symbol`/`secid` | 否 | 记录 |
| A9 | `frontend/src/pages/*` 的 `/market/limit-up?date=` | 这是 **react-router 前端路由**，不是 API | 不要按「参数名不一致」去改 | 否 | 记录（防误改） |

**日期参数矩阵**（前端调用点 → 后端接口 → 两边名字）：

| 前端调用点 | 后端接口 | 前端传 | 后端收（改前） | 后端收（改后） |
|---|---|---|---|---|
| `frontend/src/lib/queries.ts:140,153` | `GET /api/v1/market/limit-up-pool` | `date` | `date` | `trade_date` / `date` |
| `frontend/src/lib/queries.ts:207` | `GET /api/v1/market/limit-up-ladder` | `date` | `date` | `trade_date` / `date` |
| `frontend/src/lib/queries.ts:356` | `GET /api/v1/market/dragon-tiger` | `date` | `date` | `trade_date` / `date` |
| `frontend/src/lib/queries.ts:396` | `GET /api/v1/market/broken-board-pool` | `date` | `date` | `trade_date` / `date` |
| `frontend/src/lib/queries.ts:493,527` | `GET /api/v1/market/minute/{code}`、`/market/news` | `date` | `date` | `trade_date` / `date` |
| `frontend/src/lib/queries.ts:547,562` | `GET /api/v1/analysis/candidates` | `trade_date` | `trade_date` | `trade_date` / `date` |
| `backend/app/agent/api/mcp_server.py:466-473` | `GET /api/v1/market/dragon-tiger` | `date` | `date` | 同左（MCP 本片不改行为） |

## 2. 同一概念两个名字（7 条，breaking 7）

| ID | 位置 | 现状 | 建议口径 | breaking | 本片 |
|---|---|---|---|---|---|
| B1 | `backend/app/marketdata/domain/models.py:254,261`；`backend/app/analysis/infrastructure/models.py:38`；`docs/api-reference.md:158` | 连板数三处三名：`zt_pool.limit_days`、`candidates.board_count`、天梯 `max_days` | 对外统一 `board_count`；列名迁移到 `board_count`（`limit_days` 留视图/别名） | 是 | ❌ 排期 |
| B2 | `backend/app/marketdata/domain/models.py:249`；`backend/app/analysis/infrastructure/models.py:49` | 首封时间：`first_limit_time`（datetime） / `first_seal`（time） | 对外 `first_limit_time`；`candidates.first_seal` 只作派生列并注明是 `time` | 是 | ❌ 排期 |
| B3 | `backend/app/marketdata/domain/models.py:255`；`backend/app/analysis/infrastructure/models.py:43`；`docs/data-model.md:1187` | **换手率同名不同义**：`turnover_pct` 是 ratio，`candidates.turnover` 是百分数 | 列名与单位一起迁移：`turnover_pct` + ratio（打分入口不再 ×100） | 是 | ✅ 已修（item 103）：列改 `RATIO`、迁移 `20261211_candidates_ratio`、回填 `scripts/backfill_candidates_ratio.py`、`ENGINE_VERSION=v3` |
| B4 | `backend/app/marketdata/domain/models.py:257`；`backend/app/analysis/infrastructure/models.py:42` | 封单比：`seal_ratio`（ratio） / `seal_pct`（百分数） | 同上，统一 `seal_ratio` + ratio | 是 | ✅ 已修（item 103，同 B3） |
| B5 | `backend/app/marketdata/infrastructure/sync_repository.py:1388-1400`；`backend/app/marketdata/domain/models.py:539` | 板块标识：`sector`（名称）、`sector_code`、`board_code` 三种 | 库里 `board_code` 为主键，展示用 `board_name`；`sector` 只作人类可读冗余 | 是 | ❌ 排期 |
| B6 | `backend/app/marketdata/infrastructure/models.py:293,310,566,600`；`backend/app/marketdata/domain/models.py:539,558` | 主力净额：库列 `main_net`，对外字段 `net_inflow` | 对外统一 `net_inflow`（已在用），库列保留 `main_net` 并加注释 | 是（改对外才 breaking） | ❌ 排期 |
| B7 | `backend/app/marketdata/domain/models.py`（`secid` 仅东财口径）；`backend/app/marketdata/api/routes.py` | `code`（6 位）与 `secid`（`1.600000`）混用在不同层 | `code` 为业务唯一标识；`secid` 只允许出现在 adapter 内部 | 是（对外暴露时） | ❌ 排期 |

## 3. 单位约定（8 条，breaking 5）

| ID | 位置 | 现状 | 应统一成 | breaking | 本片 |
|---|---|---|---|---|---|
| C1 | `backend/app/marketdata/domain/sentiment.py:39,54` | 历史 `emotion_daily` 存百分数（-3.4），新引擎写 ratio（0.0769），读时 `/100` 兼容 | ratio；一次性回填历史行，删兼容分支 | 是（数据迁移） | ✅ 已修（`normalize_premium_ratio` 阈值 `PREMIUM_RATIO_MAX=0.30` + `scripts/normalize_pct_columns.py` 幂等回填，`RATIO_SINCE=2026-11-23`） |
| C2 | `backend/app/analysis/infrastructure/models.py:42-43`；`docs/data-model.md:1199` | `seal_pct`/`turnover` 存百分数，与 marketdata ratio 差 100 倍 | 见 B3/B4 | 是 | ✅ 已修（item 103，同 B3） |
| C3 | `backend/app/marketdata/infrastructure/eastmoney.py:1067`；`backend/app/marketdata/infrastructure/db_snapshot.py:351` | `net_inflow_pct` 直接存上游百分数（3.5），全仓其他 `*_pct` 都是 ratio；**且两条产线键名分叉**（东财发 `net_inflow_pct`，本地库发 `main_pct`） | 改 ratio（`/100`），两条产线同键名 | 是（数据迁移） | ✅ 已修（item 103：`eastmoney.py` 走 `_ratio(f184)`；`db_snapshot.py` 的 `level` 键 `main_pct` → `net_inflow_pct`） |
| C4 | `backend/app/shared/infra/columns.py`（`RATIO` / `PCT` 都是 ratio 语义）；`backend/app/competition/infrastructure/models.py:78-82`；`backend/app/identity/infrastructure/models.py:53` | 两个类型名都表示 ratio，`PCT` 易被误读为百分数 | 删 `PCT`，统一 `RATIO`（纯类型别名替换，无数据变化） | 否 | ❌ 排期 |
| C5 | `backend/app/marketdata/application/search.py:64-84,163,198` | **同一响应里 `change_pct` 两种单位**：`stocks[]`/`sectors[]` 是 ratio，`indexes[]`/`overseas[]` 是百分数 | 全响应统一 ratio；前端 `global-search.tsx:134,165` 相应去掉 `*100` | 是（API 契约） | ✅ 已修（item 103：后端出口 `round(v/100,4)`；前端 5 处 `formatPercent(...*100)` 收口 `formatRatioPct`；`grep -rn 'formatPercent' frontend/src` 零消费） |
| C6 | `frontend/src/pages/admin/AdminAgentsPage.tsx:599-601` | mandate 是 ratio（默认 0.20），详情用 `formatPercent` 直显 → **+0.20%**（应为 +20%）；同文件编辑态用 `ratioToPercent` 是对的 | 显示前 `ratioToPercent` | 否（纯展示 bug） | ✅ 已修 |
| C7 | 历史导入器（已不在仓库，仅本机 `D:/projects/ashare-arena/backend/scripts/__pycache__/import_from_longtou.cpython-312.pyc`） | 只对 `pools`/`zb`/`dt` 做 ÷100，`flows`/`sector-flow`/`lhb`/`overseas` 库内是百分数 | 先盘点受影响的库内行，再统一回填 ratio；脚本必须重新入库 | 是（数据迁移） | ❌ 不可修（脚本已不在仓库，无源可改；库内受影响行需另行盘点） |
| C8 | `frontend/src/lib/format.ts:25-45` | `formatRatioPct`（×100）与 `formatPercent`（原值）并存，靠调用方记字段单位 | 字段名带单位（`*_ratio` / `*_pct`），或生成类型标注；短期在 `docs/data-model.md` 列表 | 否 | 记录 |

**已核对不算 bug 的乘除**（避免下次重复排查）：`sector-rank-list.tsx:162` 的 `*100` 与后端 ratio 口径一致（保留）。~~`global-search.tsx:134,165`~~、~~`AuctionPage.tsx:150`~~、~~`index-ticker.tsx:43`~~、~~`overseas-card.tsx:39`~~、~~`sector-flow-board.tsx:92`~~ 曾用 `formatPercent` 原值也「正确」，但那种写法让「一个字段一种单位」无法用 grep 门禁，item 103 已统一收口到 `formatRatioPct`。

## 4. 时间与时区（7 条，breaking 3）

| ID | 位置 | 现状 | 应统一成 | breaking | 本片 |
|---|---|---|---|---|---|
| D1 | `backend/app/agent/application/{chat,feed,rooms,turns,wake,watchlist,workspace}.py`、`backend/app/agent/domain/models.py`、`backend/app/competition/application/contests.py`、`backend/app/competition/domain/models.py`、`backend/app/identity/api/*.py`、`backend/app/agent/api/{routes,admin_agent_routes}.py` | 大量 `dt.isoformat()` 直出 UTC（`+00:00`），与 `to_beijing_iso`（`+08:00`）并存 | 面向前端/agent 的时刻统一 `to_beijing_iso`；库内仍 UTC | 是（API 输出变化） | ❌ 排期 |
| D2 | `docs/api-reference.md:21` | 文档声称「面向 UI 的时刻一律 +08:00」，但 D1 的接口返 `+00:00` | 先按域清点再改文档；改码前文档不写绝对话 | 否（文档侧） | ✅ 已加限定（见 §8 H1） |
| D3 | `backend/app/system/api/admin_audit_routes.py:104-109` | 无时区的 `since`/`until` 按「上海墙上时间」解释（`to_utc`） | 保持，但所有时间参数文档必须写明「无偏移=Asia/Shanghai」 | 否 | 记录 |
| D4 | `backend/app/marketdata/application/search.py:163,166`；`backend/app/marketdata/application/get_snapshot.py:101` | 同一个 `as_of` 键：有的接口是 datetime，有的是 `YYYY-MM-DD` 日期串 | 日期用 `trade_date`/`as_of_date`，时刻用 `as_of` | 是（API 契约） | ❌ 排期 |
| D5 | `backend/app/agent/api/mcp_server.py:463`；`backend/app/marketdata/api/routes.py:174-201` | 龙虎榜 item 用 `date`，板块/情绪用 `trade_date`；MCP 描述也写 `fact.date` | 统一 `trade_date`（保留 `date` 一版兼容） | 是（API 契约） | ❌ 排期 |
| D6 | `frontend/src/components/market/limit-up-board.tsx:17`；`emotion-trend.tsx:77,79`；`capital-lhb-card.tsx:57`；`KlineChart.tsx:70` | `.slice()` 只切日期串或非法值兜底 | 无动作；`format.ts` 已委托 `time.ts` | 否 | 记录 |
| D7 | `backend/app/shared/infra/columns.py:18` | ORM 全 `DateTime(timezone=True)`，无 naive 列 | 保持；新增列必须用 `TZ` | 否 | 记录 |

## 5. 枚举与中文标签（8 条，breaking 0）

| ID | 位置 | 现状 | 应统一成 | 本片 |
|---|---|---|---|---|
| E1 | `frontend/src/pages/admin/AdminDashboardPage.tsx`（原 `:45`） | 本地 `CONTEST_STATUS_LABEL` 键是 `pending/running/finished/cancelled`，真实 `ContestStatus` 是 8 态 → draft/published/applying/settling/archived 裸英文 | `labels.ts` 的 `CONTEST_STATUS_LABEL` | ✅ 已修 |
| E2 | `frontend/src/pages/admin/AdminContestsPage.tsx`（原 `:58`） | 第二份 `STATUS_LABEL`，值与 `CONTEST_STATUS_LABEL` 完全相同 | 同上 | ✅ 已修 |
| E3 | `frontend/src/pages/AccountDetailPage.tsx`（原 `:37`） | 第三份 agent 状态表（运行中/已暂停/已停用） | `AGENT_STATUS_LABEL` + `labelOf`（文案统一为活跃/暂停/停用） | ✅ 已修 |
| E4 | `frontend/src/pages/AgentDetailPage.tsx`（原 `:52`） | 第四份，同上 | 同上 | ✅ 已修 |
| E5 | `frontend/src/pages/admin/AdminStrategyPage.tsx`（原 `:52,58`） | 本地 SOURCE_LABEL/STATUS_LABEL；source 文案「用户/智能体」与 labels「公共/Agent」不同 | `STRATEGY_SOURCE_LABEL` / `STRATEGY_STATUS_LABEL` | ✅ 已修 |
| E6 | `frontend/src/pages/admin/AdminAdminsPage.tsx`（原 `:38`）、`frontend/src/components/admin/admin-layout.tsx`（原 `:15`） | 两份 ROLE_LABEL，措辞不同（超管/运营/分析/只读 vs 超级管理员/…/分析员） | `labels.ts` 的 `ADMIN_ROLE_LABEL` + `adminRoleLabel` | ✅ 已修 |
| E7 | `backend/app/system/domain/datasource.py:105`；`frontend/src/pages/admin/AdminDatasourcesPage.tsx:504,661` | 后端 `kind: str` 自由字符串，前端原样渲染 | 后端补 `StrEnum`，前端补 `Record<Kind,string>` | ❌ 排期 |
| E8 | `frontend/src/components/chat/chat-header.tsx:54`；`frontend/src/components/arena/leaderboard-table.tsx:69` | 渲染 `me.role` / `row.role` | 已核实是 agent/用户**中文角色名**，不是枚举码 | 记录 |

> 标准做法：`frontend/src/lib/labels.ts` 的 `Record<Union,string>` + `labelOf`（未知值原样返回，不吞）。

## 6. 错误响应（6 条，breaking 3）

| ID | 位置 | 现状 | 应统一成 | breaking | 本片 |
|---|---|---|---|---|---|
| F1 | `backend/app/main.py:461-472` | 只注册 `DomainError` 与兜底 `Exception`；FastAPI `RequestValidationError` 返 `{"detail":[...]}` | 注册 `RequestValidationError` handler，转 `api_error(422, code="invalid_argument.validation")` | 是（客户端解析） | ❌ 排期 |
| F2 | `backend/app/shared/kernel/envelope.py` | 外层 `code` 是 HTTP int，内层 `data.code` 是领域字符串，同名不同型 | 外层改名 `status` 或保留但文档写死；内层 `code` 为唯一业务码 | 是 | ❌ 排期 |
| F3 | `backend/app/shared/kernel/errors.py:14,36`；`backend/app/agent/application/rooms.py:32`；`backend/app/agent/application/watchlist.py:31` | 同类入参错误：通用 422，房间/自选 400 | `docs/chat-ui.md` §5 有约定，但与全局 422 冲突；建议统一 422，聊天页文档同步 | 是 | ❌ 排期 |
| F4 | `docs/api-reference.md:19-20` | 只写 HTTP 码语义，未写 body 形状与 422 例外 | 补 envelope 结构 + 422 现状 | 否 | ✅ 已补 |
| F5 | `frontend/src/lib/api.ts`（`readEnvelope`） | 非 envelope 响应只显示「请求失败：HTTP N」，无字段级 detail | F1 修完后自然消除；短期把 `detail[0].msg` 兜出来 | 否 | ❌ 排期 |
| F6 | `backend/tests/` | 已测 `DomainError.http_status`，但没有「所有错误类 code 符合 `domain.action.reason`」的断言 | 加一条反射测试（`__subclasses__` 递归），格式不合法即失败 | 否 | ❌ 排期 |

## 7. MCP 与 REST 的对应（5 条，breaking 2）

| ID | 位置 | 现状 | 应统一成 | breaking | 本片 |
|---|---|---|---|---|---|
| G1 | `backend/app/agent/api/mcp_server.py:466-473` | `dragon_tiger_get(date=...)`，其余行情工具用 `trade_date` | 对外参数统一 `trade_date`（保留 `date` 一版） | 是（MCP 契约） | ❌ 排期（本片不改 MCP 行为） |
| G2 | `backend/app/agent/api/mcp_server.py:1099-1104`；`backend/app/agent/infrastructure/sql_repository.py:330` | `note_list` 描述写「模糊筛」，仓储是 `subject == subject` 精确相等 | 描述改成「精确匹配」 | 否 | ✅ 已修 |
| G3 | `docs/mcp-tools.md:177` | 工具名 `*_get`（单条）/`*_list`（列表）/`*_query`（交易查询）/`*_create`/`*_update` | 已成体系，保持；新增工具按此分类命名 | 否 | 记录 |
| G4 | `docs/mcp-tools.md:66`；`docs/mcp-tools.md:177`；`backend/app/identity/api/SKILL.md:51` | 工具数 67，三处一致 | 保持；改工具时三处同步（已有 inventory 测试） | 否 | 记录 |
| G5 | `backend/app/agent/api/mcp_server.py:463` | 龙虎榜返回 `fact.date`，其他行情返回 `fact.trade_date` | 统一 `fact.trade_date` | 是（MCP 契约） | ❌ 排期 |

## 8. 文档与代码漂移（5 条，breaking 0）

| ID | 位置 | 现状 | 处理 | 本片 |
|---|---|---|---|---|
| H1 | `docs/api-reference.md:155-207` | 只写 `?date=`，未写 `trade_date` 也收 | 补「两个都收，推荐 `trade_date`」 | ✅ 已修 |
| H2 | `backend/.env.example`（原 37 键） | 与 `backend/app/core/config.py`（73 字段）不一致，缺 36 键 | 补齐并分组注释 | ✅ 已修 |
| H3 | `docs/api-reference.md:19-20` | 未写 422 body 不是 envelope | 补说明 | ✅ 已修 |
| H4 | `docs/glossary.md:26-27` | 「连板」只有概念，没有字段名映射（`limit_days`/`board_count`/`max_days`） | 补字段映射脚注 | ✅ 已修 |
| H5 | `docs/changelog.md` | 本片改动尚未记录 | append 一条 | ✅ 已修 |

## 9. 配置项命名（4 条，breaking 0）

| ID | 位置 | 现状 | 建议 | 本片 |
|---|---|---|---|---|
| I1 | `backend/app/core/config.py`（73 字段） vs `backend/.env.example` | 缺 36 键，部署者不知道有这些开关 | 见 H2 | ✅ 已修 |
| I2 | `backend/app/agent/api/mcp_server.py:32-39`；`mcp_http.py:26`；`backend/app/agent/listener/{runner,__main__,installer}.py` | 服务端用 pydantic `Settings`，MCP/listener 用零散 `os.environ.get("ARENA_*")`，无默认值文档 | 建 `agent_client_settings` 或至少 `.env.example` 单列 `ARENA_*` 段 | ❌ 排期 |
| I3 | `backend/app/core/config.py` | 字段 snake_case、环境变量大写（pydantic 大小写不敏感），风格本身一致 | 保持；新增配置一律进 `Settings` | 记录 |
| I4 | `backend/.env.example` | `DEFAULT_MAX_POSITION_PCT=0.20` 等默认值写死在示例里，与 `config.py` 双份 | 示例只留注释与占位，默认值单一来源 | ❌ 排期 |

## 10. 本片实际修复清单（逐条）

1. A1：`backend/app/shared/kernel/query.py` 新增 `TradeDateParam`；market/analysis 全部日期接口同时收 `trade_date`（规范名）与 `date`（历史别名），冲突报 `invalid_argument.conflicting_trade_date`。旧名不删。
2. C6：`frontend/src/pages/admin/AdminAgentsPage.tsx:599-601` mandate 展示补 `ratioToPercent`（+0.20% → +20%）。
3. E1：`AdminDashboardPage.tsx` 删错误键的 `CONTEST_STATUS_LABEL`，改用 `labels.ts`。
4. E2：`AdminContestsPage.tsx` 删重复 `STATUS_LABEL`。
5. E3/E4：`AccountDetailPage.tsx`、`AgentDetailPage.tsx` 删本地 agent 状态表，统一 `AGENT_STATUS_LABEL`。
6. E5：`AdminStrategyPage.tsx` 删本地 SOURCE/STATUS 表，统一 labels。
7. E6：`AdminAdminsPage.tsx`、`admin-layout.tsx` 删两份 ROLE_LABEL，统一 `adminRoleLabel`。
8. G2：`mcp_server.py` `note_list` 描述改为「精确匹配」（仓储本来就是精确相等）。
9. H1/H3：`docs/api-reference.md` 写清日期双名与 422 body 现状。
10. H2：`backend/.env.example` 补齐到 73 键。
11. H4：`docs/glossary.md` 补连板字段映射。
12. H5：`docs/changelog.md` 追加本片记录。
13. 新增 `backend/tests/test_query_param_contract.py`：
    - 所有带日期参数的路由必须同时接受 `trade_date` 与 `date`；
    - 静态扫描 `frontend/src/**/*.ts{,x}` 的 `apiGet`/`apiDelete`/`apiGetBlob`/`adminRequest` 调用，查询键必须出现在对应后端路由的 query 参数里。
14. `docs/consistency-audit-2026-11-23.md`（本文）。

## 11. 未做 / 边界说明

> 本节写的是**本片（`967a6fc`）**的边界。item 103 已补上其中 B3/B4/C1/C2/C3/C5 的单位迁移，见 §13。

- 未改表列名（item 103 已加迁移 `20261211_candidates_ratio`，alembic 仍单头）。
- 未改对外 JSON 字段名、未动单位口径（item 103 已收敛 C1/C2/C3/C5；C7 因导入器不在仓库不可修）。
- 未改 `backend/app/agent/api/mcp_server.py` 的工具行为，只改 description。
- ~~未改 `frontend/src/pages/CandidatesPage.tsx`、`frontend/src/lib/queries.ts`、`frontend/src/lib/types.ts`（另一个 worker 在改）~~ —— item 103 已改（B3/B4 的 ratio 消费端）。
- 本 worktree 的 8700 端口跑的是主 checkout `D:\projects\ashare-arena` 的进程，按要求未重启；因此 A1 的「真机静默忽略→双名生效」只能靠 OpenAPI 内省 + 单测证明，主 checkout 合并后应在 8700 复测一次 `GET /api/v1/market/limit-up-pool?trade_date=2020-01-02`。

## 12. 门禁与实测（2026-11-23）

全部在 worktree `C:\Users\Administrator\orca\workspaces\ashare-arena\gannet` 跑，后端解释器 `/d/projects/ashare-arena/backend/.venv/Scripts/python.exe`：

```
$ python -m pytest tests -q
1702 passed, 5 skipped, 1 warning in 43.78s

$ python -m pytest tests/test_query_param_contract.py -q
4 passed in 3.13s

$ python -m ruff check app tests
All checks passed!

$ python -m alembic heads
20261210_sprint_pool (head)

$ python ../scripts/check_docs.py
0 error(s), 0 warning(s)

$ cd frontend && npx tsc -b --noEmit
（无输出，成功）

$ npm run build
✓ 2719 modules transformed.
✓ built in 10.19s
（仅 chunk >500kB 的既有提示）
```

## 13. item 103 追加：单位口径收敛（2026-12-11）

本片的 B3/B4/C1/C2/C3/C5 六条一次收口，C7 判为不可修（导入器已不在仓库）。

| 审计 | 处置 | 迁移 / 回填 / 出口 |
|---|---|---|
| `B3` / `B4` / `C2` | `candidates.turnover` / `seal_pct` 改成 ratio | 列 `Numeric(9,2)` → `RATIO`（`backend/app/analysis/infrastructure/models.py`）；迁移 `backend/alembic/versions/20261211_candidates_ratio.py`（`USING (col/100)::numeric(7,4)` + `engine_version='v3'`）；回填 `backend/scripts/backfill_candidates_ratio.py`（`--apply`，按交易日重算，`LEGACY_PCT_BEFORE=date(2026,12,11)`）；出口 `backend/app/analysis/domain/scoring.py` 的 `_pct_to_ratio`，`ENGINE_VERSION` 升 `v3` |
| `C5` | `/market/search` 全响应 ratio | `backend/app/marketdata/application/search.py` 的 `indexes[]`/`overseas[]` 出口 `round(v/100, 4)`；前端 5 处 `formatPercent(...*100)` → `formatRatioPct`（`global-search.tsx` 两处、`sector-rank-list.tsx`、`AuctionPage.tsx`、`AdminAgentsPage.tsx` 两处） |
| `C1` | `emotion_daily.premium_avg` 单一口径 | `normalize_premium_ratio`（阈值 `PREMIUM_RATIO_MAX=0.30`）+ `backend/scripts/normalize_pct_columns.py`（`RATIO_SINCE=date(2026,11,23)`、`ALREADY_NORMALIZED_MAX=0.05`，幂等，dry-run 默认） |
| `C3` | `SectorFlow.level` 两条产线同键 | `backend/app/marketdata/infrastructure/eastmoney.py:1069` 走 `_ratio(f184)`；`backend/app/marketdata/infrastructure/db_snapshot.py:351` 的 `level` 键 `main_pct` → `net_inflow_pct` |
| `C7` | 不可修 | 导入器仅剩 `import_from_longtou.cpython-312.pyc`，无源可改 |

**门禁（worktree `units103`，2026-12-11）**：

```
$ python -m pytest tests -q
1715 passed, 1 warning in 27.94s

$ python -m ruff check app tests
All checks passed!

$ python -m alembic heads
20261211_candidates_ratio (head)     # 单头

$ # 共享库 alembic current 因并行 worktree 的分叉 revision '20261123_role_owner' 不可用，
$ # 在独立 schema mig_gate 里用 alembic.command 跑全链往返：
$ upgrade head → downgrade -2 → upgrade head
OK（version_num: 20261211_candidates_ratio → 20261209_chat_dm_read → 20261211_candidates_ratio）

$ python scripts/check_docs.py
0 error(s), 0 warning(s)

$ cd frontend && npm run typecheck     # tsc -b
（无输出，成功）
$ npm run build
✓ 2720 modules transformed. ✓ built in 9.45s
$ npm run lint
时间出口 lint：0 error / 11 warn（11 条 warn 是 spec 明确不修的存量）
```

**真库值域实测**（`httpx.ASGITransport` 直打 worktree 的 app，非 8700 主 checkout）：

| 端点 | 观测 |
|---|---|
| `/api/v1/analysis/candidates` | `seal_pct='0.0419'`、`turnover='0.0092'`（`abs<=1`）、`engine_version='v3'` |
| `/api/v1/market/search?q=600` | `stocks[600017].change_pct='0.0075'`、`sectors[BK1600].change_pct='-0.0562'` |
| `/api/v1/market/sector-flow` | `level.net_inflow_pct` 50/50 非空（`'0.0347'`/`'0.0282'`/`'0.1082'`） |
| `/api/v1/market/emotion` | `premium_avg='0.0769'` |
| `/api/v1/market/index-snapshot` | `indexes[].change_pct` = 0.0015/0.0193/0.0308；`overseas[].change_pct` = -0.0111/0.0042/-0.0023（裸 number） |

**防回归断言**：`backend/tests/test_serialization_contract.py` 新增 `test_market_sector_flow_level_emits_net_inflow_pct`、`test_market_search_change_pct_is_ratio`、`test_index_snapshot_change_pct_is_ratio`；`test_query_param_contract.py` 的 ratio 值域门禁覆盖 candidates / search / sector-flow / emotion / index-snapshot。

OpenAPI 实测（`app.openapi()`）：

```
/api/v1/market/limit-up-pool ['page', 'page_size', 'trade_date', 'date']
/api/v1/analysis/candidates ['role', 'trade_date', 'date']
```

真机未测：本 worktree 的 8700 端口跑的是主 checkout `D:\projects\ashare-arena\backend` 的进程，按要求未重启；因此在合并前，`GET /api/v1/market/limit-up-pool?trade_date=...` 在 8700 上仍会被旧进程静默忽略。合并后需复测一次。
