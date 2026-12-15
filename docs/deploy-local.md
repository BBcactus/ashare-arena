---
title: 本地部署（五平台）
aliases: [Deploy Local, 本地部署, 本地跑起来, Local Quickstart]
status: stable
updated: 2026-12-16
tags: [doc/guide, domain/ops]
code_anchor: [start-dev.ps1, start-dev.sh, backend/run.py, backend/.env.example, backend/scripts/sync_marketdata.py, backend/scripts/bootstrap_history.py, docker/docker-compose.yml]
---

# 本地部署（五平台）

从停写快照恢复到独立候选库。先运行 python -m scripts.check_market_snapshot --save baseline.json。通过 python -m scripts.clean_identity_fixtures --help 选择测试记录，预览后在候选库显式传入数据库名执行。再运行 python -m alembic upgrade head 和 python -m scripts.check_market_snapshot --compare baseline.json。发布配套前后端及 listener。回滚使用旧包和快照。

> 把仓库在**一台开发机**上跑起来：中间件（PostgreSQL，Redis 可选）→ 建表 → 初始化数据 → 后端 8700 + 前端 5173。
> 生产部署（CI/CD、备份、监控）不在这里，见 `docs/deployment.md`。
> 历史数据的口径与耗时见 `docs/data-bootstrap.md`，本文只给平台差异与坑。

## 1. 共通五步（所有平台都一样）

```bash
cd backend
uv sync --frozen                   # 按 backend/uv.lock 装依赖（首次/拉新后；需 uv 0.13.13+）
source .venv/bin/activate          # Windows: .\.venv\Scripts\activate

alembic upgrade head                              # 1. 建表（必须在 backend 目录下跑）
python -m scripts.sync_marketdata --what index          # 2. 交易日历：index_kline 全历史
python -m scripts.sync_marketdata --what float-shares   # 3. securities：证券主数据 + 流通股本
python -m scripts.bootstrap_history --dry-run           # 4. 看请求量与耗时（不发真实请求）
python -m scripts.bootstrap_history --years 3           # 5. 回补个股日线（1–2 小时，可中断）
```

**还没装 uv（0.13.13+，<0.14）**：

- Windows：`winget install --id=astral-sh.uv -e`，或 PowerShell `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`
- macOS：`brew install uv`
- Linux：`curl -LsSf https://astral.sh/uv/install.sh | sh`

装完重开终端，`uv --version` 确认（CI 与 lock 生成版本是 0.13.13）。旧 `pip install -e ".[dev]"` 不再装
pytest/ruff/mypy（dev 依赖在 `[dependency-groups].dev`），统一走 `uv sync --frozen`。已有旧 venv 直接
`uv sync --frozen` 即可就地拉齐到 lock 版本（会升级/卸载多余包，回滚见 `docs/deployment.md` §四·附）。
`backend/uv.lock` 必须用默认 PyPI 生成——用 `UV_DEFAULT_INDEX` 等镜像生成的 lock 在 CI
`uv lock --refresh` 会因 wheel URL 不同产生 diff 报红；`--refresh` 本身每次都要访问索引元数据（CI
本就需要网络装包）。

**顺序不能换**，跳过第 2、3 步不会报错，只会安静地采空：

| 跳过 | 后果 | 依据 |
|---|---|---|
| `--what index` | 交易日历是空表，「昨日」回溯/盘中盘后判断/采集对齐全部失准 | 交易日 = `index_kline` 里出现过的日期（`backend/app/shared/infra/calendar.py:3`） |
| `--what float-shares` | `securities` 空 → 股票池空 → `collect_daily_kline` 直接返回 gap，一条不采 | `backend/app/marketdata/application/collect_daily_kline.py:148-151` |

`float-shares` 是历史任务名，写的是 `securities` 表；`securities` 是同一任务的规范别名
（`backend/app/marketdata/application/sync_runner.py` 的 `DAILY_TABLE_WHAT`），两个名字只跑一次。

