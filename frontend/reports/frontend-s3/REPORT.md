# Frontend S3：统一卡片与间距（P0-3）

基线：从 `origin/develop` 的 `ff70fed` 新建 `feat/frontend-s3-card-spacing`；只修改 frontend/，不修改业务请求、数据处理、事件处理和权限逻辑，不新增依赖。审计文档不在该基线中，本报告按任务所附审计结论实施；未修改 docs/。

## 实现取舍

选择收编 DashboardCard 到 `src/components/ui/card.tsx`。已有大量页面依赖基础 Card，让通用 UI 组件承载唯一的间距定义，比向后台、登录、聊天等页面推广 market 命名更合适。`market/dashboard-card.tsx` 已删除，MarketPage 和原 10 个行情卡片已全部迁移，没有兼容包装或第二套实现。

Card 新增可选 size（默认 auto），静态保留 sm/md/lg/xl 在 900px 及以上的 220/300/360/560px 高度和 overflow-hidden；小屏自然高度。原 DashboardCardBody 的滚动能力进入 CardContent：scroll=true 内部纵向滚动，scroll=false 自然展开，未指定时作为普通内容区。

## 三种合法头部

| 写法 | 使用场景 | 固定规则 |
| --- | --- | --- |
| `<CardHeader><CardTitle>…</CardTitle></CardHeader>` | 纯标题 | 纵向，gap-0 |
| `<CardHeaderRow><CardTitle>…</CardTitle><动作>…</动作></CardHeaderRow>` | 标题与右侧动作/状态 | 横向、居中、两端对齐、gap-2，窄屏允许换行 |
| `<CardHeader variant="description"><CardTitle>…</CardTitle><CardDescription>…</CardDescription></CardHeader>` | 标题与说明两行 | 纵向，gap-1（4px） |

三种都固定 `shrink-0 px-4 pb-2 pt-4`。调用方不再传头部 className；有复杂筛选器时，布局放在内部元素上。标题带说明并有动作时，用 CardHeaderRow，左侧内部纵向分组，右侧放动作。

| 收敛项 | 取值与依据 |
| --- | --- |
| 标题左右/顶部 | 16px：沿用 DashboardCardHeader 的 px-4、pt-4，修正裸 Card 的 24px 默认 |
| 标题与正文 | 8px：pb-2 是任务审计中的多数派（36 处，pb-3 为 13 处）；正文 pt-0，避免叠加 |
| 标题行高 | 20px：CardTitle 使用 leading-5，与 text-sm 正常行高统一，消除 leading-none 随字号变化造成的差异 |
| 动作行 | gap-2 / items-center：采用多数横向居中写法；flex 与 flex-row 的组合集中到组件 |
| 两行说明 | gap-1：采用已有 space-y-1 的 4px 说明间距，统一默认的 6px |
| 内容左右/底部 | 16px：px-4、pb-4，与头部的水平 inset 一致；去掉 p-3、p-6、px-2、px-2.5、响应式 padding 等覆盖 |
| 无头卡片顶部 | first:pt-4：保持内容独立使用时 16px 顶部 inset，不额外提供任意 padding 变体 |

## 内容规则与 SectorsPage

CardContent 统一为 `px-4 pb-4 pt-0 first:pt-4`，调用方只保留网格、文本、内部元素间距和滚动等与卡片外层 inset 无关的类。

原 p-0 的贴边表格/列表改为内部包裹：

```tsx
<CardContent>
  <div className="-mx-4 -mb-4">
    <Table>…</Table>
  </div>
</CardContent>
```

负 margin 只作用于内部展示区，CardContent 自身仍保持固定 inset；-mb-4 保留原来列表底部贴边效果。表格单元格自身 padding 保留，避免改变业务表格内部的密度。

SectorsPage 的资金卡、板块榜与详情卡现在左右均为 16px。详情组件原先把标题嵌入正文并用 space-y-3 隔开，现拆成共享 CardHeader/CardContent，标题到正文同为 8px；加载、错误与空态分支继续使用共享 CardContent。

## 扫描脚本与门禁计划

`npm run lint:card-spacing` 执行 `scripts/lint-card-spacing.mjs`，用项目已有 TypeScript AST 扫描 src/ 的 TS/TSX/JS/JSX，不用正则跨 JSX 标签匹配，不扫描报告 fixture。

