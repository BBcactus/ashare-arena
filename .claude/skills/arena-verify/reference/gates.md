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
# CI 用 astral-sh/setup-uv@v8.3.2（不可变 release tag；v8 起不再有浮动 @v8 tag）钉 uv 0.13.13
uv lock --check                 # pyproject ↔ lock 一致（改了约束没重锁 → 红）
uv lock --refresh               # 重解析并还原规范 lock（校验 lock 自身内容：手改 URL/hash/版本会与 HEAD 不同）
git diff --exit-code -- uv.lock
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
| 2 | 环境问题（找不到 python / npm / uv，或当前 venv 与 `backend/uv.lock` 不一致） | 设置 `ARENA_PYTHON` / 准备 venv / `npm ci` / 安装 uv；venv 不一致时 `cd backend && uv sync --frozen` |

> `verify.sh` 会 `uv lock --check`，并用 `uv sync --frozen --dry-run` 校验**当前 venv**（worktree 时是
> 主 checkout 共享 `.venv`）与 `backend/uv.lock` 一致；漂移或缺 uv 直接 exit 2，避免旧 venv 假绿。
> lock 完整性（手改 URL/hash）由 CI 的 `uv lock --refresh && git diff --exit-code -- uv.lock` 兜底，本地
> `verify.sh` 不重写 lock。

## 单独跑某一条

```bash
cd backend
uv lock --check
uv lock --refresh && git diff --exit-code -- uv.lock
uv sync --frozen
D:/projects/ashare-arena/backend/.venv/Scripts/python.exe -m ruff check app tests
D:/projects/ashare-arena/backend/.venv/Scripts/python.exe -m ruff check scripts   # CI 不覆盖，本地验收也要 0
D:/projects/ashare-arena/backend/.venv/Scripts/python.exe -m scripts.check_listener_version_bump
D:/projects/ashare-arena/backend/.venv/Scripts/python.exe -m pytest tests -q -rs
D:/projects/ashare-arena/backend/.venv/Scripts/python.exe -m alembic heads
D:/projects/ashare-arena/backend/.venv/Scripts/python.exe ../scripts/check_docs.py
```
