---
title: S4b 群聊 digest 产品化 · 验证记录
aliases: [S4b 验证, 群聊 digest 产品化]
status: living
updated: 2026-11-24
tags: [doc/verification, domain/agent]
code_anchor: [backend/app/agent/application/rooms.py, frontend/src/components/chat/room-view.tsx]
---

# S4b 群聊 digest 产品化 · 验证记录

> 范围：item 111 切片 4 后半（房间设置 UI / 多档摘要 / 聚合与跳过可见）。
> 环境：worktree `digestb111`，真库 PostgreSQL，后端 8700，前端 5173。盘中已过，可重启。
> 证据：截图在 `docs/verification/s4b-*.png`；种子数据在真库（用户 `s4bdemo203453` / agent「阿验」/ room 21）。

## 1. 档位怎么从房间配置流到 digest 窗口

| 层 | 事实 |
|---|---|
| 存储 | `chat_room.digest_window_seconds int not null default 600`，约束只允许 `600 / 3600`（迁移 `20261229_room_digest_window`，`down_revision=20261228_room_reply_mode`） |
| 领域 | `ChatRoom.digest_window_seconds`；`to_payload()` 额外派生 `digest_tier`（`digest:10m` / `digest:1h`，mention 下为 `null`） |
| 设置 | `PATCH /api/v1/rooms/{id}/reply_mode` body `{reply_mode, digest_window_seconds?}`；`SetRoomReplyMode` 校验 `mode ∈ REPLY_MODES`、档位 `∈ DIGEST_WINDOW_CHOICES`，写库并返回 `previous`；路由写 `audit_log(action=room.reply_mode, actor_type=owner)` |
| 生效 | `SendRoomMessage` 每条消息重新读 `room`，把 `room.digest_window_seconds` 传给 `_publish_digest`；没有进程内缓存，所以切换后下一条消息立刻用新窗口 |
| 桶化 | `window = digest_window(now, window_seconds)`；`recent_targets(since=now-window_seconds)` 同源；`dedupe_key=room-digest:{room}:{agent}:{window}`，三处用同一个档位值 |
| 投递 | 事件 payload 多 `window_seconds`；真投递后落一条 `sender=system` 活动行 `meta.kind=room.digest`（`agent_ids` + 被聚合消息 id + 窗口，不复制正文） |
| 跳过 | `AppendRoomNoop` 落 `meta.kind=room.noop` 活动行（`content="已跳过"`，meta 带 agent/reason/window），仍零事件；同档位桶幂等 |
| 读侧 | `_unread_counts` / `_last_messages` / `recent_messages` 过滤活动行（不计未读、不覆盖会话摘要、不进 agent 上下文）；`list_messages` 不过滤，UI 才能看到 |

## 2. 改动文件

- 后端：`backend/app/agent/domain/models.py`、`domain/ports.py`、`application/rooms.py`、`api/rooms_routes.py`、`infrastructure/models.py`、`infrastructure/room_repository.py`、`alembic/versions/20261229_room_digest_window.py`、`shared/audit/actions.py`
- 测试：`backend/tests/test_room_digest.py`、`test_rooms.py`、`test_migrations.py`
- 前端：`frontend/src/lib/room-types.ts`、`room-queries.ts`、`labels.ts`（补 `room` 事件主体）、`components/chat/room-view.tsx`、`room-thread.tsx`、`lib/conversation-types.test.ts`
- 文档：`docs/chat-ui.md`、`docs/changelog.md`

## 3. 真机验证

| 截图 | 看什么 |
|---|---|
| `docs/verification/s4b-1-room-digest.png` | 群头「1 个 agent · 2 人」+「免 @ · 10 分钟」；消息流底部「已聚合 4 条 · 1 个 agent 已收到」与「阿验 已跳过 · 这轮没有需要补充的判断」 |
| `docs/verification/s4b-2-digest-expanded.png` | 展开聚合行：序号 1–4 + 作者 + 秒级时间，点击可跳回原消息；正文仍在原处 |
| `docs/verification/s4b-3-room-settings.png` | 群管理 Dialog：「免 @ 摘要」Switch 开、10 分钟选中、1 小时可选 |
| `docs/verification/s4b-4-tier-1h.png` | 点「1 小时」后，群头即时变「免 @ · 1 小时」（未刷新、未重启） |
| `docs/verification/s4b-5-mobile.png` | 390×844：无横向溢出，群头不挤 |
| `docs/verification/s4b-6-mobile-settings.png` | 手机宽度下的群管理 Dialog |

