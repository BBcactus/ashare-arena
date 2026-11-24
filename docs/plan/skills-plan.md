---
title: 项目级 Skill 方案（草案）
aliases: [Skills Plan, 项目 Skill 方案]
status: draft
updated: 2026-11-25
tags: [doc/plan, doc/agent, doc/standards]
code_anchor: [.claude/commands, docs/standards, frontend/scripts/lint-ui-standards.mjs, scripts/check_docs.py]
---

# 项目级 Skill 方案（草案）

> 目标：把「这个仓库该怎么改」从散落的 CLAUDE.md / docs / 口头约定，收成 agent 能按需加载的 skill 包。
> 原则：**skill 只做路由与门禁，事实仍在 `docs/`**；不复制第二份真相。

## 0. 现状与结论

| 事实 | 证据 |
|---|---|
| 仓库没有 `.claude/skills/` | `ls -a .claude` 只有 `commands`、`hooks` |
| 仓库没有 `AGENTS.md`，也没有按目录的 agent 指引（`backend/CLAUDE.md`、`frontend/CLAUDE.md` 是目录级规范，不是 skill） | `find . -name "AGENTS.md"` 空 |
| `.claude/` 有 8 个斜杠命令 + 1 个 hook，但**没有 `settings.json`**，hook 实际未接线 | `.claude/commands/{archaeology,cross-domain,newcomer,perf-audit,redteam,retro,root-cause,spec}.md`；`.claude/hooks/route-prompt.ps1`；`cat .claude/settings.json` 无输出 |
| 根 `CLAUDE.md` 没有 skill 相关内容；§0.2 只说专项流程在 `.claude/commands/` | `CLAUDE.md:21-31` |
| 平台已下发一个**用户级**交易技能 `ashare-arena`（给被唤醒的 agent 用，不是给改仓库的 agent 用） | `~/.claude/skills/ashare-arena/SKILL.md`；`orca skills installed` 显示来源 `Claude Code home` / `Codex home` |
| Orca 通过各 agent home 读取已安装 skill（`Claude Code home`、`Codex home`、`Trae home`…），并有 `orca skills list/install/update` | `orca skills installed` 输出；`orca --help` 的 Skills 段 |
| **项目内 `.claude/skills/` 是否被 Orca 直接发现**：仓库与 CLI 帮助里找不到明确说明 | 未验证（建议先做一个最小 skill 在 Orca 里实测） |
| Claude Code 原生发现项目级 skill 的路径是 `.claude/skills/<name>/SKILL.md`（与本任务要求一致） | Claude Code 官方 skill 约定 |

**结论**：项目级 skill 放 `.claude/skills/` 不会和用户级 `~/.claude/skills/ashare-arena` 冲突（同名才会覆盖，所以**开发技能不要叫 `ashare-arena`**）。Orca 侧若只认 home 目录，则项目 skill 对 Orca 里的 Claude/Codex worker 可能不生效——这一点必须在第一片实测确认，否则方案写了也用不上。

## 1. Skill 清单与优先级

| # | skill | 服务谁 | 触发场景 | 优先级 |
|---|---|---|---|---|
| 1 | `arena-backend` | 改后端的 agent | 加领域/用例/适配器/迁移/MCP 工具 | P0 |
| 2 | `arena-frontend` | 改前端的 agent | 加页面/组件/查询/表单/表格 | P0 |
| 3 | `arena-ui-design` | 设计与前端 | 新页面、改布局、去掉说明书式文案 | P0（owner 点名） |
| 4 | `arena-git` | 所有 agent | 开分支、写 commit、开 PR、合并前检查 | P0 |
| 5 | `arena-data`（建议新增） | 改采集/口径的 agent | 加数据源、改单位、补历史、排查 gap | P1 |
| 6 | `arena-verify`（建议新增） | 所有 agent | 交付前跑门禁、排障、看审计 | P1 |
| 7 | `arena-onboard`（建议新增） | 新人与新会话 | 「这项目怎么跑/怎么读」 | P1（可与 quickstart 合并） |

