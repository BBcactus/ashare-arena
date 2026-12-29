---
name: arena-onboard
description: 新会话/新同事问「这个项目怎么跑」「数据怎么初始化」「跑起来了但数据是空的」「端口/进程有问题」「这台机器到哪一步了」时使用。触发词：怎么跑、跑不起来、快速开始、初始化、数据是空的、securities 空、bootstrap、start-dev、venv、.env、8700、新人、onboard。
---

# arena-onboard

> 目标：让一个**完全不懂这个项目**的人（或下一个会话）在一屏内知道「现在在哪一步、
> 下一条命令是什么」。事实在 `README.md`、`docs/deploy-local.md`、`docs/data-bootstrap.md`，
> 这里只做路由与判据，不复制正文。

## 1. 什么时候用

- 第一次在本机跑起来；
- 服务起了但页面/接口没数据；
- 换了机器/worktree，不确定 `.env`、`.venv`、数据库在哪；
- 停服务、端口占用、重启后行为怪；
- 要给新同事一段「从零到能跑」的路径。

**不用于**：改采集器/数据源（`arena-data`）、改业务代码（`arena-backend`）、
提交与 PR（`arena-git`）。

## 2. 先体检，再动手

```bash
# 仓库根任意目录；会自动切到 backend/.venv 的解释器
python .claude/skills/arena-onboard/scripts/doctor.py
```

只读，不采集、不改库、不改 `.env`、不打印密码。输出每项 `OK/WARN/MISS/SKIP` + 下一步命令：

| doctor 说 | 你在哪一步 | 下一条命令 |
|---|---|---|
| Python < 3.12 | 环境没装对 | 装 Python 3.12+，重建 venv |
| `uv` MISS | 没装 uv 或不在 `>=0.13.13,<0.14`（按 lock 装依赖/校验 lock 需要 0.13.13+ 且 <0.14） | Windows：`winget install --id=astral-sh.uv -e`；macOS：`brew install uv`；Linux：`curl -LsSf https://astral.sh/uv/install.sh | sh`（装完重开终端，见 `docs/deploy-local.md`） |
| `backend/.venv` MISS | 依赖没装 | `cd backend && uv sync --frozen` |
| `backend/.env` MISS | 配置没有 | `cp backend/.env.example backend/.env`，填 `DATABASE_URL` |
| PostgreSQL 不可达 | 中间件没起 | WSL：`sudo service postgresql start`；Docker：`cd docker && docker compose up -d` |
| Alembic 版本 ≠ head | 迁移没跑 | `cd backend && python -m alembic upgrade head` |
| `index_kline` 空/MISS | 交易日历没采 | `python -m scripts.sync_marketdata --what index` |
| `securities` 空/MISS | 主数据没采 | `python -m scripts.sync_marketdata --what float-shares` |
| `kline_daily` 空/MISS | 历史没回补 | `python -m scripts.bootstrap_history --dry-run` 看 `codes_from`，再 `--years 3` |
| 全 OK | 可以起服务 | `.\start-dev.ps1`（Windows）或见 §4 |

退出码：0 = 无 MISS；1 = 有 MISS；2 = 脚本自身出错。`SKIP` 表示上游没通、这一项没查
（例如 PG 不可达时不查表和 Alembic），先把上游修好再跑一次。

## 3. 初始化五步（顺序不能换）

```bash
cd backend
python -m alembic upgrade head
python -m scripts.sync_marketdata --what index          # ① 交易日历
python -m scripts.sync_marketdata --what float-shares   # ② securities + 流通股本
python -m scripts.bootstrap_history --dry-run           # ③ 看 codes_from
python -m scripts.bootstrap_history --years 3           # ④ 回补（约 1–2 小时）
```

五个静默坑（都**不报错**，只是结果不对）：

1. **`securities` 空表**：`collect_daily_kline` 拿不到 active 代码，直接返回一条 gap
   （`backend/app/marketdata/application/collect_daily_kline.py:150`），于是「回补成功」但一行没写。
