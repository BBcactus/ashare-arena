# 门禁红了怎么读

## 通用顺序

1. **看第一条失败**，不是最后一条（后面常是连锁）。
2. **确认是不是你的改动**：`git diff --name-only <base>` 对一下失败用例的模块。
3. **本地复现**：`cd backend && <venv python> -m pytest <file>::<test> -q`。
4. **别改断言让它绿**。断言是契约，绿不了先证明契约错了。

## ruff

| 报错 | 修法 |
|---|---|
| `F401 imported but unused` | 删 import（别加 `# noqa`） |
| `E501 line too long` | 拆行 |
| `I001` 分组顺序 | `ruff check --fix` 自动排 |
| `B008` 函数默认值调用 | 改 `None` + 函数内赋值 |

## pytest

| 现象 | 先查 |
|---|---|
| `test_labels_inventory` / `test_audit_enums` 随机红 | **共享真库残留**：别的 worktree 写了 `self_check` 等脏行。`SELECT DISTINCT subject_type FROM audit_log` 查，删孤儿行 |
| 连接错误 `127.0.0.1:5432` | PG 没起（WSL `pg_ctlcluster 16 main start` 或 `cd docker && docker compose up -d`） |
| `ModuleNotFoundError` | 用错 Python；用 `backend/.venv` 的 |
| 空库跳过一堆用例 | 正常，看 `-rs` 的 skip 原因 |

## alembic

| 现象 | 原因 | 修法 |
|---|---|---|
| `Multiple head revisions` | 两个迁移都基于同一父 | 改其中一个的 `down_revision` 串成链 |
| `Can't locate revision` | `down_revision` 指向不存在 | 先 `alembic heads`，写死真实 revision |
| `upgrade head` 报约束不存在 | 迁移里 `check` 传了全名被命名约定补前缀 | 见 `docs/trading-engine.md` / item 185 事故；跑 `alembic_roundtrip_smoke` 才会暴露 |
| 离线 `--sql` 报 `result.all()` | 迁移 import 了应用代码 | 迁移里不许 import `app.*`（见 arena-backend） |

## 前端

| 现象 | 修法 |
|---|---|
| `tsc` 报 `TS2307 Cannot find module` | `npm ci` 没跑；或路径别名 `@/` 写错 |
| `lint-time-usage` 红 | 时间出口只许 `src/lib/time.ts`，别处不许 `new Date(...).toLocaleString` 之类 |
| `lint-ui-standards` 红 | 图标按钮缺 `aria-label` / 用裸 `<button>` 而非 shadcn |
| build 产物 >500kB 警告 | 不是失败；要消就 `manualChunks` |

## 文档

```bash
cd backend && <venv python> ../scripts/check_docs.py
```
- `frontmatter 缺 title/status` → 按 `docs/README.md` 的 frontmatter 规范补。
- `死链` → 指向的文档/锚点不存在，修链接或删。
- 必须 **0 error 0 warning** 才合并。

## 线上 500

1. 拿 `trace_id` 去 `docs/observability.md` 说的日志位置捞完整栈。
2. 本地 `smoke.py` 打同一个只读接口复现。
3. 只读接口都 200 但业务 500 → 看该域 `application/` 的用例，别从 `api/` 猜。