不建议再拆「测试 skill」「文档 skill」：测试与文档是每个 skill 的门禁步骤，单独成 skill 会被跳过。

## 2. 通用骨架（所有 skill 共用）

```
.claude/skills/<name>/
├── SKILL.md                 # 只放路由 + 工作流 + 门禁，正文 ≤ 200 行
├── reference/               # 事实层：复用 docs/，不复制
│   ├── 00-index.md          # 「我现在该读哪份」的映射表
│   └── *.md                 # 必要时才是新写的内容
├── assets/                  # 可复制的模板（脚手架）
│   ├── ...
└── scripts/                 # 可执行检查（能在仓库根直接跑）
    └── check-*.py|mjs
```

`SKILL.md` frontmatter：

```yaml
---
name: arena-backend
description: 在本仓库改后端时使用：新增/修改领域用例、适配器、REST/MCP 接口、Alembic 迁移、事件与审计。触发词：后端、API、MCP 工具、迁移、adapter、domain、application。
---
```

**description 写触发条件，不写简介**（平台靠它匹配「什么时候加载」）。正文只写：何时触发 → 必读顺序 → 工作流 → 门禁 → 常见错误 → 自检清单。细节全部下沉到 `reference/`，避免每次加载吃掉上万 token（现有 `ashare-arena` skill 就是 57 行正文 + `references/`）。

## 3. 四个必做 skill

### 3.1 `arena-backend`

**SKILL.md 骨架**

```markdown
---
name: arena-backend
description: 改 ashare-arena 后端时使用：新增/修改领域用例、数据源适配器、REST 或 MCP 接口、Alembic 迁移、事件与审计。触发词：后端、domain、application、adapter、port、迁移、MCP 工具、接口。
---

# 后端开发

## 什么时候用
- 新增一个读/写用例、一个数据源、一个 MCP 工具、一条迁移
- 改订单/风控/账务/事件中枢
- 不确定某段代码该放哪个领域

## 必读顺序（按需，不是全读）
1. `backend/CLAUDE.md`（分层、命名、返回四段）
2. `docs/glossary.md` 相关条目（禁止自造同义词）
3. `docs/architecture.md` 的领域边界
4. 任务对应的领域文档（见 `reference/00-index.md`）
5. 改接口/单位/时间 → `docs/standards/api-contract.md`、`docs/standards/time.md`

## 工作流
1. 定领域：这个能力属于哪个限界上下文？跨域只读用 `table()` 投影，不 import 对方 ORM。
2. domain：实体 + port（零框架 import）。
3. application：用例，动词命名（`GetX` / `SyncX` / `PlaceX`）。
4. infrastructure：adapter 实现 port；外部失败转 gap，不抛给 agent。
5. api：REST +（可选）MCP，返回 `{fact, gap, evidence, as_of}`。
6. 迁移：`alembic revision --autogenerate`；`alembic heads` 必须单头；历史迁移只加不改、**不 import 应用代码**。
7. 测试：纯规则进 `tests/` 精确断言；真库用例打 `@pytest.mark.env_data`。
8. 文档：改契约同步 `docs/data-model.md` / `docs/event-catalog.md` / `docs/mcp-tools.md` / `docs/api-reference.md`；changelog 追加一段。

## 门禁
- `cd backend && .venv/Scripts/python -m pytest tests -q`（或 `python -m pytest`）
- `ruff check app tests`
- `alembic upgrade head` + `alembic heads`（单头）
- `python scripts/check_docs.py`（0 error 0 warning）
- 跨层依赖：`python .claude/skills/arena-backend/scripts/check-layering.py`

## 常见错误
- domain 里 import fastapi/sqlalchemy/httpx
- 缺数据填 0，而不是 gap
- `now()` 冒充 `as_of`；`datetime - 1 day` 算「昨日」
- 迁移 import 应用代码（空库会崩）
- MCP 工具没在 `docs/mcp-tools.md` 登记 → 文档门禁红

## 自检
- [ ] 新代码在正确领域与层
- [ ] 返回值四段齐全
- [ ] 迁移单头、可空库升级
- [ ] 测试覆盖了「错的那一版会红」
- [ ] 契约文档与 changelog 已更新
```