真机脚本用 Playwright + 本机 Edge（无头）注入登录态；桌面 1440×900，移动 390×844。`horizontal_overflow=false`。唯一 console error 是 favicon 404，与功能无关。

真库侧核对：`audit_log` 有两条 `actor_type=owner, action=room.reply_mode, result=success`，detail 记录 `mention→digest(600)` 与 `digest 600→3600`；`chat_room.id=21` 当前 `reply_mode=digest, digest_window_seconds=3600`。

## 4. 门禁原始输出

### 4.1 后端 ruff

```text
$ cd backend && .venv/Scripts/python.exe -m ruff check app tests
All checks passed!
```

### 4.2 后端 pytest（真库）

```text
$ cd backend && .venv/Scripts/python.exe -m pytest -q
2595 passed, 3 skipped, 15 warnings in 61.29s (0:01:01)
```

### 4.3 Alembic 单头 + 往返

```text
$ .venv/Scripts/python.exe -m alembic heads
20261229_room_digest_window (head)

$ .venv/Scripts/python.exe -m alembic downgrade -1
INFO  [alembic.runtime.migration] Running downgrade 20261229_room_digest_window -> 20261228_room_reply_mode, room_digest_window: 群聊 digest 多档窗口（item 111 / S4b）

$ .venv/Scripts/python.exe -m alembic current
20261228_room_reply_mode

$ .venv/Scripts/python.exe -m alembic upgrade head
INFO  [alembic.runtime.migration] Running upgrade 20261228_room_reply_mode -> 20261229_room_digest_window, room_digest_window: 群聊 digest 多档窗口（item 111 / S4b）

$ .venv/Scripts/python.exe -m alembic current
20261229_room_digest_window (head)
```

### 4.4 文档漂移

```text
$ python scripts/check_docs.py
0 error(s), 0 warning(s)
```

### 4.5 前端

```text
$ cd frontend && npm run typecheck
> tsc -b

$ npm test
ℹ tests 67
ℹ pass 67
ℹ fail 0
ℹ cancelled 0
ℹ skipped 0
ℹ todo 0

$ npm run lint
时间出口 lint：0 处违规 （口径 docs/standards/time.md §4.2；时间出口是 src/lib/time.ts，别处不许另算时区）
UI 标准 lint：46 个图标按钮 / 0 处违规 （口径 docs/standards/ui-components.md §6.3 §7）

$ npm run build
✓ built in 8.42s
(!) Some chunks are larger than 500 kB after minification. …
dist/assets/index-D3H3lIUK.js  2,359.75 kB │ gzip: 727.31 kB
```

## 5. 取舍与剩余风险

- **两档写死**：档位同时出现在迁移 check、`DIGEST_WINDOW_CHOICES`、前端 `DIGEST_TIERS` 三处；新增第三档要一起改。当前产品只要两档，没有做动态配置表。
- **活动行是 system 消息**：旧客户端会当普通系统气泡渲染（digest 行显示「已聚合 N 条 · M 个 agent」，noop 行显示「已跳过」），不会崩；但没有新 UI 的客户端看不到被聚合消息列表。
- **同一秒连发**：聚合列表用「序号 + 作者 + 秒级时间」区分；同一秒内仍要靠点击跳转确认是哪条（正文不能被复制到活动行）。
- **活动行与用户消息同表**：依赖 `meta.kind` 过滤，任何新查询若忘了过滤会把活动行算进未读/摘要；已在仓储三处集中用 `_not_activity()`，但 FakeRoomRepo 需同步维护。
- **审计每次都写**：切换 Switch / 点当前已选档位都会写一条 `room.reply_mode`（值为未变）；没有做「值相同不写」的短路，保留完整操作痕迹。
- **手动种子数据留在真库**：`s4bdemo203453` / room 21 及活动行仍在，便于复查；不属于代码迁移，清理需手工删。
