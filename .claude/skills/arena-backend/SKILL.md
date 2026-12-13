---
name: arena-backend
description: 在 ashare-arena 改后端时使用：domain/application/infrastructure/api 任一层、数据源适配器、REST 路由、MCP 工具、Alembic 迁移。触发词：后端、domain、application、adapter、port、repository、迁移、alembic、migration、REST、MCP、事件。
---

# 后端开发

## 什么时候用

- 加 / 改实体、用例、仓储、适配器
- 加 / 改 REST 路由、MCP 工具
- 写 Alembic 迁移
- 不确定某段逻辑该放哪一层
- 跨域读写（最易违规）

## 必读顺序

1. `backend/CLAUDE.md`（四层 + 技术栈；§8 是新增功能的标准流程）
2. `docs/architecture.md`（9 领域边界）
3. `docs/data-source-adapter.md` 的「六步接入」（新增数据源）
4. `docs/glossary.md`（术语）
5. 细节见 `reference/00-index.md`

## 分层铁律

```
api → application → domain ← infrastructure
```

| 层 | 能 | 不能 |
|---|---|---|
| `domain` | 纯 Python、实体、值对象、port 协议 | **任何框架**（fastapi / sqlalchemy / asyncpg / httpx / redis） |
| `application` | 编排用例、调本域 port、调 `shared` | **import 别的域的 `infrastructure`** |
| `infrastructure` | 实现 domain 的 port、访问 DB / 外部 API | 实现业务规则（那属于 domain） |
| `api` | 入参校验、调 application、返回 | **写业务判断**、直接摸 DB |

- 跨域**只读**：用 `table()` + 列投影，**不 import 对方 ORM 模型**。
- 跨域**写**：只发事件（`shared/events`），不直接调对方用例。
- 新增功能照 `backend/CLAUDE.md` §8 的 7 步（定领域 → domain → application → infrastructure → api → 迁移 → 门禁），
  新增数据源照 `docs/data-source-adapter.md` 二「六步接入」，**不复制正文**。

## 迁移约定

1. **先 `alembic heads` 拿到当前 head**，`alembic revision` 时把 `down_revision` 写死成它，
   不要靠 autogenerate 猜（worktree 并行时头会变）。
2. **历史只加不改**：已合并的迁移一个字都不许动。
3. **迁移里不许 import 应用代码**（`app.*`）。原因：`alembic upgrade head --sql` 离线模式要
   在无 DB 下 import 迁移，import 应用代码会拉 `result.all()` 直接炸。回填用纯 SQL，
   或把纯函数**复制进迁移文件**（见 `docs/changelog.md` 20261120 事故）。
4. **必须单头**。多头上线 `alembic upgrade head` 直接报错。
5. **revision id ≤32 字符**：`alembic_version.version_num` 是 `varchar(32)`，超长要到
   `alembic upgrade head` 写版本号时才炸 `StringDataRightTruncation`（20261286、20261287
   各踩一次，如 `20261287_auction_pending_terminal` 33 字符）。文件名可长，`revision` 要短。
6. 改迁移后跑 `alembic upgrade head` + `python -m scripts.alembic_roundtrip_smoke`（降级腿）。

## 数据/时间口径

- 时间：`app/shared/kernel/time.py` 的 `to_beijing_iso` / `now_utc` / `now_cn`；不散写时区。
- 双时间戳：`as_of`（数据本身的时点）+ `ingested_at`（采集时刻），见 `docs/time-semantics.md`。
- ratio 单位：**0.2 = 20%**（`Numeric(7,4)`），前端用 `formatRatioPct`；
  列名带 `_pct` 也可能存 ratio，见 `docs/standards/api-contract.md` §5。
- 缺数据写 `gap`，**不当 0**。

## 门禁

```bash
python .claude/skills/arena-backend/scripts/check-layering.py     # 分层边界
python .claude/skills/arena-backend/scripts/check-migration.py   # 迁移契约
(cd backend && python -m pytest tests/test_layering_application_imports.py -q)  # 分层的 pytest 守卫
bash .claude/skills/arena-verify/scripts/verify.sh               # 全量门禁
```

两个 `check-*.py` 用 `scripts/baseline.txt` 白名单放行历史存量（分层 4 条 + 迁移 1 条），
只对**新增**违规退出 1。**不许为了让脚本变绿改业务代码**，也**不许靠加白名单变绿**——
`tests/test_layering_application_imports.py` 会把两份清单不一致的写法判红。

## 常见错误

- 在 `domain` 里 import `sqlalchemy`（哪怕只是 `Column` 类型）→ 分层红。
- `application` 图省事 import 别的域的 `infrastructure.models` → 分层红（存量为 4 处，别加第 5 处）。
- 跨域直接改对方的表 / 调对方 repository 写 → 该发事件。
- `api` 里写 `if 涨跌幅 > ...` 这种业务判断 → 挪进 `application` / `domain`。
- 迁移里 import `app.*` → `alembic --sql` 炸；回填用纯 SQL。
- 迁移用 autogenerate 的 `down_revision` 不核对 head → 多头。

## 自检

- [ ] `check-layering.py` 无新增违规（`tests/test_layering_application_imports.py` 同判）
- [ ] `check-migration.py` 无新增违规，`alembic heads` 单头
- [ ] 新数据源走了「六步接入」，有 conformance 测试
- [ ] 新 MCP 工具返回 `{fact, gap, evidence, as_of}`
- [ ] 双时间戳 / ratio / `gap` 口径没破
- [ ] `verify.sh` 全绿