**Redis**：目标态依赖，**当前代码不连**（`backend/app/shared/infra/cache.py` 是进程内 TTLCache，
`redis` 只出现在 `backend/app/core/config.py` 的配置项里）。可以不启动；`backend/.env` 里
`REDIS_URL` 留着不影响启动，`start-dev` 脚本探测不到只警告。

## 2. 平台矩阵

| 平台 | 中间件 | 一键脚本 | 状态 |
|---|---|---|---|
| Windows + WSL2（Ubuntu-24.04） | WSL 里的 PG16（`127.0.0.1:5432`，WSL2 自动转发） | `.\start-dev.ps1` | ✅ 已验证（维护者日常路径） |
| Windows 原生 PostgreSQL 16 | Windows 服务 PG16（`127.0.0.1:5432`） | `.\start-dev.ps1` | ⬜ **未验证** |
| Windows + Docker 中间件 | 容器 PG16（`127.0.0.1:15432`）+ 可选 Redis（`16379`） | `.\start-dev.ps1` | ⬜ **未验证**（只静态核对了端口与 `.env` 字段） |
| macOS | Homebrew PG16（`127.0.0.1:5432`） | `./start-dev.sh` | ⬜ **未验证** |
| Linux（Debian/Ubuntu） | apt PG16（`127.0.0.1:5432`） | `./start-dev.sh` | ⬜ **未验证** |

`start-dev.sh` 本身也只做过静态验证（`bash -n`、参数解析、路径拼装、端口探测函数），
**macOS / Linux 上没有端到端跑过**。第一次跑若失败，按 §3 的手动命令逐段排查。

## 3. 各平台命令

### 3.1 Windows + WSL2（已验证）

前置：WSL2 + Ubuntu-24.04、Windows 侧 Python 3.12、uv 0.13.13+（后端依赖锁定，见 `docs/testing.md`；没装见 §1 安装命令）、Node 22.18+（Ubuntu 24.04 自带 Node 18 不够，装法见 §3.5）；PG16 与角色 `ashare_arena_app`、库 `ashare_arena` 已建好。

```powershell
# 中间件（服务随发行版自启；没起就 start）
wsl -d Ubuntu-24.04 -u root service postgresql status
wsl -d Ubuntu-24.04 -u root service postgresql start

# 代码侧：走 §1 的五步
# 没装 uv：winget install --id=astral-sh.uv -e（或 PowerShell：irm https://astral.sh/uv/install.ps1 | iex），重开终端
cd backend
uv sync --frozen             # 按 backend/uv.lock 装齐运行期 + dev 依赖
.\.venv\Scripts\activate
copy .env.example .env       # DATABASE_URL 里的 CHANGE_ME 换成真实密码

# 起服务：一键
.\start-dev.ps1              # 中间件检查 → alembic → 前端依赖 → 8700 + 5173 各一个窗口

# 或手动：后端前台 + 前端另开窗口
python run.py
cd frontend; npm install; npm run dev
```

`start-dev.ps1` 的中间件地址从 `backend/.env` 的 `DATABASE_URL` / `REDIS_URL` 解析（IP 与端口都读，
解析不到才退回 `127.0.0.1:5432` / `6379`）；`-SkipMiddlewareCheck` 跳过端口检查，
适合中间件在远程或你自己刚确认过。PG 不可达 → 退出；Redis 不可达 → 只警告。

### 3.2 Windows 原生 PostgreSQL 16（未验证）

前置：EDB 的 PostgreSQL 16 安装包，安装时装的服务端口 5432，记住 `postgres` 超级用户密码。

```powershell
# 建角色与库（把 <pwd> 换成你要写进 .env 的密码）
psql -U postgres -c "CREATE ROLE ashare_arena_app LOGIN PASSWORD '<pwd>';"
psql -U postgres -c "CREATE DATABASE ashare_arena OWNER ashare_arena_app;"

# 没装 uv：winget install --id=astral-sh.uv -e（或 PowerShell：irm https://astral.sh/uv/install.ps1 | iex），重开终端
cd backend
uv sync --frozen             # 按 backend/uv.lock 装齐运行期 + dev 依赖
.\.venv\Scripts\activate
copy .env.example .env       # DATABASE_URL=postgresql+asyncpg://ashare_arena_app:<pwd>@127.0.0.1:5432/ashare_arena
.\start-dev.ps1
```

