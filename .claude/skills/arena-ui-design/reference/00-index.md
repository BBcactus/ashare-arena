# arena-ui-design · 任务索引

路径相对仓库根目录。设计标准的事实来源是 docs 与 `frontend/CLAUDE.md`，本文件只做路由。

| 我现在要… | 先读 | 再读 |
|---|---|---|
| 新建一个页面 | `frontend/CLAUDE.md` §5（5 栏结构） | `docs/frontend-pages.md` §三 组件树 |
| 判断某段文案该不该留 | `frontend/CLAUDE.md` §0（禁止清单） | `docs/standards/ui-components.md` §4.4 |
| 写空态 / 错误态 / 加载态 | `docs/standards/ui-components.md` §4 | `frontend/src/components/market/data-state.tsx` |
| 加危险操作确认 | `docs/standards/ui-components.md` §5 | 相邻 Dialog 实现 |
| 改按钮文案 | `frontend/CLAUDE.md` §0.2 | `docs/standards/ui-components.md` §3 §6.3 |
| 移动端适配 | `docs/frontend-pages.md` §二 | `frontend/CLAUDE.md` §5 |
| 想知道还有哪些没标准 | `docs/plan/frontend-issues.md` §2（**draft 草案**） | 本 skill SKILL.md 的对照表 |
| 页面交付前自查 | `reference/page-checklist.md` | `docs/standards/frontend-integration-checklist.md` |

## 一句话判据

- 文案：删掉后用户会不会做错？不会就删。
- 空态：一句话 + 一个按钮；超过 16 字基本是说明书。
- 层级：一屏一个主任务，一个主按钮。
- 移动端：375px 不横向滚动是底线。
- 组件：`components/ui` 有就用；空/错/加载用三件套。
- 确认：只有危险/不可逆才弹，弹了要写后果。