- 检查 CardHeader、CardHeaderRow、CardContent，包括具名导入别名及 namespace 导入。
- 头部禁止 className、style、spread props；variant 只能为 title/description，动作使用 CardHeaderRow。
- 内容 className 必须是静态字符串，禁止 padding、margin 类（含响应式、important、负值和任意属性写法），禁止 style 和 spread props。内部 wrapper 可使用 -mx-4。
- 旧 dashboard-card 导入直接报错。违规输出文件路径和准确行号，存在违规时 exit 1。
- 当前 src/ 共检查 291 个头部/内容使用点，0 违规。没有修改现有 npm lint 门禁；S8 应把 `npm run lint:card-spacing` 加到 CI 的前端 lint 阶段，或接在现有 npm run lint 的两项检查后。本次独立命令已跑绿。

反例验证见 [scanner-negative.log](scanner-negative.log)：临时文件包含别名 Header 的 pb-3、sm:px-2、动态 className、inline padding，实际报 4 条违规并 exit 1，验证后删除临时文件。`verify.mjs` 可复跑所有门禁和反例验证，反例的预期失败不属于业务测试失败。

## 实际门禁与原始输出

全部在 frontend/ 下执行；完整 stdout/stderr 和退出码分别保存在以下 UTF-8 日志，未裁剪测试用例输出。

| 命令 | 结果 | 完整原始输出 |
| --- | --- | --- |
| npm run typecheck | exit 0 | [typecheck.log](typecheck.log) |
| npm run lint | exit 0；时间 0 违规、UI 55 个按钮/0 违规 | [lint.log](lint.log) |
| npm run build | exit 0；2787 modules transformed | [build.log](build.log) |
| npm test | exit 0；205 pass / 0 fail / 0 skipped | [test.log](test.log) |
| npm run lint:card-spacing | exit 0 | [lint-card-spacing.log](lint-card-spacing.log) |

扫描脚本原始输出：

```text
> npm run lint:card-spacing

> ashare-arena-web@0.1.0 lint:card-spacing
> node scripts/lint-card-spacing.mjs

Card spacing: PASS (291 headers/contents checked; 0 violations)

exit 0
```

未删除或修改任何现有测试文件；测试总数仍为 205。

## 视觉手检

使用 Orca 内置浏览器，375×1000 与 1440×1000（CSS px、scale=1），实际打开 MarketPage、SectorsPage 与 AdminDashboardPage。截图已逐张查看：标题与内容的外层左边距一致，标题下间距一致，窄屏内容按原页面规则堆叠，动作不会因固定单行而被截断。行情及板块使用本地服务返回的数据；后台使用真实 AdminDashboardPage 加独立只读 QueryClient fixture，不涉及登录，也不发后台写请求。

| 页面 | 375 | 1440 |
| --- | --- | --- |
| MarketPage | [顶部](market-375.png)、[滚动到卡片区](market-375-scrolled.png) | [截图](market-1440.png) |
| SectorsPage | [顶部](sectors-375.png)、[详情区](sectors-375-scrolled.png) | [截图](sectors-1440.png) |
| AdminDashboardPage（fixture） | [截图](admin-375.png) | [截图](admin-1440.png) |

[visual-metrics.json](visual-metrics.json) 保存所有卡片的浏览器 computed style：头部 left=16px、top=16px、bottom=8px，内容 left/right=16px；有头部时 body top=0px、头部与正文外框 gap=0px，因此内容从标题区域下方 8px 开始。无头卡片 body top=16px。

复现：先运行 `npm run dev -- --port 5183`，在 Orca 创建浏览器页，再运行 `node reports/frontend-s3/capture-visual.mjs <browserPageId>`。后台 fixture 为 `/reports/frontend-s3/visual-admin.html`，仅用于检查该页面内容区，不是产品入口。

## 剩余风险

- 后台视觉验证使用 fixture，没有覆盖真实管理员登录、后台导航壳及所有权限分支。
- 视觉手检覆盖三页两档，其他迁移页面由类型、构建与 AST 扫描保障，未对每个页面做截图回归；长标题和复杂动作允许换行，可能使头部高度增加。
- 内容统一 16px 会有意改变此前 0/10/12/24/32px 的局部密度；贴边列表使用内部 wrapper 保持边缘行为。
- 构建成功但仍有大于 500kB 的 chunk 提示，详情保留在 build.log；代码拆包不在本任务范围。
- AST 门禁负责共享组件调用方的间距，内部子元素仍可定义业务布局；它不替代 computed-style 与视觉验证。S8 尚未把新命令接入 CI。
- 未修改 backend/ 或 docs/，未推送 develop，未 merge。