坑：这条路径与 WSL 的 PG 抢 5432——装原生 PG 前先 `wsl -d Ubuntu-24.04 -u root service postgresql stop`，
或把原生 PG 端口改成 5433 并同步改 `.env`。连接串**写 `127.0.0.1` 别写 `localhost`**（§6）。

### 3.3 Windows + Docker 中间件（未验证）

前置：Docker Desktop（WSL2 后端即可）。

```powershell
# compose 不再提供默认密码：两个 env 都必须先设（缺失时 up 直接报错退出）
$env:POSTGRES_PASSWORD = "dev-$(New-Guid)"   # 本机开发随机密码；别提交进仓库
$env:REDIS_PASSWORD    = "dev-$(New-Guid)"
docker compose -f docker/docker-compose.yml up -d
docker compose -f docker/docker-compose.yml ps      # postgres / redis 应为 healthy

# 没装 uv：winget install --id=astral-sh.uv -e（或 PowerShell：irm https://astral.sh/uv/install.ps1 | iex），重开终端
cd backend
uv sync --frozen
copy .env.example .env
# 改成 docker 口径（超级用户 postgres / 上面设置的 POSTGRES_PASSWORD / 库 ashare_arena）：
#   DATABASE_URL=postgresql+asyncpg://postgres:<POSTGRES_PASSWORD>@127.0.0.1:15432/ashare_arena
# Redis 若要一起用：REDIS_URL=redis://default:<REDIS_PASSWORD>@127.0.0.1:16379/0
.\start-dev.ps1
```

宿主端口 `15432`（PG）/ `16379`（Redis）是为了避开 WSL 里的 5432/6379；端口被占时用
`$env:POSTGRES_PORT=25432` 之类覆盖 compose 的 `POSTGRES_PORT` / `REDIS_PORT`，同时改 `.env`。
宿主端口**只绑 `127.0.0.1`**（局域网其他机器连不上，这是有意的）。`docker` 目录里的 redis 服务
**保留**（目标态要用），当前代码不连，`up -d` 起了也无害。**这套 compose 仅本机开发，不可当生产部署**。

### 3.4 macOS（未验证）

前置：`brew install postgresql@16 python@3.12 node uv`（Homebrew 的 `node` 是当前稳定版，满足 `>=22.18.0` 要求）。

```bash
brew services start postgresql@16
# Homebrew 的 PG 默认超级用户是当前系统用户，直接建角色与库
psql postgres -c "CREATE ROLE ashare_arena_app LOGIN PASSWORD 'xxx';"
psql postgres -c "CREATE DATABASE ashare_arena OWNER ashare_arena_app;"

cd backend
uv sync --frozen && source .venv/bin/activate   # 按 backend/uv.lock 装齐运行期 + dev 依赖
cp .env.example .env         # DATABASE_URL 里的 CHANGE_ME 换成上面的密码
cd ..
./start-dev.sh               # 或按 §1 手动五步 + python run.py / npm run dev
```

坑：`psql` 可能不在 PATH（Apple Silicon 在 `/opt/homebrew/opt/postgresql@16/bin`）；`uv sync --frozen` 按 `backend/.python-version`（3.12）选解释器，找不到时会自动下载；`.env.example` 里的 `CHANGE_ME` 不换会 `password authentication failed`。

### 3.5 Linux / Debian、Ubuntu（未验证）

前置：`sudo apt install -y postgresql-16 python3.12`（Ubuntu 24.04 自带 Python 3.12）；uv 0.13.13+ 用官方脚本装：`curl -LsSf https://astral.sh/uv/install.sh | sh`。

