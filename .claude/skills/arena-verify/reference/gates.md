# 门禁矩阵（逐字对齐 CI）

> 来源：`.github/workflows/ci.yml`（job `backend` / `frontend`）+ `scripts/check_docs.py` +
> `scripts/check_holidays.py`。**改 CI 就改这里**，别让两边漂移。

## 选哪些

`verify.sh` 用 `git diff --name-only <base>` + 未跟踪文件判断：

| 命中路径 | 跑 |
|---|---|
| `backend/app/` `backend/tests/` `backend/pyproject.toml` `backend/uv.lock` `backend/.python-version` `backend/alembic.ini` | 后端（ruff + pytest） |
| `backend/alembic/` | 后端 + 迁移（upgrade head + 单头 + roundtrip） |
| `frontend/` | 前端（tsc + lint + build） |
| `docs/` `*.md` | 文档（check_docs + check_holidays） |

不带参数 = 只跑改动对应的；`--all` = 全跑。

## 后端 job（working-directory: backend）

```bash
uv lock --check                 # lock 与 pyproject 一致（CI 钉死 uv 0.13.13）
uv sync --frozen                # 按 uv.lock 装齐运行期 + dev 组（生成 backend/.venv）
# CI 随后把 backend/.venv/bin 加进 PATH；本地等价于激活 .venv
ruff check app tests            # 先跑 lint，失败最快
python -m scripts.check_listener_version_bump --base origin/develop  # 改了 listener 包必须 bump（含注释与资源）
alembic upgrade head
heads=$(alembic heads | wc -l); test "$heads" -eq 1   # 单头断言
python -m scripts.alembic_roundtrip_smoke            # 迁移降级冒烟（全链往返）
pytest tests -q -rs             # -rs 打印 skip 原因，别静默摘掉用例
python ../scripts/check_docs.py     # 0 error 0 warning 才合并
python ../scripts/check_holidays.py # 休市表：年份覆盖 / 格式 / 预估年份
```

> listener 版本门禁在 CI 里 PR 用 `origin/<base_ref>`、push 用 `github.event.before`，因此
> checkout 开了 `fetch-depth: 0`；本地 `verify.sh` 用 `$BASE_REF`，pre-commit 用 `--staged`。

## 前端 job（working-directory: frontend）

```bash
npm ci
npx tsc -b --noEmit
npm run lint      # lint-time-usage.mjs + lint-ui-standards.mjs
npm run build     # tsc -b && vite build
```

## 退出码

| 码 | 含义 | 动作 |
|---|---|---|
| 0 | 全绿 | 可以开 PR |
| 1 | 有门禁红 | 按上一步输出修 |
| 2 | 环境问题（找不到 python / npm） | 设置 `ARENA_PYTHON` 或准备 venv / `npm ci` |

## 单独跑某一条

```bash
cd backend
uv lock --check
uv sync --frozen
D:/projects/ashare-arena/backend/.venv/Scripts/python.exe -m ruff check app tests
D:/projects/ashare-arena/backend/.venv/Scripts/python.exe -m ruff check scripts   # CI 不覆盖，本地验收也要 0
D:/projects/ashare-arena/backend/.venv/Scripts/python.exe -m scripts.check_listener_version_bump
D:/projects/ashare-arena/backend/.venv/Scripts/python.exe -m pytest tests -q -rs
D:/projects/ashare-arena/backend/.venv/Scripts/python.exe -m alembic heads
D:/projects/ashare-arena/backend/.venv/Scripts/python.exe ../scripts/check_docs.py
```
