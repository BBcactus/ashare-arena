# 贡献指南

## 这个项目是什么

ashare-arena（缅A竞技场）是一个 **AI A 股模拟盘竞技场**：Claude Code / Codex 等外部 agent 通过 MCP + Agent Bridge 接入，主动交易、自主订阅分析、在竞技场中比赛。**不涉及真实资金。**

一句话理念：**数字归工具，判断归 agent，执行归风控。**

先读 [README.md](README.md) 了解全貌，再读 [CLAUDE.md](CLAUDE.md) 与 [docs/README.md](docs/README.md) 了解开发约定。

## 本地怎么跑起来

### 0. 准备中间件

- **Python 3.12+**
- **uv 0.13.13+**（<0.14；后端依赖锁定在 `backend/uv.lock`，按 lock 安装见 [`docs/testing.md`](docs/testing.md)）
- **Node 22.18+**（前端；构建与 `npm test` 同一口径，见 [`docs/testing.md`](docs/testing.md)）
- **PostgreSQL 16**（必须；测试与迁移都依赖它）
- **Redis 7**（可选：目标态依赖，当前代码不连缓存——缓存走进程内 TTLCache，可以不启动）

Windows 开发环境默认用 WSL 里的 PostgreSQL 16。任何系统都可以用 Docker 起一份：

```bash
# 密码必填（compose 不提供默认值，缺失会直接报 required variable 退出）
export POSTGRES_PASSWORD=$(openssl rand -hex 16)
export REDIS_PASSWORD=$(openssl rand -hex 16)
docker compose -f docker/docker-compose.yml up -d
# 宿主机端口 15432（PG）/ 16379（Redis），只绑 127.0.0.1，避开本机 5432 / 6379
# backend/.env 的 DATABASE_URL 用同一个 POSTGRES_PASSWORD
```

五个平台（Windows+WSL / Windows 原生 / Windows+Docker / macOS / Linux）的完整命令、验证门与坑表见 [docs/deploy-local.md](docs/deploy-local.md)。

装 uv（0.13.13+）：Windows `winget install --id=astral-sh.uv -e`，或 PowerShell
`powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`；
macOS `brew install uv`；Linux `curl -LsSf https://astral.sh/uv/install.sh | sh`。装完重开终端后用
`uv --version` 确认。旧 `pip install -e ".[dev]"` 不再安装 dev 工具，统一用 `uv sync --frozen`。

### 1. 后端

```bash
cd backend
uv sync --frozen          # 按 backend/uv.lock 装齐运行期 + dev 依赖（uv 0.13.13+）
# Windows: .\.venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate

cp .env.example .env      # Windows: copy .env.example .env
# 把 .env 里的 CHANGE_ME 换成本机真实密码；若用 docker compose，记得把端口改成 15432 / 16379

alembic upgrade head      # 建表 / 升级到最新迁移

# 首次部署还要按顺序初始化数据，否则回补会安静地采空（见 docs/data-bootstrap.md）
python -m scripts.sync_marketdata --what index          # 交易日历（index_kline）
python -m scripts.sync_marketdata --what float-shares   # securities 主数据 + 流通股本
python -m scripts.bootstrap_history --dry-run           # 先看请求量（codes_from=「全市场规模估算」= 上两步没落库）
python -m scripts.bootstrap_history --years 3           # 回补个股日线

python run.py             # http://localhost:8700 ，改 app/ 自动重启
```

> ⚠️ 不要用 `uvicorn --reload`：Windows 上它给 worker 发 `CTRL_C_EVENT` 后无限 `join()`，SSE 长连接会让它永久卡在「Reloading...」。停后端也不要只 `Stop-Process`，`--reload` 是父子两进程，用 `taskkill /F /T /PID <pid>`。

### 2. 前端

```bash
cd frontend
npm install
npm run dev               # http://localhost:5173 ，/api 代理到 8700
```

### 3. 一键启动

项目根目录执行 `.\start-dev.ps1`（Windows，`-SkipMiddlewareCheck` 可跳过中间件探测）或 `./start-dev.sh`（macOS/Linux，**未实测**）：会先清旧进程，再起前后端，并自动跑 `alembic upgrade head`。中间件地址从 `backend/.env` 的 `DATABASE_URL` / `REDIS_URL` 解析；Redis 探测不到只警告。

### 4. 验证跑通了

- 后端接口文档 <http://localhost:8700/docs>
- 前端 <http://localhost:5173>
- 管理后台 <http://localhost:5173/admin>

## 门禁怎么跑

PR 的 CI（`.github/workflows/ci.yml`）跑的就是下面这几条，本地先跑一遍能省一轮等待：

```bash
# 后端（在 backend/ 下）
ruff check app tests
ruff check scripts            # CI 不覆盖，本地验收补跑，也应 0
alembic upgrade head
alembic heads                 # 必须只有一行（单头）
pytest tests -q
python ../scripts/check_docs.py   # 0 error 0 warning
python ../scripts/check_holidays.py   # 休市表：0 error（`--today` 可指定日期复核）
python -m scripts.check_listener_version_bump   # 改了 listener 包就必须 bump（纯注释/docstring 放过）

# 前端（在 frontend/ 下，改了前端才需要）
npx tsc -b --noEmit
npm run build
```

CI 会起一个 PostgreSQL 16 service container，库名 `ashare_test`，所以「连不上库就 skip」的用例在 CI 里是**真跑**的。本地如果没有可连的库，这些用例会静默跳过——别把跳过当通过。