**Node 不能走 `apt install nodejs`**：Ubuntu 24.04 仓库里是 Node 18.19，低于要求的
`>=22.18.0`，也不能跑 `npm test`。用 nvm 装 22（与前端 `frontend/.nvmrc` 一致）：
```bash
curl -o- https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.1/install.sh | bash
. "$HOME/.nvm/nvm.sh"
cd frontend && nvm install    # 读 .nvmrc（22），装最新 22.x
```
不想用 nvm 就换 NodeSource 的 22.x：`curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash - && sudo apt install -y nodejs`。

前端版本要求是单一口径：`frontend/package.json` 的 `engines.node` 为 `>=22.18.0`，**构建与 `npm test` 用同一个下限**（22.18 起原生 type stripping 默认开启，且 `node --test` 支持 glob；见 `docs/testing.md`）。Node 22 满足要求。

```bash
sudo systemctl enable --now postgresql

sudo -u postgres psql -c "CREATE ROLE ashare_arena_app LOGIN PASSWORD 'xxx';"
sudo -u postgres psql -c "CREATE DATABASE ashare_arena OWNER ashare_arena_app;"

cd backend
uv sync --frozen && . .venv/bin/activate   # 按 backend/uv.lock 装齐运行期 + dev 依赖
cp .env.example .env
cd ..
./start-dev.sh
```

坑：`uv sync` 自己建 venv，不需要 `python3.12-venv`（只有手动 `python3 -m venv` 才需要，缺它时报一行 `ensurepip is not available`）；
`pg_hba.conf` 走 `peer` 的发行版上，`psql -U ashare_arena_app` 从 unix socket 连会失败——
本项目走 TCP（`127.0.0.1:5432`），不受影响，但手工 `psql` 排障时记得加 `-h 127.0.0.1`。

## 4. 验证门（跑完五步自己验一遍）

```bash
cd backend
python -m alembic -c alembic.ini current          # 输出 head 的 revision
python -m scripts.bootstrap_history --dry-run     # codes_from 应为 "securities"
```

```sql
-- 库里的四个数（psql -h 127.0.0.1 -U ashare_arena_app -d ashare_arena）
SELECT count(*) FROM index_kline;                 -- > 0，交易日历有来源
SELECT count(*) FROM securities;                  -- ≈ 5900
SELECT count(*) FROM kline_daily;                 -- 千万级
SELECT max(trade_date) FROM kline_daily;          -- 最近一个交易日
```

起服务后：`curl http://127.0.0.1:8700/health`（返回 `{name, docs, health}`），
前端 `http://localhost:5173` 能出页面且 `/api` 请求不是 502。

## 5. 两种启动器

| | `start-dev.ps1`（Windows） | `start-dev.sh`（macOS/Linux） |
|---|---|---|
| 中间件检查 | 从 `backend/.env` 解析 host/port，PG 不可达退出、Redis 只警告 | 同上 |
| 跳过检查 | `-SkipMiddlewareCheck` | `--skip-middleware-check` |
| 迁移 | 每次启动跑 `alembic upgrade head`（幂等） | 同上 |
| 前端依赖 | `frontend/scripts/ensure-deps.mjs`，缺 `node_modules/.bin/vite` 自动 `npm install` | 同上 |
| 旧进程 | 按 pid 文件 + 端口 `taskkill /F /T` 清 8700 / 5173 | 检测到端口被占就报错退出（不自动 kill，给出 `lsof` 命令） |
| 窗口 | 前后端各开一个 PowerShell 窗口，关窗口即停 | 后端前台、前端后台（日志 `frontend/dev.log`），Ctrl-C 一起停 |

两者都**不用 `uvicorn --reload`**：Windows 上它给 worker 发 `CTRL_C_EVENT` 后无限 `join()`，
SSE 长连接会让它永久卡在「Reloading...」。停后端用 `taskkill /F /T /PID <pid>`（只 `Stop-Process`
会留下孤儿 worker 继续占 8700）。

## 6. 坑表

