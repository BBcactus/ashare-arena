# arena-frontend · 任务索引

按「我现在要做什么」查，不要从头读。所有路径都相对仓库根目录，事实来源是 docs，本文件只做路由。

| 我现在要… | 先读 | 再读 |
|---|---|---|
| 新增/修改一个 `/api` 调用 | `docs/standards/api-contract.md` §2（参数名） | §4 序列化、`lib/queries.ts` 相邻 hook |
| 加分页 / 改页大小 | `docs/standards/api-contract.md` §2.2 | `backend/app/shared/kernel/pagination.py` 的 `resolve_page_window` / `page_fact` |
| 展示金额、数量、比例 | `docs/standards/api-contract.md` §5 §6 | `frontend/src/lib/format.ts` |
| 展示日期/时间 | `docs/standards/time.md` §4–§5 | `frontend/src/lib/time.ts` |
| 展示状态/枚举 | `docs/standards/labels.md` §3 §5 | `frontend/src/lib/labels.ts` 的 `labelOf` |
| 新建组件或改表格/空态/弹窗 | `docs/standards/ui-components.md` §1 §4 §5 §6 | `frontend/src/components/market/data-state.tsx`、`components/ui/` |
| 新页面 / 改布局 | `docs/frontend-pages.md` §二–§四 | `frontend/CLAUDE.md` §5 §6 |
| 表单校验与提交按钮 | `docs/standards/ui-components.md` §8 §6.3 | 相邻 Dialog 实现 |
| 提 PR 前自查 | `docs/standards/frontend-integration-checklist.md` | `reference/gates.md` |
| 页面文案/空态怎么写 | `frontend/CLAUDE.md` §0 | `docs/standards/ui-components.md` §4.4 |
| 移动端破版 | `docs/frontend-pages.md` §二 | `frontend/CLAUDE.md` §5 |

## 一句话判据

- 参数名：后端签名里没有的名字，FastAPI 不会报错，只会忽略。
- 数值：`Numeric` 序列化成 TS `string`；参与计算前先 `Number()`，展示前先格式化。
- 比例：后端 ratio 是 0.2 表示 20%；字段名带 `_pct` 的已经是百分数。
- 时间：只在 `lib/time.ts` 里格式化，组件里不碰 `Date` 的本地化方法。
- 标签：wire 上是 code，屏幕上是 `labelOf(code)`。
- 分页：`page/page_size`；`truncated` 决定还有没有下一页。
- 空态：一句话 + 一个动作；不要解释产品怎么用。
