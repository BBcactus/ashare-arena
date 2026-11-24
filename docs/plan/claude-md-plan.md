---
title: CLAUDE.md 修订方案（草案）
aliases: [CLAUDE.md Plan, 常驻约定修订]
status: draft
updated: 2026-11-25
tags: [doc/plan, doc/agent, doc/standards]
code_anchor: [CLAUDE.md, backend/CLAUDE.md, frontend/CLAUDE.md]
---

# CLAUDE.md 修订方案（草案）

> 边界：`CLAUDE.md` 是**给 AI 的常驻工程约定**，不是人肉手册。人看的（安装、平台步骤、截图、FAQ）进 `README.md` / `deploy-local.md`（拟新增）；AI 看的（边界、门禁、该读哪份、禁止什么）留在这里。
> 判据：一段话如果「每次会话都必须生效，违反代价大」→ 进 CLAUDE.md；否则进 docs 或 skill。

## 0. 本轮发现的既有漂移（先修，再加）

| 位置 | 现状 | 问题 | 证据 |
|---|---|---|---|
| `CLAUDE.md:36` | 「9 个领域：marketdata / analysis / strategy / trading / agent / identity / competition / system / **shared**」 | 只列了 **8 个业务域 + shared**，漏掉 `notification`；代码与 README 都是 **9 个业务域 + shared** | `backend/app/` 有 `notification/`；`README.md:21`「9 个业务领域 + shared」 |
| `CLAUDE.md:97` | `docs/mcp-tools.md`「85 工具」 | 这个数对了（代码 `grep -c "@server.tool("` = 85），但 `docs/roadmap.md` 仍写 23 工具/40+ 事件 | `backend/app/agent/api/mcp_server.py`；`docs/roadmap.md:17,29` |
| `CLAUDE.md:129-136` | 常用命令只给 Windows PowerShell 写法 | macOS/Linux 的 agent 照抄会失败（`Scripts`、`.\start-dev.ps1`） | `backend/run.py:51-70` 本身跨平台；`start-dev.ps1:44` 硬编码 `Scripts` |
| `CLAUDE.md:134` | 「数据库：`cd docker && docker compose up -d`」 | 该 compose 只有中间件，且端口是 15432/16379；脚本默认却连 5432/6379 | `docker/docker-compose.yml:9-11,23-25`；`start-dev.ps1:29,33` |
| `backend/CLAUDE.md:93` | 技术栈写「redis + arq」 | 当前代码不连 Redis（唯一命中是 `config.py:25`），缓存是进程内 TTLCache | `backend/app/shared/infra/cache.py:3,13` |
| `.claude/hooks/route-prompt.ps1` | 存在 | 但没有 `.claude/settings.json`，hook 实际未接线；任何「依赖 hook 自动带出」的规则目前都不生效 | `ls -a .claude`；`cat .claude/settings.json` 空 |

## 1. 改动清单（按段落）

### 1.1 修 §1 领域列表（替换第 36 行）

**现在**

```markdown
- 9 个领域：`marketdata`(市场数据) / `analysis`(分析) / `strategy`(策略) / `trading`(交易) / `agent`(编排) / `identity`(身份接入) / `competition`(竞技) / `system`(系统调度) / `shared`(共享内核)
```

**改为**

```markdown
- **9 个业务领域 + shared 共享内核 + core 基础设施**：`marketdata`(市场数据) / `analysis`(分析) /
  `strategy`(策略) / `trading`(交易) / `agent`(编排) / `identity`(身份接入) /
  `competition`(竞技) / `system`(系统调度) / `notification`(通知) / `shared`(共享内核) / `core`(配置与依赖注入)
```

理由：这是 AI 判断「新代码放哪」的第一依据，数错会直接导致放错领域；`notification` 已经是事实上的业务域（`backend/app/notification/`、`/my/notifications`、管理端通道页）。

### 1.2 新增 §1.1「改动落点速查」（插在第 38 行后）

不写长表，只给「拿不准时先查什么」与三条硬边界，其余指向 `docs/README.md` 任务路由。

```markdown
### 1.1 改动落点（拿不准时）

- **先查** `docs/glossary.md`（术语）与 `docs/architecture.md`（边界），别按直觉新建目录。
- 跨域只读用 `table()` 投影，不 import 对方 ORM；跨域写只能发事件（`shared/events`）。
- `domain` 零框架依赖；`infrastructure` 只实现 `domain` 的 port；`api` 不写业务判断。
- 新页面/新接口/新迁移分别先读 `docs/standards/` 对应那份（见 §3.1）。
```

