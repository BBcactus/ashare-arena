---
title: 279 记忆 tab 计划详情与文件快照交付
status: implemented
updated: 2026-11-27
tags: [agent, memory, frontend, validation]
code_anchor: [frontend/src/components/agents/agent-feed.tsx, frontend/src/components/agents/agent-memory-details.tsx, backend/app/identity/api/user_routes.py, backend/app/agent/application/feed.py]
---

# 279 交付记录

依据 `docs/plan/276-agent-loop-audit.md` A2/A3，本次完成 A2-1 与协调者确认后的 A3-1 范围。只读展示，不提供上传或编辑。

## 改动文件与行为

- `frontend/src/components/agents/agent-feed.tsx`：记忆 tab 接记忆文件查询，计划抽屉接四字段详情。
- `frontend/src/components/agents/agent-memory-details.tsx`：复用 RecordSection/Markdown/JsonBlock 展示证据、仓位测算、止损位、失效条件；空值隐藏整节。文件卡片显示路径、字节数、版本、更新时间、SHA256、来源；支持 EmptyState、加载骨架、错误与重试，并预留 local/source/conflict 展示。
- `frontend/src/lib/user-auth.ts`、`frontend/src/lib/user-queries.ts`：补齐计划字段与文件元数据类型、owner API、隔离 agent 的查询 key。
- `frontend/src/lib/agent-memory-render.test.ts`：用 React 服务端渲染真实组件，覆盖四字段/空字段/列表和字符串证据，以及文件元数据/来源/冲突副本/空态/加载/错误。继续使用项目原生 node:test，通过 TypeScript 转译加载 TSX，无新增依赖。
- `backend/app/agent/application/feed.py`：现有 owner memory plans 序列化只增加四字段。
- `backend/app/identity/api/user_routes.py`：新增 owner 只读 GET `/api/v1/my/agents/{id}/memory/files`，先验证归属，再复用 ListMemoryFiles；返回 path/sha256/size/version/updated_at/source 与 count/total_size，排除正文 content。
- `backend/tests/test_my_agent_workspace.py`：验证 memory 快照包含真实非空证据、仓位、止损、失效条件。
- `backend/tests/test_my_memory_files.py`：验证 owner 校验先于文件查询、越权不查询、成功只回元数据与来源。
- `docs/my-agent.md`：登记新增只读接口及展示口径。

## 字段与接口核对

调研 A2 位于 276 报告第 40 行起，A3 位于第 53 行起。原记忆计划详情在 agent-feed.tsx 第 704–766 行；实际是 AgentRecordSheet 中内联详情，未单独声明 PlanDetail 函数。

领域 Plan（backend/app/agent/domain/models.py:109）实际字段为 evidence: str、sizing: dict、stop: dict、invalidations: list，命名没有 plan_dict 包装或别名。原 GetAgentMemory（feed.py:262）只序列化 thesis/status/expiry/triggers/history，故数据库字段齐全仍不足以支撑前端展示；经协调者授权，只增四字段。前端额外兼容列表证据和旧快照缺字段。

原 GET `/api/v1/agents/{id}/memory/files`（agent/api/routes.py:1068）存在，但需要 AgentIdentityDep，owner JWT 不能调用；只读 owner 端点是本次补充的，原 agent 读写接口完全保留。原 ListMemoryFiles 数据只有服务端快照，版本冲突信息存在 listener 本地 `.arena-meta.json` 与 `.server.md`，不在该服务端列表里。

协调者已明确批准：增加计划四字段、增加 owner 只读列表、前端展示服务端快照和本地未上报说明，并将本地实时列表缺口留待 listener 上报。

## 验证

环境：Node v24.14.0；前端使用 junction 复用 `D:/projects/ashare-arena/frontend/node_modules`；后端使用主 checkout 的 `D:/projects/ashare-arena/backend/.venv/Scripts/python.exe`，在当前 worktree/backend 运行，加载当前 worktree 的 app 源码。全局 Python 缺 pytest_asyncio，已改用项目 venv。

门禁原始输出保存在本报告同级的 `279-validation/` 目录，未经摘要替换。

| 命令 | 结果 | 原始输出 |
| --- | --- | --- |
| frontend: npm run typecheck | 0 error，exit 0 | 279-validation/frontend-typecheck-output.txt |
| frontend: npm test | 213 passed，0 failed，exit 0 | 279-validation/frontend-test-output.txt |
| frontend: npm run lint | 时间违规 0；UI 新增 0，存量 15，exit 0 | 279-validation/frontend-lint-output.txt |
| backend: python -m pytest tests/test_my_memory_files.py tests/test_my_agent_workspace.py tests/test_memory_files.py -q | 60 passed，exit 0 | 279-validation/backend-focused-output.txt |
| backend: python -m pytest tests/ -q | 3448 passed、140 skipped、1 failed、5 errors（均数据库认证环境问题），非环境失败 0，exit 1 | 279-validation/backend-test-output.txt |
| python -m ruff check backend/app backend/tests | All checks passed，exit 0 | 279-validation/ruff-app-tests-output.txt |
| python -m ruff check backend | 63 个存量违规，全部位于未改动的 alembic/versions 与 scripts，exit 1 | 279-validation/ruff-output.txt |
| python scripts/check_docs.py | 0 error(s), 0 warning(s)，exit 0 | 279-validation/check-docs-output.txt |

## 剩余风险与范围

- **本地实时文件列表需后续 listener 上报**。当前后端没有远端 workdir 的文件或冲突遥测，不能把服务端快照冒充为本地现状，也不能用服务端列表推断没有冲突；界面已明确说明。source=local/conflict 或 `.server.md` 数据到达后已有渲染能力，本次不改 listener 协议。
- 当前表为空的 agent 会显示「还没有已上传的记忆文件」，不会伪造记录；本次不验证 listener 是否实际上传或修改同步开关（A3-2）。
- 未做生产账号浏览器联调；测试使用真实 React 组件渲染和后端无数据库假依赖，完整测试中的环境跳过见原始输出。
- 全量 backend ruff 的存量告警未纳入本任务；app/tests 全量及本次改动检查通过。
- 全量 pytest 的 1 failed 与 5 errors 全部在未改动的 `test_token_budget_admin_db.py`，根因一致为默认 postgres 凭据连接本机库失败（InvalidPasswordError）。其余 DB 测试有环境跳过；未修改 DB 配置或真实库数据。非环境性失败 0，实际数据库集成仍需有合法测试库凭据的环境复验。
- 提交于工作树；不 push，不创建 PR。
