---
title: 多平台快速开始方案（草案）
aliases: [Quickstart Plan, 快速开始方案]
status: draft
updated: 2026-12-15
tags: [doc/plan, domain/shared, doc/deploy]
code_anchor: [backend/run.py, start-dev.ps1, docker/docker-compose.yml, backend/scripts/bootstrap_history.py]
---

# 多平台快速开始方案（草案）

> 目标：朋友拉下仓库，在 Windows / macOS / Linux 上都能「装依赖 → 起后端 → 起前端 → 有数据可看」。
> 本文件只做方案，不改现有文档与代码。所有事实以本仓库 `develop`（`2b1866b`）为准。

## 0. 结论先行

1. **当前「能跑通」的路径只有一条**：Windows + WSL 里的 PostgreSQL 16 + Redis 7，且 Redis 其实没被代码使用（见 §1.3）。
2. **README 的初始化顺序缺一步**，照它跑会得到一个「迁移成功、接口全空」的库：`bootstrap_history` 在 `securities` 为空时直接返回 gap、不采任何数据（`backend/app/marketdata/application/collect_daily_kline.py:148-151`）。必须先跑 `sync_marketdata --what float-shares`（证券主数据 + 流通股本，`float-shares` 是历史任务名，`securities` 是规范别名，`backend/app/marketdata/application/sync_runner.py:60-62`），再跑历史回补。**这是本轮调研最重要的发现。**
3. **跨平台不是「改代码」问题，是「补启动器 + 拆文档」问题**：`backend/run.py` 本身跨平台（`:51-70`），卡住的是 `start-dev.ps1`（Windows/WSL 硬编码）与只有 PowerShell 版的启动入口。
4. **纯 Docker 现在不成立**：仓库里没有任何 `Dockerfile`（`find . -maxdepth 3 -iname "Dockerfile*"` 无输出），`docker/docker-compose.yml` 只有 postgres:16-alpine + redis:7-alpine 两个中间件（`:2-29`），没有 app 服务。
5. 建议拆四片：**A 初始化链路修正**（最高优先，所有平台共用）→ **B Windows 原生/Docker 中间件** → **C macOS/Linux + `start-dev.sh`** → **D 纯 Docker（含 Dockerfile，可延后）**。

## 1. 现状事实（带证据）

### 1.1 文档体系

| 事实 | 证据 |
|---|---|
| `docs/` 下 70 份 md、共 19,219 行 | `find docs -name "*.md" | wc -l` = 70；`cat docs/**/*.md | wc -l` = 19219 |
| `docs/standards/` 实际 6 份（README + api-contract 830 行 / time 211 / ui-components 378 / labels 266 / frontend-integration-checklist 127） | `wc -l docs/standards/*.md` |
| 根目录 3 份人读文档：`README.md` 184 行、`CONTRIBUTING.md` 154 行、`SECURITY.md`；AI 读：`CLAUDE.md` 145 行 + `backend/CLAUDE.md` 104 行 + `frontend/CLAUDE.md` 160 行 | `wc -l` |
| `check_docs.py` 校验四类：frontmatter 必填、文档互链存在、契约对齐（表名/事件/工具数与代码一致）、反向覆盖只 warn | `scripts/check_docs.py:1-35` |
| `check_docs.py` **只扫 `docs/`**（`DOCS.rglob("*.md")`，`scripts/check_docs.py:88`），不校验根 `README.md` / `CONTRIBUTING.md` / `CLAUDE.md` | 同上 |
| 它**不校验**：分层依赖、适配器写法、迁移写法（只查 data-model 表名）、测试规范、commit 规范、UI 组件用法 | 通读 `scripts/check_docs.py` 全文 |
| `docs/README.md` 第 15 行起是「任务路由」表，已有 12 行（改撮合 / 写前端 / 改接口…） | `docs/README.md:15-45` |

**归纳：哪些是「规则」、哪些只是「说明」**