### 1.3 新增 §4.1「项目级 skill（按需加载）」（插在第 125 行后、§5 前）

要点：CLAUDE.md 只放**索引与触发条件**，skill 正文不在常驻上下文里。并明确「hook 未接线」这个事实，避免 AI 以为有自动路由。

```markdown
### 4.1 项目级 skill（按需加载，不是常驻规则）

> 位置：`.claude/skills/<name>/SKILL.md`。**CLAUDE.md 只记索引；命中触发条件时再加载 skill，
> 不要把 skill 正文复制进来。**

| skill | 什么时候加载 |
|---|---|
| `arena-backend` | 改 domain/application/adapter/REST/MCP/迁移 |
| `arena-frontend` | 改页面/组件/查询/表单/分页/单位/时间展示 |
| `arena-ui-design` | 新页面、改布局、去掉说明书式文案、移动端破版 |
| `arena-git` | 开分支、写 commit、开 PR、合并前检查 |
| `arena-verify` | 交付前跑门禁、CI 红、线上 500 |
| `arena-data` | 加数据源、改采集、单位/口径/gap 排查 |
| `arena-onboard` | 新会话/新人问「怎么跑」 |

约定：

- skill 只做路由与门禁，**事实仍在 `docs/`**；skill 与 `docs/standards/` 冲突时以 standards 为准。
- 用户级 `~/.claude/skills/ashare-arena` 是**交易技能**（给被平台唤醒的 agent 用），与开发 skill 不重叠、不要同名。
- `.claude/hooks/route-prompt.ps1` 目前**没有接线**（缺 `.claude/settings.json`）；在接好之前，不要假设提示会自动出现。
- 没有对应 skill 的领域，按 §6 的工作流走，不要临时造流程。
```

### 1.4 修 §5 常用命令（替换第 127–136 行整节）

人看的完整步骤进 `deploy-local.md`（拟新增）；这里只留「每次要用的四条 + 平台差异一句」。

```markdown
## 5. 常用命令

> 完整安装、五平台步骤与验证门见 `deploy-local.md`（拟新增）；本节只列日常最常用的。

- **一键起前后端**（Windows）：项目根 `.\start-dev.ps1`；macOS/Linux：`./start-dev.sh`（若尚未提供，按 deploy 文档里的两条命令分别起）。
- **后端**：`cd backend && python run.py`（venv 已激活；Windows 为 `.venv\Scripts\activate`，macOS/Linux 为 `source .venv/bin/activate`）
  - `run.py` 不用 `uvicorn --reload`：watchfiles 盯 `app/`，改了就换 worker。Windows 上 `--reload` 会给 worker 发 `CTRL_C_EVENT` 后无限 `join()`，SSE 长连接会永久卡在「Reloading...」。
  - ⚠️ 停后端不要只 `Stop-Process -Id`：用 `taskkill /F /T /PID <pid>`；macOS/Linux 直接 `Ctrl-C`（`run.py` 走 `terminate()`）。
- **前端**：`cd frontend && npm run dev`（5173，`/api` → 8700；`strictPort`，端口被占会直接失败）。
- **中间件**：Windows 默认 WSL 的 PG16（5432）；Docker 方式 `docker compose -f docker/docker-compose.yml up -d`（宿主 15432/16379，需同步改 `backend/.env`）。**当前代码不依赖 Redis**，可不启。
- **首次数据**（顺序不能反）：`alembic upgrade head` → `python -m scripts.sync_marketdata --what index` → `--what float-shares` → `python -m scripts.bootstrap_history --years 3`。
```

理由：现在这节的 Windows 口径会让 macOS/Linux 的 agent 直接失败；Redis 与 Docker 端口两处事实错误会让新人卡在第一步。**新增的「首次数据」一行是 §0 那个最严重缺口在 AI 侧的落点。**

### 1.5 新增 §4.2「文档标准：改什么必须同步什么」（插在 §4 表后）

