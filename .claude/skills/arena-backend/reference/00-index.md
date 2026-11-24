# arena-backend · 参考索引

> 分层 / 迁移 / 数据口径的正文在 `backend/CLAUDE.md` 与 `docs/`，本目录只写**怎么判、怎么查**。
> 冲突时以 `docs/architecture.md` + `docs/standards/` 为准。

| 我现在要做 | 先读 | 再读 |
|---|---|---|
| 判断某段逻辑该放哪层 | `backend/CLAUDE.md` §1–§3 | [layering](layering.md) |
| 跨域读 / 跨域写 | `docs/architecture.md` 领域边界 | [layering](layering.md) |
| 新增数据源 / 适配器 | `docs/data-source-adapter.md` 二「六步接入」 | [adapters](adapters.md) |
| 写 / 改迁移 | `CONTRIBUTING.md`「门禁」 | [migration](migration.md) |
| 时间 / ratio / 双时间戳 | `docs/standards/time.md`、`docs/standards/api-contract.md` §5 | [data-conventions](data-conventions.md) |
| 加 MCP 工具 | `docs/tool-descriptions.md`（七段模板） | [mcp-tool](mcp-tool.md) |
| 改事件 | `docs/event-catalog.md` | `shared/events` |

## 一句话判据

- **domain 零框架**：出现 `fastapi` / `sqlalchemy` / `asyncpg` / `httpx` / `redis` 就是错。
- **application 不摸别的域的 infrastructure**：只读用 `table()` 投影，写只发事件。
- **api 不写业务判断**：只做入参校验 + 调用例 + 返回。
- **迁移单头、只加不改、不 import `app.*`**。
- **ratio 0.2 = 20%，缺数据写 gap。**