- 可执行规则（有门禁兜底）：`docs/standards/api-contract.md`（参数名、单位、序列化）、`time.md`（`to_beijing_iso` + lint）、`labels.md`（`test_labels_inventory.py`）、`ui-components.md`（`lint-ui-standards.mjs`）、`frontend-integration-checklist.md`（清单，非自动）、`backend/CLAUDE.md`（散文规则，无自动检查）。
- 纯说明：`architecture.md`、`glossary.md`、`trading-engine.md`、`deployment.md`、`data-bootstrap.md`、`frontend-pages.md`、`chat-ui.md`、`admin-console.md` 等。
- **标准缺口**（本次要补的 skill 正好落在这里）：
  - 后端分层/适配器写法：只有 `backend/CLAUDE.md:81-89` 六步散文，没有模板、没有跨层 import 检查脚本。
  - 迁移约定：`CONTRIBUTING.md:99` 有「加迁移前 `alembic heads`、历史只加不改」，但「不许 import 应用代码」这条只写在 `docs/changelog.md`（2026-11-28 事故）里，新会话看不到。
  - 测试约定：`docs/testing.md` 有金字塔与 `env_data` 口径，但没有「改 X 必须补哪类测试」的映射。
  - 提交/PR 规范：`CONTRIBUTING.md` 有，`check_docs.py` 不管，也没有 commit-msg hook。
  - UI 组件约定：`ui-components.md` 很完整，且有两支 lint；缺的是「新页面从哪个模板起手」。

### 1.2 部署现状

| 事实 | 证据 |
|---|---|
| `run.py` 跨平台：非 Windows 时 `_NEW_GROUP=0`，停 worker 走 `proc.terminate()` | `backend/run.py:51-70`（`_NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)`；`if _NEW_GROUP and hasattr(signal, "CTRL_BREAK_EVENT") ... else: proc.terminate()`） |
| `run.py` 固定 `uvicorn app.main:app --host 0.0.0.0 --port 8700` | `backend/run.py` 的 `CMD` 常量 |
| 启动脚本只有 PowerShell 版，且硬依赖 WSL 的 5432/6379 | `start-dev.ps1:28-36`（PG/Redis 任一不可达 `exit 1`）、`:44`（`.venv\Scripts\python.exe` 硬编码） |
| 仓库无 `start-dev.sh`、无 `Makefile`、无 `Dockerfile` | `find . -maxdepth 2 -name "*.sh"` 空；`find . -iname Dockerfile` 空 |
| 依赖无 Windows-only：`pyproject.toml` 要求 Python ≥3.12，依赖 fastapi/uvicorn/sqlalchemy/asyncpg/alembic/pydantic/redis/arq/apscheduler/httpx/pandas/mcp/pypinyin，无 `pywin32` 等；无 `requirements*.txt` | `backend/pyproject.toml` |
| PostgreSQL 16 是硬依赖；**Redis 当前不是** | `grep -rn "redis" backend --include=*.py` 只命中 `backend/app/core/config.py:25`；缓存实现是进程内 `TTLCache`（`backend/app/shared/infra/cache.py:3,13`） |
| 但 `CONTRIBUTING.md:18` 仍写「Redis 7（后端启动会连）」，`README.md:98` 仍要求 WSL Redis，`start-dev.ps1:33-36` 缺 Redis 直接退出 → **三处与代码不符** | 同上 |
| `docker/docker-compose.yml` 只有中间件：PG 16（默认宿主 15432）+ Redis 7（16379），有 healthcheck 与命名卷，无 init 脚本 | `docker/docker-compose.yml:2-36` |
| PG 无扩展依赖（无 `CREATE EXTENSION`） | `grep -rn "CREATE EXTENSION" backend` 无命中 |
| `/health` 不查库，返回 `{ok, app, env}`；`/` 返回 `{name, docs, health}` | `backend/app/main.py:640-647` |
| PG 不可达时后端仍能启动（lifespan 对 seed/admin 失败只记录），但多数 `/api` 会 500 | `backend/app/main.py:163-235` |
| `bootstrap_history`：`--years`（默认 3）/`--codes`/`--dry-run`/`--throttle`（默认 0.9s），只补 `amount` 空洞、不覆盖已有 OHLC、可中断重跑；5900 只约 1–2 小时 | `backend/scripts/bootstrap_history.py:4-11,44-50,86-94` |
| **前置缺失**：`collect_daily_kline` 在 `securities` empty 时返回 gap 不采集 | `backend/app/marketdata/application/collect_daily_kline.py:141-151` |
| 证券主数据命令：`python -m scripts.sync_marketdata --what float-shares`（`securities` 同义）；item 193 起新股 INSERT、已有行补 NULL 上市日并刷流通股本 | `backend/app/marketdata/application/sync_runner.py:60-62,229-236`；`backend/scripts/sync_marketdata.py:8-9` |
| 历史交易日来自 `index_kline`，日历为空会 `NoTradingDayError`；没有独立节假日建表脚本 | `backend/app/shared/infra/calendar.py`；`backend/app/marketdata/domain/trading_days.py` |
| 前端不需要 `.env`：代理目标默认 `http://127.0.0.1:8700`，可用 `VITE_API_TARGET` 覆盖；`frontend/` 下无任何 `.env` | `frontend/vite.config.ts`；`ls -a frontend | grep -i env` 空 |
| 前端 `strictPort: true`，5173 被占直接失败 | `frontend/vite.config.ts` |
| Node 版本：`engines.node >=22.18.0`（构建与测试同一口径），CI 用 Node 22 跑 `npm test` | `frontend/package.json`；`docs/testing.md` |
| 数据量（真库实测，供验证门参考）：`kline_daily` 18,376,756 行 / `securities` 5,927 / `index_kline` 29,572 / `sector_daily` 159,541 | `docs/deployment.md`「已回填结果」段 |

