# spec 282 — 日历完整详情

## 改动

所有条目（含短标题、dense 唤醒、预留 memo）可整行点击或用 Enter / 空格打开。保留原来的「查看全文」、展开/收起与「更多 N 条」；agent 链接阻止冒泡，点击链接仍导航。详情统一在一个固定高度的滚动区域内展示，不再为标题和正文各建一个滚动区。

| source / 分组 | 详情内容 |
| --- | --- |
| plan | 全文标题与完整 thesis（包括到期条目的缩略标题所对应的全文）、最新状态原因、invalidations 条件列表、evidence、triggers、sizing、stop |
| agenda_item / agenda、owner_agenda | 全文标题、body、关联 result_note_id 对应的日记 claim 作为结果（有则显示） |
| agenda_item / 节律 wake | 上述事项内容、来源编码、节律事件名与原始 question 摘要 |
| run_record / wake | 全文标题、outcome 中文标签（acted/noop/blocked 等）、来源中文标签、关联事件名/摘要、失败原因（有则显示） |
| note | subject 全文、claim 全文作为 body、evidence |
| memo | 标题和可选 body；后端尚无 memo 存储来源 |

后端仅扩展日历投影，无迁移、无新增端点。`entries[]` 增加 `raw_status`、`details`；原 `status` 继续为中文，维持已有契约。note 带 claim/evidence；agenda 通过同 agent 的 Note 外连接带结果；plan 直接投影已有表的五段式字段，并复用 `SqlAgentRepository.list_plan_status_changes` 批量读取审计；wake 按 `wake:{id}` session 批量关联 WakeQueue/Event，不按时间猜测，也不为每条条目单独请求。手动唤醒无事件关联时仍显示已有 outcome/origin。

原因只采用最近一次状态变更且目标状态与当前计划状态一致的 reason，防止把旧的「激活理由」误当作当前「过期理由」。缺 reason 时显示已有 invalidations；没有历史原因或失效条件时不编造原因。

## 279 依赖与合并顺序

本分支基线的 ListPlans 已有 sizing/stop/invalidations/history，但未含 evidence，279 尚未合入。按任务允许的回退方案，日历端点自行投影同一个 Plan 表中的 evidence/sizing/stop/invalidations/triggers；原因复用原有计划历史读取能力，没有重复修改计划端点或新增详情服务。

建议收口顺序 279 → 282；本提交不修改 workspace.py、计划端点、memory/files 路由或 279 的前端记忆 tab，技术上也可独立合并。279 合入后日历继续读取同一份持久化字段，无需二次请求或契约切换。

## #10 / #11 结论

- #10：invalidated / expired 计划的详情显示当前状态的审计 reason；缺 reason 时保留失效条件列表。Plan 本身没有 reason 列，`models.py` 的 reason 属于 PlanStatusChange；recalled_reason 属于聊天消息，未误用。
- #11 删除：当前计划只有状态机及其审计历史，无计划删除端点；本次未增加删除。原来 owner 自留事项的撤销入口保持现有权限规则。
- #11 休市：日历已通过 day_flags 正确标记周末/休市日，且按契约返回连续自然日。计划到期条目直接落在显式 Plan.expiry 的北京日期，创建、到期也都计入 stats.plans；2026-11-28 为周六，显式 expiry 当天的到期条目仍显示是现行语义，并非日历漏过滤休市日。若要将计划到期顺延至交易日，需要另行修改计划交易日语义，本次不扩展。

## 验证

- `frontend/npm run typecheck`：退出 0，0 error；原始输出 frontend-typecheck.txt。
- `frontend/npm test`：212 passed，0 failed；原始输出 frontend-test.txt。
- `frontend/npm run lint`：退出 0；原始输出 frontend-lint.txt。
- `python -m pytest backend/tests/test_calendar_details.py backend/tests/test_calendar_view.py -q`：15 passed；覆盖失效/过期、到期全文、原因缺失及旧状态原因隔离、日记/事项结果与唤醒事件批量关联；原始输出 backend-calendar-tests.txt。
- `backend/python -m ruff check app tests`（CI 相同范围）：退出 0，All checks passed；使用 ruff 0.17.6；原始输出 backend-ruff-ci.txt。额外的 `ruff check backend/` 扫到 scripts 下 63 项既有问题，非 CI 范围，原始输出 backend-ruff.txt，未扩大范围修复。
- `python scripts/check_docs.py`：0 errors / 0 warnings；原始输出 docs-check.txt。
- 浏览器通过临时 fixture 挂载真实 CalendarEntryCard（React Query / Router providers）验证短标题用 Enter 打开、dense 唤醒整行点击、详情分型内容与关闭。计划全文末尾存在于 DOM，滚动区域 clientHeight=559、scrollHeight=1718，长内容可完整滚动；截图 plan-detail.png / wake-detail.png。临时 fixture 与开发服务已清理，无真实写操作；浏览器验证使用构造数据，未声称真库 E2E 通过。

初次运行因工作树未安装依赖出现缺 tsc/react/pytest_asyncio，已用 npm ci 与 pip install -e backend[dev] 补齐后重跑；未修改依赖清单。依赖安装输出 deps-frontend.txt / deps-backend.txt；全量 pytest 首次工具进程中断记录 backend-pytest-interrupted.txt，持久进程重跑结果见下。

全量 `python -m pytest backend/tests/ -q` 最终结果：**1 failed, 3461 passed, 140 skipped, 16 warnings, 5 errors in 367.51s**，原始 stdout backend-pytest.txt，stderr backend-pytest-stderr.txt。唯一失败与全部 5 个 setup errors 均来自 `test_token_budget_admin_db.py`，根因一致为 `asyncpg.exceptions.InvalidPasswordError: password authentication failed for user "postgres"`（默认 localhost:5432 / ashare_arena，本工作树无 .env）；不是日历代码异常，**非环境性失败 0**。未修改测试断言、数据库凭据、数据库内容或其跳过策略；真库 E2E 尚待具备有效测试数据库的收口环境验证。全量进程收集后新增的「旧状态原因隔离」用例已在最后的 15 项定向测试中通过。

交付为本地提交，未 push、未开 PR；提交包含所需 Co-Authored-By trailer。收口剩余：按 279 → 282 合并、在有效测试数据库环境复验上述 token budget 真库用例。
