# arena-data · 参考索引

> 「我现在该读哪份」的映射。能跳 `docs/` 的不复制正文；只有 `docs/` 没写、或需要
> 「怎么判断/什么时候停」的动作层，才放本目录。

| 我现在要… | 先读 | 再读（唯一事实源） |
|---|---|---|
| 判断 0 / 空数组 / gap | `gaps.md` | `docs/data-bootstrap.md` §5、`docs/data-source-adapter.md` |
| 改单位、怀疑差 100 倍 | `units.md` | `docs/standards/api-contract.md` §5、`docs/data-model.md` |
| 补历史、初始化、空表 | `collection.md` §1-2 | `docs/data-bootstrap.md`、`docs/deploy-local.md` §4 |
| 交易日历 / 「昨天」 | `calendar.md` | `docs/time-semantics.md`、`docs/collection-schedule.md` |
| 加/换数据源 | `collection.md` §4 | `docs/data-source-port.md`、`docs/data-source-adapter.md` |
| 采集何时跑、锁与租约 | `collection.md` §3 | `docs/collection-schedule.md` |
| 数据表字段/关系 | — | `docs/data-model.md` |
| 全部端点与坑 | — | `docs/data-source-inventory.md` |
| 前端字段语义 | — | `docs/standards/README.md` |

## 一句话判据

- **拿不到 ≠ 0**：拿不到写 `gap`，0 只表示「确实观测到 0」。
- **ratio 是唯一单位**：`0.2` = 20%；`*_pct` 存 ratio。
- **今天走日历，不走向量**：`is_trading_day()` / `holidays.json`，不用「已有日线」倒推。
- **初始化顺序不能换**：index → float-shares → dry-run → 回补。