### 1.3 中间件到底要什么

- **PostgreSQL 16：必须。** 迁移、业务表、测试（`ashare_test`）都依赖。
- **Redis 7：当前不必需。** 代码没有 Redis client 调用；`redis_url` 只是配置项。`docker-compose` 保留它没有坏处（目标态多进程缓存/arq 会用），但**不该出现在「快速开始」的必需前置里**。
- 如果 owner 认为「以后一定要 Redis，不如现在就让朋友装上」，那就保留 compose 里的 redis，但把文档措辞从「必须」改成「目标态依赖，当前可不启」。

## 2. 五种部署方式

图例：✅ 已验证（有文档/脚本依据）｜🟡 部分验证（代码可跑但无脚本）｜⬜ 未验证（需实测）

### A. Windows + WSL（当前唯一官方路径）✅

- **前置**：Windows 10/11；WSL2 + Ubuntu-24.04；WSL 内 PostgreSQL 16 + Redis 7（Redis 可省，但 `start-dev.ps1` 会拦）；Python 3.12；Node 22.18+。
- **步骤**（可直接抄 README:101-131，但补第 1.5 步之前的主数据）：
  ```powershell
  wsl -d Ubuntu-24.04 -u root service postgresql status
  cd backend
  uv sync --frozen; .\.venv\Scripts\activate   # 按 backend/uv.lock 装依赖（item 154，需 uv 0.13.13+）
  copy .env.example .env         # 改 DATABASE_URL 里的 CHANGE_ME
  alembic upgrade head
  python -m scripts.sync_marketdata --what index          # 先有历史交易日
  python -m scripts.sync_marketdata --what float-shares   # 先有 securities，否则下一步空跑
  python -m scripts.bootstrap_history --dry-run
  python -m scripts.bootstrap_history --years 3
  python run.py
  # 另开：cd frontend; npm install; npm run dev
  ```
- **验证门**：`curl http://127.0.0.1:8700/health` 返回 `{"ok": true, ...}`；`http://localhost:5173` 首页有指数条；`select count(*) from securities;` > 0；`select count(*) from kline_daily;` 百万级；`select max(trade_date) from index_kline;` 是最近交易日。
- **坑**：WSL 路径与 Windows 路径不能混用；`.env` 的 host 用 `127.0.0.1`（WSL2 端口转发）；PowerShell 中文乱码；`start-dev.ps1` 必须 UTF-8 with BOM；停后端用 `taskkill /F /T /PID`。