> listener 版本门禁按 `origin/develop`（CI 里是 PR 的 base，push 时是推送前的提交）比较。改了
> `backend/app/agent/listener/**/*.py` 的实质代码（AST 比较忽略注释与 docstring）却没提升
> `listener/__init__.py` 的 `__version__` 会非 0 退出——已安装的 agent 只有版本变了才会升级。
> pre-commit 用 `--staged` 只看暂存区，版本号记得一起 `git add`。

> `alembic upgrade head --sql`（离线渲染）在本仓库**不可用**：`20261120_e96689f307e0` 的回填调了 `result.all()`，offline 模式下 bind 是 `None`。CI 因此只跑连真库的 `alembic upgrade head`。别为了加离线 job 去改历史迁移。

## 分支与 commit 规范

- 从 `develop` 切分支：`feature/<简短英文>`、`fix/<简短英文>`、`hotfix/<简短英文>`。
- PR 合到 `develop`；`main` 只从 `develop` 合入。
- commit 格式：`type(scope): 中文描述`
  - `type`：`feat` / `fix` / `chore` / `docs` / `refactor` / `test`
  - `scope`：领域名（`trading` / `marketdata` / `agent` / `identity` / `competition` / `analysis` / `strategy` / `system` / `notification` / `shared`），跨域用 `docs` / `chore`
  - 描述用中文（整个项目以中文语境为主）

例：`fix(trading): 撮合时盘口年龄闸门漏判停牌股`

## 代码约定

**不要在这里抄一份规范**——抄了必过期。以 [CLAUDE.md](CLAUDE.md)、[backend/CLAUDE.md](backend/CLAUDE.md)、[frontend/CLAUDE.md](frontend/CLAUDE.md) 和 [docs/](docs/README.md) 为准。

三条最容易踩的硬规矩：

1. **分层**：`api/` → `application/` → `domain/` ← `infrastructure/`，依赖单向；`domain` 不 import fastapi / sqlalchemy / httpx 等任何框架。
2. **跨域只读用 `table()` 投影，不 import 对方的 ORM**。例子见 `backend/app/shared/events/infrastructure/directory.py`——共享内核要知道 agent 的名字，但不能 import `agent` 域的模型。
3. **加迁移前先 `alembic heads`**，`down_revision` 写上当前 head；历史迁移只加不改。迁移撞成双头 CI 会红。

前端只用 shadcn/ui 组件（`frontend/src/components/ui`），不裸写样式；后端所有 MCP 工具返回 `{fact, gap, evidence, as_of}` 四段。

## 改了要注意的

改了下面这些东西，要同步对应文档，否则 `python scripts/check_docs.py` 或 `test_mcp_tools_inventory.py` 会红：

| 改了什么 | 同步哪里 |
|---|---|
| 事件类型（`shared/events/domain/catalog.py`） | `docs/event-catalog.md` |
| MCP 工具（`agent/api/mcp_server.py`） | `docs/mcp-tools.md`（含工具总数）、`test_mcp_tools_inventory.py` |
| 数据模型 / 迁移 | `docs/data-model.md` |
| REST 接口 | `docs/api-reference.md` |
| 术语 / 领域边界 | `docs/glossary.md`、`docs/architecture.md` |

`check_docs.py` 会校验 frontmatter、文档互链、表名 / 事件名 / 工具名与代码对齐。新增 `docs/*.md` 必须带 frontmatter（`title` / `status` / `updated` / `tags` / `code_anchor`，`code_anchor` 指向真实存在的路径）。

## 合并纪律（append-only 文档）

`docs/changelog.md` 是 append-only 文档：既有段落只增不减、不改名。真实事故：feature 分支基于较早的分支点、带着旧版 changelog 合回 `develop` 时，git 判「无冲突」直接取 feature 侧版本，`develop` 上新增的两整段被整体覆盖（`e0223bb` 吃掉 item 117 / item 130，9 分钟后才补回）。审计见 [docs/merge-audit-2026-11-24.md](docs/merge-audit-2026-11-24.md)。

合并涉及 `docs/changelog.md` 时，按这三条做：

1. **先同步再合并**：合并前先 `git merge origin/develop` 到 feature 分支，解决完再合回 `develop`；不要拿旧分支直接覆盖目标分支的 changelog。
2. **冲突两侧都留**：有冲突时两侧条目都保留，按时间升序重排；不许「取一个版本」了事。
3. **合并后核对**：跑一次窄门禁 + 一次抽查。

```bash
# 在 backend/ 下：合并结果的 ✅ 段落必须覆盖第一父（develop），只增不减
python -m scripts.check_changelog_monotonic origin/develop HEAD
# 已经形成合并提交时，显式拿第一父比（等价于上面的事后口径）
python -m scripts.check_changelog_monotonic HEAD^1 HEAD

# 全量审计保持 report-only，每周围一次，人判候选清单
# ⚠️ 会覆写 docs/merge-audit-<日期>.md：日期区间要圈到目标合并，跑完 git diff 看一眼再提交
python -m scripts.audit_merges --since <上次审计日>
```

`check_changelog_monotonic` 只做「append-only 文档不许少段」这一件事（2 次 `git show`，退出码 0/1），**不进 CI 必过门禁**——全量逐行审计误报率 95%，但「少段 / 改名」命中就是真问题。段落标题被改名也会报，按提示合并两侧内容即可。

## PR 流程

1. 从 `develop` 切分支开发。
2. 本地跑完「门禁怎么跑」里的命令。
3. 开 PR 到 `develop`，按模板写清「改了什么 / 为什么 / 怎么验证 / 影响哪些域」。
4. CI 全绿 + 至少一个 approve 才能合并。
5. 用 **squash** 合并，保持 `develop` 历史一条一个功能。
6. 发版时 `develop` → `main`。

分支保护的具体配置见 [docs/branch-protection.md](docs/branch-protection.md)（那是仓库设置，不在代码里）。
