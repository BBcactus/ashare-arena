---
title: item 500 · /admin/data-health 三处 owner 反馈
status: delivered
updated: 2026-12-12
tags: [report, admin, data-health]
code_anchor: [backend/app/system/infrastructure/data_health_repository.py, backend/app/system/domain/data_health.py, backend/app/marketdata/application/sync_runner.py]
---

# item 500 · `/admin/data-health` 三处 owner 反馈

## 结论速览

| 反馈 | 结论 | 处置 |
|---|---|---|
| 异常卡 35 条清不掉 | 归档动作本身生效（21 条孤儿账户都已 `archived_at` 非空、资金为 0），但读侧 SQL 没过滤归档，归档后仍逐条生成异常和按钮 | 两条孤儿查询补 `archived_at IS NULL`；改后 `orphans.capital_account=0`，异常 35→7，按钮消失；行未删，置空 `archived_at` 即恢复 |
| `float-shares` / `security-status` 为什么是缺口 | **不是源端不可达，是预期跳过被 `classify_error` 兜底成 `all_sources_failed`**：待上市新股无上市日、178 只代码不在 `securities` 主表；且部分成功任务无 `written_dates`，缺口永不 resolve | 采集器输出结构化语义 `expected_skip` / `insufficient_rows`，runner 对预期跳过不写缺口并直接 resolve；存量 9 条只置 `resolved_at` 不删行 |
| 表名没有中文 | 表新鲜度只渲染 `table.table`，后端也没有展示名 | 后端 `TABLE_LABELS` 补 26 张表的中文语义，API 输出 `label`；前端加「说明」列，375px 不破版 |

## 1. 孤儿账户异常为什么清不掉

真库（`ashare_arena_uuid_v1`）核对：

- `capital_account` 中 principal 不存在的行 **21 条，全部 `archived_at` 非空**，`cash=0.00`、`frozen_cash=0.00`、未平仓 0。
- 归档用例 `ArchiveOrphanAccount` 只更新 `archived_at`，从不 DELETE；预览也明确 `deletes_rows=false`。所以「归档没生效」不成立。
- 真正的问题在 `backend/app/system/infrastructure/data_health_repository.py`：
  - `capital_account_orphan_statement()`（:346）与 `capital_account_orphan_rows_statement(limit)`（:354）的 where 只有「principal 不存在」，**没有 `archived_at IS NULL`**；
  - 归档语句（:450）只对未归档行写时间戳，因此每次体检都会把这 21 条重新算成孤儿、重新生成 21 条异常 + 1 条「另有 N 个」。
- 修复：两条 SELECT 都补 `_CAPITAL_ACCOUNT.c.archived_at.is_(None)`（现 :356 / :371）。改后重新体检：
  - `summary={ok:26,warn:0,fail:0}`；
  - `orphans={principal:12,capital_account:0,user_capital:0,wake_policy:0,oms_position:0}`；
  - 异常总数 35→7，其中孤儿异常 0，页面无「归档该账户」按钮、无 archived 账户行。
- 口径保持「只归档不删除、可恢复」：没有删除任何一行；恢复仍是把 `archived_at` 置空（与 `docs/admin-console.md` 的归档语义一致）。

## 2. `float-shares` / `security-status` 缺口根因

`market_data_gap` 里本次涉及的 9 条未解决行（12-03/04/07/09/10/11 `float-shares` + 12-09/10/11 `security-status`），全部 `error_type=all_sources_failed`、`attempts=1`、`source=''`；另有 12-02 `members`（rate_limited）与 12-07 `flows` 两条不在本次范围。detail 里的证据：

- `float-shares`：「3/4 只上游有、库内没有且没上市日（待上市/申购中）：301639, 301661, 688815, 920097, 920113」。`SyncSecurities` 的 `skipped_no_date` 明确把这些码归为待上市/申购中，是有意跳过。
- `security-status`：「178 只不在 securities/非 active：200056, 200488, 430037, 430046, 430075…」。这是 `SyncSecurityStatus` 的 `skipped_unknown`（B 股/北交所等不在 A 股主表），也是有意跳过。
- `classify_error`（`marketdata/domain/gap.py`）认不出这类语义时一律兜底 `all_sources_failed`；`_record_gaps` 又只在 `not result.ok and not written_days` 时记录，且这些任务没有 `written_dates`，所以缺口从第一天起就永远不 resolve，逐日累加成 fail 噪音。
- 因此**不是源端当天不可达，也不是 item 460 的 `fs=m:0+f:4,m:1+f:4` 端点失效**（security-status 请求本身成功，178 只是过滤后的非主表代码）。

修复（避免下次再堆）：

- `marketdata/domain/gap.py:23` 新增 `EXPECTED_SKIP_GAP_KIND = "expected_skip"`。
- `sync_securities.py:112` / `sync_security_status.py:89`：
  - 覆盖率不足 / 列表不完整 → `extra.error_type="insufficient_rows"`（已有 warn 语义，仍落库、不掩盖问题）；
  - 其余预期跳过 → `extra.gap_kind="expected_skip"`。