### B. Windows 原生（不用 WSL）🟡

- **前置**：Windows 原生 PostgreSQL 16（EDB installer 或 `winget install PostgreSQL.PostgreSQL.16`）；Python 3.12；Node 22.18+。Redis 不需要。
- **步骤**：装 PG16 → 用 `psql -U postgres` 建角色与库：
  ```sql
  CREATE ROLE ashare_arena_app LOGIN PASSWORD '<自定>';
  CREATE DATABASE ashare_arena OWNER ashare_arena_app;
  ```
  然后同 A 的后端步骤；`.env` 的 `DATABASE_URL` 用 `127.0.0.1:5432`。
- **验证门**：同 A。
- **坑**：`start-dev.ps1` 只探测 5432 且要求 Redis 6379 → 原生 PG 在 5432 时能过第一步，但 Redis 缺失会 `exit 1`。**这一片必须同时提供 `start-dev.ps1` 的 `-SkipMiddlewareCheck` / 读 `.env` 端口，或改用 Docker 中间件（C）**。
- **未验证**：原生 PG 的 `initdb` 默认 `scram-sha-256`，asyncpg 支持，无需额外配置；但 Windows 服务账户权限/防火墙需实测。

### C. Windows + Docker 中间件（推荐给不想装 WSL 的朋友）🟡

- **前置**：Docker Desktop（WSL2 backend）；Python 3.12；Node 22.18+。
- **步骤**：
  ```powershell
  docker compose -f docker/docker-compose.yml up -d
  # .env: DATABASE_URL=postgresql+asyncpg://postgres:postgres@127.0.0.1:15432/ashare_arena
  #       REDIS_URL=redis://127.0.0.1:16379/0   （当前可不填）
  ```
  其余同 A（迁移 → index → float-shares → bootstrap → run.py）。
- **验证门**：`docker compose ps` 两个服务 healthy；`psql -h 127.0.0.1 -p 15432 -U postgres -d ashare_arena -c "\dt"` 有表；同 A。
- **坑**：`start-dev.ps1` 固定探测 5432/6379，**完全跑不了这套**（`start-dev.ps1:29,33`）。要么手工两步启动，要么本片把脚本改成从 `.env` 读端口并允许跳过中间件检查。
- **未验证**：`docker compose` 首次拉镜像约 100MB；Windows 上 `docker compose` 与 `docker-compose` 命令差异。

### D. macOS 🟡

- **前置**：Homebrew；`brew install postgresql@16 node python@3.12`；`brew services start postgresql@16`。
- **步骤**：
  ```bash
  createuser -s ashare_arena_app   # 或 psql -d postgres -c "CREATE ROLE ... LOGIN PASSWORD ..."
  createdb -O ashare_arena_app ashare_arena
  cd backend
  uv sync --frozen && source .venv/bin/activate   # 按 backend/uv.lock 装依赖（需 uv 0.13.13+）
  cp .env.example .env             # 改 DATABASE_URL 密码
  alembic upgrade head
  python -m scripts.sync_marketdata --what index
  python -m scripts.sync_marketdata --what float-shares
  python -m scripts.bootstrap_history --years 3
  python run.py
  # 前端：cd frontend && npm install && npm run dev
  ```
- **验证门**：同 A。
- **坑**：Apple Silicon 上 `asyncpg` / `pandas` 有 wheel，正常；`run.py` 用 `terminate()` 停 worker，不会像 Windows 那样卡 reload；`start-dev.ps1` 不可用（PowerShell Core 也没有 WSL）→ 需要 `start-dev.sh`。
- **未验证**：macOS 上 Homebrew PG 默认端口 5432、默认超级用户是当前系统用户，`CREATE ROLE` 权限需实测。

### E. Linux（Ubuntu/Debian）🟡