| 现象 | 原因 | 处理 |
|---|---|---|
| 回补跑了但 `codes`/行数是 0 | `securities` 空，股票池为空 | 先 `--what float-shares`，再回补 |
| `NoTradingDayError: 交易日历为空` | `index_kline` 没采 | 先 `--what index` |
| `password authentication failed` | `.env` 里的密码与 PG 实际角色不一致 | 改 `.env`；alembic/脚本每次重读，不用重启中间件 |
| `psql` 能连、`alembic` 连不上 | 连接串写了 `localhost`，解析到 IPv6 `::1`，PG 只监听 IPv4 | 连接串一律写 `127.0.0.1` |
| `Path doesn't exist: alembic` | 不在 `backend/` 下跑（`script_location` 按 cwd 解析） | `cd backend` 后再跑 |
| `uv lock --check` 失败（lock 过期） | 改了 `backend/pyproject.toml` 没重锁 | `cd backend && uv lock`（用 0.13.13）后连同 `backend/uv.lock` 一起提交 |
| `uv: command not found` / PowerShell「无法将“uv”项识别为」 | 没装 uv 或装完没重开终端（PATH 未刷新） | 按 §1 安装（Windows `winget install --id=astral-sh.uv -e` 或 `irm https://astral.sh/uv/install.ps1 \| iex`）；重开终端后 `uv --version` |
| `ModuleNotFoundError: pytest` / `ruff` | 旧 `pip install -e ".[dev]"` 或旧 venv 没装 dev 组 | `cd backend && uv sync --frozen` |
| `uv` 报 `required-version` 不满足 | uv 不在 `>=0.13.13,<0.14`（太旧或太新） | 装 uv 0.13.13（CI 同版本）；升级 uv 时同步改 pyproject 与 CI pin 并重锁 |
| 首次 `uv sync --frozen` 升级了 14 个包 | 旧 venv 落后于 lock（预期行为） | 先 `uv pip freeze --python .venv/bin/python > freeze.bak`，生产先在 staging 验证；回滚见 `docs/deployment.md` §四·附 |
| 回退 commit 后 venv 仍是新版本 | `revert`/`pip install` 不会降级已装的新版本 | 用 `cd backend && uv sync --frozen` 对齐旧 lock（或 `uv lock --upgrade-package "包==旧版本"` 后 sync）；详见 `docs/deployment.md` §四·附 |
| 手改过 `backend/uv.lock`（改 URL/hash） | `uv lock --check` 只比 pyproject，不校验 lock 内容 | 不要手改；`cd backend && uv lock --refresh` 还原规范 lock，CI 的 refresh+diff 会拦住 |
| Redis 不可达的 WARNING | Redis 可选 | 忽略，或 `docker compose ... up -d redis` |
| `Port 5173 is already in use` | 前端 `strictPort: true` | 关掉上一个 dev server；sh 版会直接提示 |
| 8700 显示被占但 `Get-Process` 找不到 | `--reload` 孤儿 worker | `taskkill /F /T /PID <pid>`，或直接跑 `start-dev.ps1` |
| Windows 控制台中文乱码 | 代码页不是 UTF-8 | `chcp 65001`；`.ps1` 必须存成 UTF-8 **带 BOM** |
| Docker 起不来 `port is already allocated` | 15432 / 16379 被占 | 改 `POSTGRES_PORT` / `REDIS_PORT` 并同步 `.env` |

## 7. 未验证清单（写清楚，不装作验过）

- macOS 全路径（Homebrew PG16、`start-dev.sh` 端到端）。
- Linux 全路径（apt PG16、`start-dev.sh` 端到端）。
- Windows 原生 PostgreSQL 16（角色/库创建、与 WSL 5432 冲突处理）。
- Windows + Docker 中间件从零走通（只核对了 compose 端口、`.env` 字段与脚本解析逻辑）。
- `start-dev.sh` 只做了静态验证：`bash -n`、`--help`/未知参数退出码、`.env` 解析与端口探测函数手测。

**已验证**（2026-11-25）：`start-dev.ps1` 的中间件解析（`.env` 多端口 / CRLF / 缺键回退默认）、
Redis 不可达只警告不退出、PG 不可达退出、缺 `.venv` 给可读报错；`bash -n start-dev.sh`。