```markdown
### 4.2 契约同步（漏了 CI 会红或线上会错）

| 改了什么 | 必须同步 |
|---|---|
| 表结构/字段 | `docs/data-model.md` + 迁移 |
| 事件类型/payload | `docs/event-catalog.md` |
| MCP 工具（增删/改名/数量） | `docs/mcp-tools.md`（`check_docs.py` 校验工具名与总数） |
| REST 路由/参数/返回 | `docs/api-reference.md`；参数/单位/时间另看 `docs/standards/api-contract.md` |
| 术语 | `docs/glossary.md`（禁止自造同义词） |
| 交付记录 | `docs/changelog.md` 顶部追加一段（append-only） |

门禁：`python scripts/check_docs.py` 必须 0 error 0 warning；`python -m scripts.check_changelog_monotonic`。
```

### 1.6 新增 §7「朋友协作约定」（文件末尾）

owner 要「朋友拉下仓库就能懂、能跑、能改」，AI 侧要的是**边界与交付方式**，不是教程。

```markdown
## 7. 多人/多 worktree 协作

- 主分支 `develop`；功能从 `develop` 开 `feature/` / `fix/`，PR 回 `develop`；`main` 只从 `develop` 合。
- 一个 worktree 一件事；worktree 使用主 checkout 的 `backend/.venv` 与 `backend/.env`，不要各自装一份。
- **禁止裸 `git stash` / `stash pop`**：多 worktree 共享 stash 栈，会拿到别人的改动。需要暂存时用 `git stash push -u -m <tag>`，记下 SHA，用完 `git stash apply <sha>` 再 drop。
- 不提交 `.env`、apikey、`node_modules`、`data/raw/`。
- 调研/方案类产出放 `docs/plan/`（draft 状态），落地后把结论并进正式文档，不长期留两份。
- 交付时说清三件事：改了什么、怎么验证的（命令 + 输出）、还剩什么没做/未验证。
```

## 2. 不放进 CLAUDE.md 的内容（防止变成手册）

| 内容 | 该去哪 | 理由 |
|---|---|---|
| 五平台安装步骤、WSL/Docker 细节、SQL 建库 | `deploy-local.md`（拟新增） | 长、会变、不是每轮都生效 |
| 数据库表字段、事件 payload | `docs/data-model.md`、`docs/event-catalog.md` | 已有单一事实来源 |
| skill 的完整工作流与模板 | `.claude/skills/*` | 按需加载，常驻会吃光上下文 |
| 组件用法、颜色 token、页面清单 | `frontend/CLAUDE.md`、`docs/standards/` | 子目录规范优先级更高 |
| 历史问题清单 | `docs/plan/frontend-issues.md` → 结论进 standards/roadmap | 一次性材料 |

## 3. 需要 owner 确认

| # | 选项 | 推荐 |
|---|---|---|
| 1 | `deploy-local.md`（拟新增） 是否本轮就建？A. 是，与 quickstart 片一起 B. 等五平台实测后再建 | **A**（先落 Windows+WSL 与 Docker 中间件两条，其余标未验证） |
| 2 | CLAUDE.md 是否加「首次数据顺序」？A. 加在 §5 一行 B. 只放 deploy 文档 | **A**（这是会静默失败的一步，AI 需要知道） |
| 3 | skill 索引写进 CLAUDE.md（常驻）还是只写「见 `.claude/skills/README.md`」？A. 写索引表（7 行）B. 只写路径 | **A**（触发词决定加载，索引太隐晦就不会被用） |
| 4 | 是否顺手修 `backend/CLAUDE.md:93` 的 Redis/arq？A. 修成「当前未使用，目标态」 B. 不动 | **A**（否则 AI 会为不存在的依赖写代码） |
| 5 | 是否接 `.claude/settings.json` 让 hooks 生效？A. 本轮接 B. 另开一片 | **B**（hook 是 PowerShell 脚本，跨平台要先改） |

## 4. 验收门

- `CLAUDE.md` 领域数与代码一致（9 业务 + shared + core），`docs/README.md`、`README.md`、`backend/CLAUDE.md` 三处口径一致。
- 新增段落合计 ≤ 45 行；不出现「点击这里」「如下图所示」这类说明书语气。
- 所有新增路径都真实存在（或明确标「拟新增」）；`python scripts/check_docs.py` 0 error 0 warning。
- 让一个没看过仓库的新会话只读 `CLAUDE.md` + 一个 skill，能正确回答「改一个 MCP 工具要动哪几层、跑哪些门禁」。