- **前置**：`sudo apt install postgresql-16 postgresql-client-16 python3.12 python3.12-venv`；Node 22.18+ 用 nvm 装（Ubuntu 24.04 仓库的 `nodejs` 是 18.19，不够，见 `docs/deploy-local.md` §3.5）。
- **步骤**：同 D，把 `brew services` 换成 `sudo systemctl start postgresql`。
- **验证门**：同 A。
- **坑**：`pg_hba.conf` 默认 `peer`，本地用 `sudo -u postgres psql` 建角色；`python3.12 -m venv` 需 `python3.12-venv` 包；`start-dev.sh` 需要处理无桌面环境（不能开新窗口，应前台/后台 `&`）。
- **未验证**：systemd + PG16 的包名在 Ubuntu 24.04 是否叫 `postgresql-16`（24.04 默认就是 16）。

### F. 纯 Docker（一条命令起全栈）⬜ 未验证，需要新增 Dockerfile

- **现状**：`docker/docker-compose.yml` 只有中间件；仓库无 Dockerfile；数据回补 1–2 小时不适合放容器 entrypoint。
- **建议方案**（若要）：`docker/backend.Dockerfile`（python:3.12-slim + `uv sync --frozen --no-dev`）+ `docker/frontend.Dockerfile`（node:20 + `npm ci && npm run build` + nginx），compose 增加 `backend`（depends_on postgres healthy，command 先 `alembic upgrade head` 再 `python run.py`）与 `frontend`；历史数据用一次性 `docker compose run --rm backend python -m scripts.bootstrap_history --years 3`。
- **取舍**：这会新增 3 个文件与一条维护线（镜像构建、node_modules 缓存、Apple Silicon 架构），收益是「朋友不用装 Python/Node」。**推荐先不做**，等 A–E 文档跑顺、有人真的提这个需求再做（见 §6 选项）。

## 3. 正确的初始化链路（所有平台共用）

```
PG16 就绪
  └─ backend/.env（DATABASE_URL 必须改密码；REDIS_URL 可留默认）
      └─ alembic upgrade head
          └─ python -m scripts.sync_marketdata --what index          # 历史交易日
              └─ python -m scripts.sync_marketdata --what float-shares  # securities + 流通股本
                  └─ python -m scripts.bootstrap_history --dry-run
                      └─ python -m scripts.bootstrap_history --years 3   # 1–2h，可中断
                          └─ python run.py  +  npm run dev
```

为什么顺序不能反：

- `bootstrap_history` 的 universe 来自 `securities`（`backend/scripts/bootstrap_history.py:71`）；空表时它自己会 fallback 到 5900 只估算（`dry-run` 能打印），但真正采集时 `collect_daily_kline` 会因 `universe` 为空直接返回 gap（`backend/app/marketdata/application/collect_daily_kline.py:148-151`）。
- 历史交易日来自 `index_kline`（`backend/app/shared/infra/calendar.py`），不先跑 `--what index`，凡是走「昨日/上一交易日」的接口都会抛 `NoTradingDayError`。
- `float-shares` 只跑一次即可，重跑是幂等补缺（`sync_runner.py:229-236`）。

## 4. 验证门（写进 README 的「跑起来了」清单）

1. `curl -s http://127.0.0.1:8700/health` → `{"ok":true,...}`。
2. 打开 `http://localhost:5173`，行情首页指数条有数字、无「加载失败」。
3. SQL（用 `backend/.env` 里的库）：
   ```sql
   select count(*) from securities;        -- 期望 ~5927（全市场）
   select count(*) from kline_daily;       -- 期望百万级以上（3 年回补后）
   select max(trade_date) from index_kline;-- 期望最近交易日
   select count(*) from zt_pool;           -- 当天跑过采集则 > 0
   ```
4. `http://localhost:5173/admin` 能登录（需要 `create_admin.py`，属可选步骤）。

## 5. 文档分工与 README 长度

