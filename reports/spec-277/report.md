# spec 277：事件类型分类与 header 指数滚动

完成于当前工作树 `C:/Users/Administrator/orca/workspaces/ashare-arena/cowfish`，分支 `BBcactus/feature-277-event-type`。仅前端改动，没有迁移，没有后端改动，没有新增依赖；提交不 push、不开 PR。

## 数据契约核查

`backend/app/agent/application/activity.py` 中 `event_item`、`_wake_item` 以及 `_collect_activity` 的笔记/计划/议程条目均已包含 `event_type`；后三种无源事件的条目为 null。GetActivity 直接返回这些 dict，没有单独的 to_dict 序列化层。

详情动态实际使用 `/my/agents/{id}/actions` 加 `/notes`，并非直接使用 `/activity`。行动 run 的事件类型由 `history.py:run_item` 现成提供，前端 AgentActionItem 继承 AgentHistoryItem，所以无需后端补字段。

## 实现及文件

- `frontend/src/lib/agent-tabs.ts`：全部 + 人工指令 `human.directive` / 行情 `market.*` / 交易 `trading.*` / 节律 `schedule.*` / Agent 自身 `agent.*` / 风控 `risk.*` / 比赛 `contest.*` / 系统 `system.*`。名称和前缀依据 docs/event-catalog.md；没有使用示例中的非目录前缀 competition。旧 notes tab 和 notes/actions/scheduled/error filter 安全归并到 all，保留列表/月历。
- `frontend/src/lib/agent-dynamic.ts`：本地按 event_type 精确或点分隔前缀匹配；不再依赖 category、outcome、outputs 或 severity。没有源事件的独立笔记和 null/未知类型保留在全部。
- `frontend/src/lib/agent-tabs.test.ts`、`frontend/src/lib/agent-dynamic.test.ts`：替换旧行为断言，覆盖新类型、精确匹配边界、前缀边界、null、独立笔记、旧书签回退。
- `frontend/src/components/layout/index-ticker.tsx`、新增 `index-ticker-content.tsx`：将可测的指数带渲染抽出；两组相同宽度且包含尾间距的内容连续排列，副本 aria-hidden 且 tabIndex=-1。
- `frontend/src/index.css`：36 秒线性无缝循环、hover/focus 暂停、prefers-reduced-motion 静态可横向查看、小屏停滚。
- `frontend/src/components/layout/app-layout.tsx`：右侧控件 shrink-0，指数区 min-w-0 flex-1 overflow-hidden，保留 sticky 和移动端 header。
- 新增 `frontend/src/components/layout/index-ticker.test.ts`：实际 SSR 渲染指数、数值、副本和空数据的冒烟测试；使用既有 TypeScript 编译 JSX，不引入测试依赖。

## 门禁与原始输出

最终退出码：[exit-codes.txt](exit-codes.txt)。原始输出分别保存在：

- `npm run typecheck`：exit 0，0 errors，[typecheck.txt](typecheck.txt)。
- `npm test`：exit 0，212 passed / 0 failed，包含指数渲染冒烟测试，[test.txt](test.txt)。
- `npm run lint`：exit 0，时间检查通过，UI 标准存量 15 / 新增 0，[lint.txt](lint.txt)。
- 额外 `npm run lint:card-spacing`：exit 1，唯一违规是未改动的 `src/pages/admin/AdminAgentToolsTab.tsx:168` 的 `CardContent className="space-y-2 pt-3"`，已核对 HEAD 同样存在；本任务改动无新增违规，[lint-card-spacing.txt](lint-card-spacing.txt)。
- `git diff --check`：通过。

环境说明：主 checkout 的 node_modules 缺少 .bin 及 @alloc/quick-lru，首次 dev 无法启动。最初通过 junction 复用主 checkout 进行门禁，之后 npm install --ignore-scripts --no-package-lock 在本工作树建立完整本地依赖（298 包），未改 package.json/lock；最终三项主门禁在完整依赖下重新通过。[deps-repair.txt](deps-repair.txt)。5174 已被占用，视觉服务最终运行于 5277，执行命令为 npm --prefix frontend run dev -- --port 5277。

## 视觉自检与截图

真实登录凭证不可用，动态记录使用浏览器内 fetch fixture，页面明确标注“测试数据”，没有服务端写入。可复现脚本：[visual-fixture.js](visual-fixture.js)。指数首屏来自本地后端已有公开缓存，后续 fixture 的指数也是演示数据，不用于验证行情正确性。

- `/me/agents/3?tab=dynamic`：全部显示 3 条测试记录，新分类及列表/月历按钮完整显示。系统真实 prefers-reduced-motion=true，动画为 none，副本隐藏，静态可横向查看。

![动态新分类及真实减少动效模式](dynamic-reduced-motion.png)

- 点击行情事件后 URL 为 `/me/agents/3?tab=dynamic&filter=market.*`，只保留“涨停”一条记录。
- 为观察循环动画，浏览器内临时仅移除 reduced-motion 媒体条件（源代码保持原样），使用真实 CSS animation 的 0ms 和 12000ms 两帧；位移从 0 到 matrix(1,0,0,1,-234.63,0)，显示到后面的沪深300。指数带 right=764，右侧控件 left=776，没有重叠；overflow-x=hidden。悬停可见创业板指数后 computed animationPlayState=paused。

![header 循环起点与行情事件筛选](header-before.png)

![header 循环 12 秒位置](header-after.png)

- 390px 移动端：桌面 header display=none，document scrollWidth=390，无横向溢出；分类自然换行。

![移动端动态分类](mobile.png)

## 剩余风险

额外 card-spacing 全库门禁有上述一条存量违规，未扩大本次修改范围。视觉自检使用测试身份与记录，尚未验证 owner 真实登录态数据；筛选仅作用于现有动态 hook 最近 200 条行动及 200 条笔记，保留原有截断提示和月历路径。无源事件条目与未列出的 budget/room 类型仍可在“全部”查看。