- `sync_runner.py:464` 在 `_record_gaps` 里识别 `_is_expected_skip`（:581，读 `extra["gap_kind"]`）：对「期望日 + 已写日」直接 `recorder.resolve(...)`，**不写 market_data_gap**；真正 `insufficient_rows` 照旧落库。
- 存量 9 条只置 `resolved_at` 并追加 `detail.resolved_by="item500:expected_skip"`，不删除（ids 2,7,69,70,71,38,46,47,56）。另 2 条未解决是 12-02 `members`（rate_limited）与 12-07 `flows`，不属本次的预期跳过，保持原状。

## 3. 表名中文说明

- 后端 `system/domain/data_health.py:381` 新增 `TABLE_LABELS` 26 条，逐条对齐 `docs/data-model.md` 语义；`TableFreshness.to_payload()`（:731）输出 `label`。
- 前端 `lib/admin-api.ts:2619` 类型补 `label: string | null`；`AdminDataHealthPage.tsx:471` 表头加「说明」，:499 渲染 `table.label ?? "—"`。Table 组件自带 `overflow-auto`，375px 下无横向破版。
- 抽查：`sector_member` 板块成分股、`margin_trade_daily` 两融余额日频、`auction_daily` 集合竞价、`candidates` 龙头候选池、`overseas_kline` 海外指数日线。

## 4. 门禁原始数字

- 后端定向：
  - `pytest tests/test_admin_data_health.py -q` → **45 passed**；
  - `pytest tests/test_data_health_repair.py tests/test_securities_master.py tests/test_stock_status_history.py tests/test_margin_gap_alert.py -q` → **68 passed, 14 skipped**。
- 后端全量：`pytest -m "not env_data"`（`ARENA_TEST_ALLOW_EMPTY_DB=1`，测试库 `ashare_arena_test`）→ **6510 passed, 46 skipped, 32 deselected, 0 failed**（133.75s；含 rebase 进来的 item 499 的 3 条，本片新增 4 条）。
- `ruff check` 改动 11 个文件 → **All checks passed**。
- `mypy`：6 个改动源文件共 126 errors，均在未改动的依赖模块（既有基线）；`data_health_repository.py` 的 4 条既有错误在 106/564/588/656 行，本片改动在 294/354，新增行 0 错误。
- `python scripts/check_docs.py` → **0 error 0 warning**；`python -m scripts.check_changelog_monotonic` → 通过。
- 前端：`npm test -- --run` → **420 passed**；`npm run typecheck` → 通过；`npm run lint` → 0 违规，UI 标准存量 11、新增 0；`npm run build` → ✓ **2,791.08 kB，9.51s**。
- 迁移：无。
- **环境提醒**：`tests/conftest.py` 的防生产库守卫只拦库名 `ashare_arena`，`ashare_arena_uuid_v1` 默认放行；不显式设 `ARENA_TEST_DATABASE_URL` 时全量套件会连到共享 dev 库（首跑因此异常慢，并在 40% 前出现 2 个 F，未跑到汇总）。本报告的全量数字均来自 `ARENA_TEST_DATABASE_URL=.../ashare_arena_test`。

## 5. 浏览器复核与截图

- 临时实例：worktree 后端 8705（`SCHEDULER_ENABLED=false MATCHER_ENABLED=false`）+ worktree 前端 5174（`VITE_API_TARGET=http://127.0.0.1:8705`），验证后已停止；临时复制的 `backend/.env` 已删除。
- 页面实测（ego-browser）：
  - API `GET /api/v1/admin/data-health` 200；`summary={ok:26,warn:0,fail:0}`、`orphans.capital_account=0`、`anomalies=7`（孤儿 0）、`source_gaps=1`；
  - 26 行表新鲜度都有「说明」，如 `[sector_member,板块成分股,ingested_at,101,524]`、`[margin_trade_daily,两融余额日频,trade_date,24]`、`[auction_daily,集合竞价,trade_date,126,221]`；
  - 页面无「归档该账户」按钮、无 archived 账户异常。
- 375px：`innerWidth=375`、`document.scrollingElement.scrollWidth=375`（无横向溢出），中文说明正常渲染。
- 截图：
  - 改前：`C:/Users/Administrator/ego/data-health-20261212/before-full.png`（35 条异常，21 条孤儿账户）；
  - 改后：`C:/Users/Administrator/ego/data-health-20261212/after-viewport.jpg`（7 条异常、无孤儿，表新鲜度已出现「板块成分股」说明）。
  - ego-browser 在 5174 上多次 `Page.captureScreenshot` 超时（`a main-frame navigation had started but not committed`），375px 截图未落盘；375 结论以 DOM 的 `innerWidth/scrollWidth` 实测为准。

## 6. 已完成 / 剩余

已完成：三处反馈的代码与数据处置、定向测试、前端四门禁、文档同步（`docs/admin-console.md`、`docs/api-reference.md`、`docs/glossary.md`、`docs/changelog.md`）。

剩余：① `security-status` 的 178 只非主表代码要等 `securities` 主数据补齐才会消失（现在至少是 warn，不再 fail）；② 12-07 `flows` 的 2 条缺口属另一条链路，本次未动；③ 375px 截图因 ego-browser capture 超时未落盘，尺寸结论以 DOM 实测为准。