| 内容 | 放哪 | 理由 |
|---|---|---|
| 一句话定位 + 架构图 + 已实现表 + 技术栈 | `README.md` 保留 | 访客第一屏 |
| 30 秒快速开始（只写「Windows + WSL」与「Docker 中间件」两条主路径） | `README.md` 快速开始，控制在 60 行内 | 朋友默认路径 |
| 五平台完整步骤、前置依赖、验证门、坑表 | 新增 `deploy-local.md` 一份（或拆 `deploy-windows.md` / `deploy-macos-linux.md` 两份，均拟新增） | 长度与分支多，README 放不下 |
| 生产部署、反向代理、备份、监控 | `docs/deployment.md`（已有） | 不混本地开发 |
| 数据回补口径 | `docs/data-bootstrap.md`（已有）+ 补「先 float-shares」 | 单一事实来源 |

**推荐**：`README.md` 只留「两条主路径 + 链到 `deploy-local.md`（拟新增）」，把五平台细节搬新文档；README 快速开始从 38 行压到 ~45 行（含 Docker 与验证门），总长不增。

## 6. 需要 owner 确认的取舍（我不拍板）

| # | 选项 | 推荐 | 理由 |
|---|---|---|---|
| 1 | Redis 是否继续算必需前置？A. 降级为可选（文档与脚本都不拦） B. 保持必需 C. 只在 compose 里保留 | **A** | 代码当前不连 Redis（唯一命中是 `config.py:25`）；拦一个用不上的服务是新人第一道墙 |
| 2 | 纯 Docker 全栈是否本轮做？A. 先不做 B. 只加 backend Dockerfile C. 全栈 + compose | **A**（B 可作为下一轮） | 无 Dockerfile，新增维护线；本地已有 Docker 中间件路径 |
| 3 | `start-dev` 是否扩展成跨平台？A. 保留 ps1 + 新增 `start-dev.sh` B. 改成一个 Python 启动器 `scripts/dev.py` 全平台 | **B 长期、A 短期** | 两个脚本会漂移；但 Python 启动器的窗口/信号处理在 Windows 上要重写，先 A 后收 |
| 4 | 平台文档拆几份？A. 一份 `deploy-local.md` B. 按 OS 拆三份 | **A** | 五平台步骤 80% 相同，拆开会产生五份要同步的真相 |
| 5 | `start-dev.ps1` 的中间件检查怎么改？A. 从 `.env` 读 host/port B. 加 `-SkipMiddlewareCheck` C. 两者都做 | **C** | 读 `.env` 是正解，开关给「我确定中间件在跑」的人 |

## 7. 未验证清单（下一轮必须在真机跑一遍）

- [ ] Windows 原生 PG16（B）从零到 `/health` 成功。
- [ ] Docker 中间件（C）+ `start-dev.ps1` 跳过检查后的完整链路。
- [ ] macOS（Apple Silicon）与 Ubuntu 24.04 的 `uv sync --frozen` 是否全有 wheel、是否需要编译工具。
- [ ] `sync_marketdata --what float-shares` 首次耗时（东财分页拉全市场）——文档目前没有这个数。
- [ ] `bootstrap_history --years 3` 在非 Windows 上的中断/续跑行为。
- [ ] 新建库后 migrations 74 个是否全部通过（CI 已用空库跑过，但本地 `ashare_arena_app` 非 superuser 的权限差异未验证）。

## 8. 本片验收门

- 新增 docs 下的 `deploy-local.md`，含五平台矩阵、可复制命令、验证门、坑表；所有未实测步骤标「未验证」。
- `README.md` 快速开始改成两条主路径 + 链到新文档，长度 ≤ 50 行。
- `start-dev.ps1` 支持从 `.env` 读端口 + `-SkipMiddlewareCheck`，且 Redis 缺失不再 `exit 1`（或明确降级为 warning）。
- 新增 `start-dev.sh`（Linux/macOS），与 ps1 行为对齐（迁移 → 清 8700 → 起后端 → 起前端）。
- `python scripts/check_docs.py` 0 error 0 warning。
- 至少在一台非 Windows 机器上按文档从零走通并截图/贴命令输出。