2. **`--dry-run` 的假象**：空表时它打印的是全市场**估算值**（约 5900 只），看起来有代码。
   判据是 `codes_from`：`"securities"` 才是主数据已落库（`backend/scripts/bootstrap_history.py:89`）。
3. **`index_kline` 没采**：`TradingCalendar` 抛 `NoTradingDayError: 交易日历为空`。
4. **连接串写 `localhost`**：可能解析到 IPv6 `::1`，PG 只监听 IPv4 → 连接被拒。写 `127.0.0.1`。
5. **在仓库根跑 `alembic`**：找不到 `alembic.ini`，必须 `cd backend`。

完整说明与验证 SQL：`docs/data-bootstrap.md`、`reference/pitfalls.md` §2。

## 4. 起服务

```powershell
# Windows：一键起前后端（先清 8700 旧进程树，再解析 backend/.env 的中间件地址）
.\start-dev.ps1
```

```bash
# macOS / Linux：脚本存在但**未实测**（docs/deploy-local.md 标注）
./start-dev.sh
```

分开起：

```bash
cd backend && source .venv/bin/activate && python run.py     # Windows: .\.venv\Scripts\activate
cd frontend && npm run dev                                    # 代理 /api → 8700
```

- 后端固定 **8700**，不要再起别的端口；
- `run.py` 用 watchfiles 盯 `app/`，**不要**改成 `uvicorn --reload`（Windows 上 SSE 长连接会卡在
  「Reloading...」，新 worker 永不启动）；
- 前端 5173，依赖缺失时 `start-dev` 会自动 `npm install`；
- 验证：`curl http://127.0.0.1:8700/health`，前端 `http://127.0.0.1:5173`。

## 5. 停服务（Windows 特有）

**不要** `Stop-Process -Id`：reloader + worker 两个进程，只杀父会留下孤儿继续占 8700，
而 netstat 显示的是已死的父 PID（「幽灵进程」）。用：

```powershell
taskkill /F /T /PID <pid>
```

或直接再跑一次 `.\start-dev.ps1`（会先清旧进程树）。

## 6. 平台支持（照实引用，别替它背书）

| 平台 | 状态 | 备注 |
|---|---|---|
| Windows + WSL2（PG16） | ✅ 已验证 | 主路径，`docs/deploy-local.md` |
| Windows 原生 PG16 | ⬜ 未验证 | 步骤同 WSL，PG 服务用 `services.msc` |
| Windows + Docker | ⬜ 未验证 | 宿主机端口 **15432/16379**，要同步 `.env` |
| macOS | ⬜ 未验证 | `start-dev.sh` 未实测 |
| Linux | ⬜ 未验证 | 同上 |

Redis 是目标态依赖，**当前代码不连**，可以不启（启动日志只有 WARNING）。
细节与坑表：`docs/deploy-local.md` §6，别在这里复述第二份。

## 7. 常见症状

| 症状 | 先查 | 处理 |
|---|---|---|
| `ModuleNotFoundError` | 用错解释器 | 激活 `backend/.venv` 或直接 `.venv/Scripts/python.exe` |
| `NoTradingDayError` | `index_kline` 空 | `--what index` |
| 接口 200 但 `[]`/0 | 返回体有没有 `gap` | 看 `arena-data` 的 `reference/gaps.md` |
| `password authentication failed` | `.env` 账号/库名 | 用 `psql` 手工验一次 |
| 起了但前端 502 | 后端没起/端口不符 | `curl 127.0.0.1:8700/health`，查 8700 占用 |
| 改了代码不重启 | 不在 `backend/` 下跑 `run.py` | watchfiles 只盯 `app/` |
| 中文日志乱码 | Windows 代码页 | `chcp 65001`；`.ps1` 存 UTF-8 BOM |

## 8. 自检（交付/交接前）

- [ ] `doctor.py` 退出 0，或每个 MISS 都有明确下一步；
- [ ] `curl /health` 通过，前端能打开；
- [ ] `securities`、`index_kline` 非空，`kline_daily` 最近交易日在 10 天内；
- [ ] 停服务用 `taskkill /F /T`，`netstat -ano | findstr :8700` 为空；
- [ ] 没把 `.env`、数据库密码、token 写进文档或提交。
