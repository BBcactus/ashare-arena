# 本地启动与数据初始化的坑

> 唯一事实源：`docs/deploy-local.md`（五平台 + 坑表）、`docs/data-bootstrap.md`、
> `CLAUDE.md` §5。这里只保留「排查时最常撞到、且症状会误导人」的几条。

## 1. 进程与端口（Windows）

| 坑 | 症状 | 正确做法 |
|---|---|---|
| `Stop-Process -Id` 只杀父 | `netstat` 显示端口被一个**已死** PID 占着，新服务起不来 | `taskkill /F /T /PID <pid>`；或重跑 `start-dev.ps1` |
| `uvicorn --reload` | 改了 `app/` 后卡在 `Reloading...`，SSE 长连接让 worker 永不退出 | 用 `python run.py`（watchfiles 监督，kill 旧 worker 再拉起） |
| 起了两个后端 | 8700 被旧进程占，前端连到旧代码 | `netstat -ano \| findstr :8700`，按 PID `taskkill /F /T` |
| 5173 被占 | 前端换端口，但代理仍指 8700 | 关掉占用进程，别改代理端口 |

## 2. 数据初始化：五个静默失败

1. **`securities` 空表**
   - 现象：`bootstrap_history` 正常结束，`kline_daily` 仍是 0 行；
   - 原因：`collect_daily_kline` 股票池为空时只返回 gap，不报错；
   - 处理：先 `python -m scripts.sync_marketdata --what float-shares`。

2. **`--dry-run` 的「全市场规模估算」**
   - 现象：dry-run 打印约 5900 只代码，以为主数据已有；
   - 原因：读 `securities` 失败/空表时回退到估算（`backend/scripts/bootstrap_history.py:73`）；
   - 判据：输出里的 `codes_from` 必须是 `"securities"`（同文件 `:89,98`）。

3. **`index_kline` 没采**
   - 现象：任何按交易日的查询抛 `NoTradingDayError: 交易日历为空`；
   - 处理：`python -m scripts.sync_marketdata --what index`。

4. **`localhost` vs `127.0.0.1`**
   - 现象：`password authentication failed` 或 `Connection refused`，但账号密码没错；
   - 原因：`localhost` 可能解析到 IPv6 `::1`，WSL/Docker 的 PG 只监听 IPv4；
   - 处理：`.env` 里写 `127.0.0.1`。

5. **在仓库根跑 `alembic`**
   - 现象：`No such file or directory: alembic.ini`；
   - 处理：`cd backend` 再跑，或用 `python -m alembic -c backend/alembic.ini`。

## 3. 平台矩阵（照实引用）

| 平台 | 状态（`docs/deploy-local.md`） | 关键差异 |
|---|---|---|
| Windows + WSL2 PG16 | ✅ 已验证 | 主路径；`127.0.0.1:5432` |
| Windows 原生 PG16 | ⬜ 未验证 | PG 用 `services.msc` 起；无 WSL 网络转发 |
| Windows + Docker | ⬜ 未验证 | 宿主机 **15432**（PG）/ **16379**（Redis），`.env` 要同步 |
| macOS | ⬜ 未验证 | `start-dev.sh` 未实测 |
| Linux | ⬜ 未验证 | 同上 |

Redis 当前代码不连，可以不启（启动只有 WARNING）。

## 4. worktree 与主 checkout

- 主 checkout：`D:/projects/ashare-arena`（有 `backend/.venv`、`backend/.env`）；
- worktree（如 Orca 的 `.../anhinga`）：通常**没有**这两个，复用主 checkout 的；
- `doctor.py` 会说明 `.env` 来自哪里；`python` 用 `backend/.venv/Scripts/python.exe`；
- 不要在 worktree 里复制一份 `.env` 然后忘了它指向哪个库。

## 5. 启动器行为

`start-dev.ps1`：

1. 从 `backend/.env` 读 `DATABASE_URL` / `REDIS_URL`，检查中间件地址；
2. 清掉旧的 8700 进程树；
3. 起后端（`python run.py`）；
4. 前端 `node_modules` 缺失时自动 `npm install`，再 `npm run dev`。

跳过中间件检查：`.\start-dev.ps1 -SkipMiddlewareCheck`（只在你确定中间件已就绪时用）。
`./start-dev.sh` 同理，`--skip-middleware-check`，但**未实测**。