**reference/**

| 文件 | 内容 | 来源 |
|---|---|---|
| `00-index.md` | 「任务 → 最小文档集」表 | 直接摘 `docs/README.md:15-45` 的任务路由，**不复制正文，只放链接与一句判断** |
| `layering.md` | 四层依赖方向、跨域只读投影、常见违规例子 | 新写（`backend/CLAUDE.md:21-31` 太短，需补正反例） |
| `adapter.md` | 数据源 adapter 三段式（port 定义 / 解析 / 降级） | 复用 `docs/data-source-port.md` + 新写两份真实 adapter 拆解 |
| `migration.md` | 迁移六条铁律（单头、只加不改、不 import 应用代码、空库验证、down 冒烟、ASCII） | 新写，素材来自 `CONTRIBUTING.md:99` 与 changelog 的空库事故 |
| `testing.md` | 哪些改动必须补哪类测试 | 改写 `docs/testing.md` 的「怎么选」部分（原文档偏原则，缺映射） |
| `mcp-tool.md` | 加一个 MCP 工具的八步与描述模板 | 复用 `docs/tool-descriptions.md` |

**assets/**

- `domain-entity.py.tmpl`：实体 + 值对象的空壳（含 `as_of` 约定注释）
- `application-usecase.py.tmpl`：用例类 + 结果四段
- `adapter.py.tmpl`：port 实现 + 异常转 gap
- `migration.py.tmpl`：单头 down_revision、字面量种子
- `mcp-tool.py.tmpl`：`@server.tool` + 描述七段

**scripts/**

- `check-layering.py`：扫描 `backend/app/<domain>/domain/**` 的 import，禁止 fastapi/sqlalchemy/httpx/redis；扫描 application 层禁止 import 其它领域的 `infrastructure`。仓库现在**没有**这个检查（`ruff` 不管），这是新增价值。
- `check-migration.py`：检查最新迁移是否 import `app.*`、`down_revision` 是否指向存在 revision、`alembic heads` 是否单头（可调用 alembic API）。
- 两个脚本都要能 `python scripts/...` 在仓库根直接跑，退出码 0/1。

**与 `docs/standards/` 的关系**：**引用，不搬迁**。`backend/CLAUDE.md` 仍是后端规则唯一事实来源；skill 只加「怎么判断、怎么检查」的动作层。若某条规则只在 changelog 里（如迁移不许 import 应用代码），把它**补进 `CONTRIBUTING.md` 或 `backend/CLAUDE.md`**，skill 引用那份，不另写一份。

**验收判据**

1. 拿一个真实小任务（例：给 `/portfolio/account` 的 `account_id` 参数补一个越权 404 用例）按 skill 流程走一遍，不额外问人也能找到该读的 3 份文档。
2. `python .claude/skills/arena-backend/scripts/check-layering.py` 在当前 `develop` 上跑出 0 违规；手工在 domain 里加一行 `import fastapi` 后必须退出 1。
3. `check-migration.py` 在当前 74 个迁移上跑出「单头 + 无应用 import」。

### 3.2 `arena-frontend`

**SKILL.md 骨架**

```markdown
---
name: arena-frontend
description: 改 ashare-arena 前端时使用：新增页面/组件、接接口、做表格与表单、处理时间与单位、跑前端门禁。触发词：前端、页面、组件、React、Vite、shadcn、TanStack Query、分页、时间格式。
---

# 前端开发

## 什么时候用
- 新增或改 `frontend/src/pages/*`、`components/*`
- 接一个新接口 / 改一个查询参数
- 页面数字不对、时间差 8 小时、分页错位

## 必读顺序
1. `frontend/CLAUDE.md`（设计原则 + 组件铁律）
2. `docs/standards/frontend-integration-checklist.md`（提交前逐条）
3. `docs/standards/ui-components.md`、`docs/standards/labels.md`
4. 改接口 → `docs/standards/api-contract.md`；改时间 → `docs/standards/time.md`
5. 页面结构 → `docs/frontend-pages.md`；对话页 → `docs/chat-ui.md`

## 工作流
1. 先确认接口：`docs/api-reference.md` 的 wire 名、单位（ratio 还是百分数）、时间字段。
2. 选组件：`components/ui/` 里有没有？没有才自建并进 `components/ui/`。
3. 状态：服务端状态用 TanStack Query，客户端状态用 zustand。
4. 数字：ratio 用 `formatRatioPct`，百分数原值用 `formatPercent`；金额用 `formatAmount`；时间只走 `lib/time.ts`。
5. 空/加载/错误：用 `components/market/data-state.tsx` 三件套；读不到要显示错误，不 `?? []` 吞成空表。
6. 分页：`page/page_size`；响应看 `pagination` + `truncated` + `page_note`。
7. 跑门禁与自检。

## 门禁
- `cd frontend && npm run typecheck`
- `npm run lint`（时间出口 + UI 标准两支）
- `npm run build`
- `npm test`（Node ≥22.18）
- 手机宽度（375px）不破版

## 常见错误
- 参数名传错（FastAPI 静默忽略，不报错）
- ratio 当百分数 / 百分数当 ratio（历史事故：差 100 倍）
- `new Date(iso).getHours()` 直接取本地时区
- 裸写 `<button>` / `<div className="card">`
- 图标按钮缺 `aria-label`
- 弹窗确认按钮写「新建/添加」

## 自检
- [ ] 接口参数名与后端逐字一致
- [ ] 单位与 `api-contract` §5 一致
- [ ] 时间只经 `time.ts`
- [ ] 无裸样式、无裸 `<table>`
- [ ] 空态一句话 + 一个按钮，不写产品说明
```

**reference/**

| 文件 | 内容 | 来源 |
|---|---|---|
| `00-index.md` | 页面/组件任务的最小阅读集 | 摘 `docs/README.md` 前端行 + `frontend/CLAUDE.md` |
| `data-fetching.md` | Query key、缓存、错误态、`ApiOptions.agentId` | 新写（现有 docs 没有统一说明） |
| `numbers-and-time.md` | ratio/百分数/金额/时区四类判断树 | 复用 `docs/standards/api-contract.md` §5 + `time.md` §4，只写「看到什么症状查哪里」 |
| `components.md` | shadcn 25 个组件清单 + 什么时候用哪个 | 复用 `docs/standards/ui-components.md` 的索引，不复制正文 |
| `admin-pages.md` | 管理端新增页的固定结构（RBAC、分页、审计） | 复用 `docs/admin-console.md` |

**assets/**

- `page.tsx.tmpl`：页面壳（标题 + 查询 + 三态 + 分页）
- `table.tsx.tmpl`：TanStack Table + shadcn Table + 数字右对齐
- `form-dialog.tsx.tmpl`：Dialog + 校验 + 提交文案
- `query.ts.tmpl`：TanStack Query hook + 类型
- `component.test.ts.tmpl`：`node --test` 纯函数用例

**scripts/**

- `check-page.sh`：串 `typecheck` + `lint` + `build`（一条命令给 skill 用）
- `check-wire-names.py`：扫前端 `lib/**` 里 `?xxx=` 查询键，与后端路由 Query 参数名比对（现有 `backend/tests/test_query_param_contract.py` 只查了 4 条，可扩成脚本给 agent 用）
- `check-no-raw-html.mjs`：扩展 `lint-ui-standards.mjs`，检测业务组件里的裸 `<button>`/`<input>`/`<table>`（现在没查）

**与 `docs/standards/` 的关系**：**引用**。`docs/standards/` 已经是可执行标准（两支 lint + 标签测试），skill 只是把它们串成「先读哪份、什么时候跑」。**不搬迁**，否则 lint 改了一处、skill 里还留着旧文案。

**验收判据**

1. 拿 item 106 里的一个真实问题（例：给某个列表补 `aria-label`）按 skill 走，`npm run lint` 能指出问题位置并最终 0 违规。
2. `check-wire-names.py` 在当前前端上跑出 0 处不一致；手工把 `trade_date` 改成 `date` 后能报出。
3. 新页面模板产出的页面 `typecheck` + `build` 通过，375px 无横向滚动。

### 3.3 `arena-ui-design`

**SKILL.md 骨架**

```markdown
---
name: arena-ui-design
description: 设计或改 ashare-arena 页面视觉与交互时使用：新页面布局、信息层级、空态、去掉说明书式小字、移动端适配。触发词：设计、布局、UI、空态、文案、视觉、间距、层级。
---

# UI 设计

## 什么时候用
- 新页面从零设计，或现有页面「看起来乱/说不清」
- 有人想加说明文字、提示语、引导段落
- 移动端破版

## 必读顺序
1. `frontend/CLAUDE.md` §0（设计原则：布局自解释、少写说明书）
2. `docs/standards/ui-components.md`（组件与交互）
3. `docs/frontend-pages.md`（5 栏信息架构）
4. `docs/standards/labels.md`（中文标签口径）

## 工作流
1. 先画信息层级：主/次/可点，靠位置与字号，不靠标签。
2. 每个区块问三句：这是谁的数据？主操作是什么？哪段字删掉信息量不变？
3. 选组件，不裸写样式。
4. 空态只写下一步（一句话 + 一个按钮）。
5. 危险操作才确认，确认框写「保留什么、失去什么」。
6. 375px / 768px / 1440px 三档过一遍。
7. 遮住所有辅助小字，做 §0.3 三问。

## 门禁
- `npm run lint`（UI 标准）
- 浏览器截图（桌面 + 手机）
- 设计自检三问全过

## 常见错误
- CardDescription 复述 CardTitle
- 控件旁边加解释字
- 空态写产品说明书
- 两个字段语义差用括号注解
- 涨跌色硬编码

## 自检
- [ ] 遮住小字仍看得懂
- [ ] 主操作第一眼可见
- [ ] 每段字删掉都少信息
- [ ] 无硬编码红绿
- [ ] 手机宽度不破版
```

**reference/**

| 文件 | 内容 | 来源 |
|---|---|---|
| `principles.md` | 布局自解释的判定标准与反例 | 复用 `frontend/CLAUDE.md` §0，补 6 张「改前/改后」对照 |
| `patterns.md` | 行情卡、列表、详情抽屉、空态、确认框的固定模式 | 新写（从现有页面抽 8 个真实模式） |
| `copy.md` | 按钮/标题/空态/错误的文案口径 | 复用 `docs/standards/labels.md` + `ui-components.md` §3 |
| `responsive.md` | 5 栏 → 底部 tab 的断点与栅格 | 复用 `frontend/CLAUDE.md` §5 |

**assets/**

- `page-wireframe.md`：一页纸信息架构模板（区块 / 主操作 / 数据来源 / 空态）
- `design-review.md`：评审清单（三问 + 反例 grep）

**scripts/**

- `check-copy.mjs`：扫 `CardDescription` 与 `CardTitle` 文本相似度、扫空态里的「本系统/你可以/请先」等说明书词（现有 lint 只查按钮文案）
- `screenshot.sh`：调 Orca browser 或 Playwright 截 375/1440 两档（依赖可用性待定，标未验证）

**与 `docs/standards/` 的关系**：引用 + **补一份判断层**。`ui-components.md` 管「组件怎么用」，缺「页面该怎么想」；这一份补判断，不重复组件规则。

**验收判据**

1. 选一个现存页面（例：`/market` 行情首页），按 skill 做一次 review，产出 ≥3 条可执行修改，且每条能对应到 §0 的某条原则。
2. `check-copy.mjs` 在当前代码上跑出的每一条都是真问题（人工复核 5 条，0 误报才算过）。
3. 改完后 375px 截图无横向滚动、主操作在首屏。

### 3.4 `arena-git`

**SKILL.md 骨架**

```markdown
---
name: arena-git
description: 在 ashare-arena 仓库做版本操作时使用：开分支、写 commit、开 PR、合并前检查、处理 worktree。触发词：提交、commit、PR、分支、merge、rebase、worktree、发布。
---

# Git 与交付

## 什么时候用
- 开始一片新工作（开分支）
- 写完要提交/开 PR
- 合并前检查、rebase、处理冲突
- 用 worktree 并行开发

## 必读顺序
1. `CONTRIBUTING.md` 的分支/提交/PR 三节
2. `docs/changelog.md` 的合并纪律（append-only、3 条）
3. `.github/pull_request_template.md`

## 工作流
1. 从 `develop` 开 `feature/xxx` 或 `fix/xxx`；不直接改 `develop`/`main`。
2. 小步提交：`type(scope): 中文描述`（type ∈ feat/fix/docs/refactor/test/chore）。
3. 提交前跑本片门禁（见 `arena-verify`）。
4. 同步契约文档 + changelog（append-only，只往顶部加）。
5. 开 PR 到 `develop`，填模板：为什么 / 改了什么 / 怎么验证 / 风险。
6. squash 合并；`main` 只从 `develop` 合。

## 门禁
- `git status` 干净、无 `.env`/密钥
- `python -m scripts.check_changelog_monotonic`
- PR 描述含验证命令与输出
- 不 force-push 共享分支

## 常见错误
- 裸 `git stash` / `stash pop`（多 worktree 共享栈，会拿错）
- 在 worktree 里 cd 到主仓库操作
- 提交 `.env`、apikey、`node_modules`
- changelog 写进 roadmap / 插到中间

## 自检
- [ ] 分支名说清做了什么
- [ ] commit 是原子的
- [ ] 没有密钥
- [ ] changelog 只加了顶部一段
```

**reference/**

| 文件 | 内容 | 来源 |
|---|---|---|
| `branching.md` | 分支模型与保护规则 | 复用 `CONTRIBUTING.md` + `docs/branch-protection.md` |
| `commit.md` | type/scope 词表与好例/坏例 | 新写（现有只有一行格式） |
| `pr.md` | PR 模板逐段填写示例 | 复用 `.github/pull_request_template.md` + 一个真实 PR |
| `worktree.md` | worktree + venv + `.env` + stash 隔离 | 新写（踩坑多，见 §5） |

**assets/**

- `PULL_REQUEST.md.tmpl`：五段式（为什么/改了什么/怎么验证/风险/截图）
- `commit-msg.txt.tmpl`

**scripts/**

- `pre-commit.sh`：`git diff --check` + 密钥扫描（`grep -E "sk-|API_TOKEN=.+"`）+ changelog 单调性
- `branch-name.sh`：校验分支名前缀

**与 `docs/standards/` 的关系**：不涉及；与 `CONTRIBUTING.md` 是引用关系。**若 commit 规范要变强，改 `CONTRIBUTING.md` 并加 commit-msg hook，不在 skill 里另写一套。**

**验收判据**

1. 用 skill 流程开一个真实小分支 → commit → PR，PR 描述五段齐全。
2. `pre-commit.sh` 在含假密钥的暂存区能拦下（退出 1），在干净仓库退出 0。
3. `check_changelog_monotonic` 通过。

## 4. 建议补充的三个 skill

### 4.1 `arena-data`（P1）

- 触发：加数据源、改采集调度、单位/口径对不上、补历史、`gap` 排查。
- reference 复用：`docs/data-source-port.md`、`docs/data-source-inventory.md`、`docs/collection-schedule.md`、`docs/time-semantics.md`、`docs/data-bootstrap.md`、`docs/data-model.md`。
- 新写：`gaps.md`（「缺数据 vs 0 vs 空数组」判断树）、`units.md`（ratio/百分数/金额/股数的口径与历史事故）。
- scripts：`check-gap.py`（扫读路径里 `or 0` / `Decimal(0)` 兜底）、`check-units.py`（扫 pct 字段是否被 ×100 两次）。
- 验收：对 `docs/data-audit-2026-11-23.md` 的 24 条做一次回放，脚本能复现至少 5 条「填 0」或「混单位」。

### 4.2 `arena-verify`（P1）

- 触发：交付前、CI 红、线上 500、要「证明跑起来了」。
- reference：`docs/testing.md`、`CONTRIBUTING.md` 门禁节、`docs/observability.md`。
- scripts：`verify.sh`（按改动类型选门禁：只改前端不跑 pytest；改迁移必须空库升级）、`smoke.py`（打 `/health` + 三个读接口）。
- 验收：在三种改动（纯文档 / 纯前端 / 后端+迁移）上分别跑，命令集正确且总耗时合理。

### 4.3 `arena-onboard`（P1，可与 quickstart 文档合并）

- 触发：新会话、新人、「这项目怎么跑」。
- reference：`deploy-local.md`（待新增）、`docs/README.md`、`CLAUDE.md`。
- 这个 skill 与 quickstart 文档**共用一份事实**：skill 只做「你现在在哪一步、下一步跑什么」，不复制命令。
- 验收：一个没看过仓库的人（或新会话）只读 skill，能在 20 分钟内到 `/health` 成功（Windows WSL 路径）。

## 5. 与现有命令/平台的关系（避免打架）

| 机制 | 职责 | 与 skill 的边界 |
|---|---|---|
| `CLAUDE.md`（根/子目录） | 每轮常驻的硬约定 | skill 不重复；只引用 |
| `.claude/commands/*` | 一次性流程（`/root-cause`、`/redteam`…） | skill 在工作流里说「卡住时跑 `/root-cause`」，不复制其内容 |
| `.claude/hooks/route-prompt.ps1` | 按关键词提示命令 | 可加一条「命中后端关键词 → 提示加载 `arena-backend`」；但 hook 目前**没接线**（无 `settings.json`） |
| 用户级 `~/.claude/skills/ashare-arena` | 给**被交易平台唤醒的 agent** 用 | 与开发 skill 不冲突；**不要同名**，也不要把交易工具说明搬进开发 skill |
| Orca | 读各 agent home 的 skill | 项目内 `.claude/skills` 是否被发现**未验证**；若不被发现，需要 `orca skills install` 或文档说明「Orca worker 用 home skill」 |

## 6. 落地顺序与工作量

| 片 | 内容 | 依赖 | 预计 |
|---|---|---|---|
| S1 | 确认发现规则（Claude Code / Orca / Codex 各实测一次），定目录与命名 | 无 | 0.5 天 |
| S2 | `arena-git` + `arena-verify`（最短、立即有用） | S1 | 1 天 |
| S3 | `arena-backend`（含两个检查脚本 + 模板） | S2 | 2 天 |
| S4 | `arena-frontend` | S2 | 2 天 |
| S5 | `arena-ui-design` | S4 | 1.5 天 |
| S6 | `arena-data` + `arena-onboard`（依赖 quickstart 文档） | S3、quickstart | 2 天 |

## 7. 需要 owner 确认

| # | 选项 | 推荐 |
|---|---|---|
| 1 | skill 数量：A. 只做 owner 点的 4 个 B. 4 + 后 3 个分批 | **B**，但先做 S2/S3 两个验证价值 |
| 2 | 与 `docs/standards` 关系：A. 纯引用 B. 把 standards 搬进 skill reference | **A**（避免两份真相） |
| 3 | 是否给 Orca worker 单独装一份 home skill？A. 先不装 B. 文档说明手动 `orca skills install` | **B**，等 S1 实测结果定 |
| 4 | 是否把「迁移不许 import 应用代码」「提交规范」补进 `CONTRIBUTING.md`？A. 补 B. 只放 skill | **A**（规则该在人类文档里，skill 引用） |
