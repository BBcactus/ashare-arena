---
name: arena-ui-design
description: 在 ashare-arena 做界面设计与文案时使用：新页面、改布局、空态、确认框、移动端破版、去掉说明书式文案。触发词：新页面、布局、排版、文案、空态、说明文字、确认框、移动端、响应式、信息架构、设计评审。
---

# arena-ui-design

界面的目标：**布局自己会说话**。文案只在「不写会误读、会做错动作、口径反直觉」时出现。
标准在 `frontend/CLAUDE.md` §0 与 `docs/standards/ui-components.md`，本 skill 负责把标准
变成可执行的评审顺序和可自动化的门禁。

## 什么时候用

- 新页面、新模块、改信息架构
- 改布局、间距、层级、移动端适配
- 写/改空态、错误态、按钮文案、确认弹窗
- 觉得页面「像说明书」「信息太散」「手机上破了」

不适用：只改数据请求/参数/单位 → `arena-frontend`；纯视觉风格（颜色、字体、品牌）→ 先看
`frontend/CLAUDE.md` §0/§4，当前没有单独 skill。

## 必读顺序

| 先读 | 什么时候必须读 |
|---|---|
| `frontend/CLAUDE.md` §0（设计原则与禁止清单） | 每次动界面前 |
| `frontend/CLAUDE.md` §5（5 栏信息架构） | 新页面、改导航、改布局 |
| `docs/standards/ui-components.md` §3–§6（按钮/三件套/确认弹窗/表单） | 动按钮、空态、弹窗 |
| `docs/frontend-pages.md` §二（响应式与组件树） | 移动端、页面结构 |
| `docs/plan/frontend-issues.md` §2「仍缺标准」 | 想知道哪些还靠人工（**draft 草案**，会变） |
| `docs/standards/README.md` | 第一次进这个仓库 |

## 八条设计判据

1. 布局能表达的，不用文字表达；默认值、就地编辑、即时反馈优先于说明。
2. 空态 = 一句话 + 一个动作。不写「本系统支持…」「您可以…」。
3. 只有危险/不可逆操作才二次确认；确认框要写「保留什么、失去什么」。
4. 一屏一个主任务；主按钮只有一个，用 `Button` 默认样式。
5. 数字右对齐、等宽；涨红跌绿走主题色，不硬编码。
6. 手机 375px：16px 侧边距、无横向滚动；表格转卡片流，详情用 bottom sheet。
7. 加载/空/错误三态齐全，错误态必须能重试；不许 `data ?? []` 把错误显示成空。
8. 枚举上屏用 `labelOf()`，不出现 `submitted`、`account_created` 这类 code。

## 工作流

1. 先画信息层级：这页要回答用户哪一个问题？次要信息能不能折叠/后置。
2. 对照 §0 禁止清单删文案：复述标题的 `CardDescription`、控件旁解释、括号注解、区块灰字介绍。
3. 选组件：`components/ui` 优先；空/错/加载用 `components/market/data-state.tsx` 三件套。
4. 写文案：空态 ≤16 字（去标点），按钮动词开头；确认框写后果。
5. 手机宽度过一遍：`frontend/CLAUDE.md` §5 的断点与结构。
6. 跑两个脚本 + 人工 checklist（见下）。
7. 提 PR 前按 `reference/page-checklist.md` 自查。

## 本 skill 的脚本

### `scripts/check-copy.mjs`

```bash
node .claude/skills/arena-ui-design/scripts/check-copy.mjs
```

| 规则 | 判定 | 说明 |
|---|---|---|
| `window-confirm` | 代码里出现 `window.confirm(` | 改用 Dialog 二次确认 |
| `card-description-restates` | `CardDescription` 文本包含同文件最近一个 `CardTitle` | 归一化后包含即算 |
| `empty-copy-long` | 空态文案去空白/标点后 > **16 字** | 扫 `EmptyState message=` 与 `text-center text-muted-foreground` 的内联 p/div |
| `empty-copy-instructional` | 空态文案命中禁用词表（点击/请/您可以/用于/说明/提示/注意/这里/将会/如果/需要/支持/本系统/输入/选择/建议/尝试/即可） | 只扫空态，不扫正文 |

baseline：`scripts/baseline-copy.txt`，当前 **2 条**（见下）。`--write-baseline` / `--no-baseline` / `--scan-dir`。

### `scripts/check-page.mjs`

```bash
node .claude/skills/arena-ui-design/scripts/check-page.mjs
```

| 规则 | 判定 | 强度 |
|---|---|---|
| `raw-html` | `src/pages/**` 出现裸 `<button>/<input>/<table>/<select>/<textarea>` | 硬门禁 |
| `swallowed-array` | `xxx.data?.items/fact/roles ?? []` 且文件里没有 `isError`/`ErrorState`/`.error` | 启发式，宁少报 |

baseline：`scripts/baseline-page.txt`，当前 **5 条**。

**本脚本不检查，靠 checklist**：`aria-label` 是否齐全（`lint-ui-standards.mjs` 只查
`<Button size="icon">`）；375px 是否破版；分页 UI 是否统一；`?? "-"` 吞错；裸样式
（`className="card"` 一类）；组件目录与复用。

## 「仍缺标准」8 项：做了哪几项

`docs/plan/frontend-issues.md` §2 是 **draft 草案**。本片落地情况：

| # | 缺口 | 本片 |
|---|---|---|
| 1 | 错误态吞错无 lint | 部分：`check-page` 的 `swallowed-array`（只认 3 个字段 + 页面目录 + 启发式） |
| 2 | 裸 HTML / 裸样式无 lint | 部分：`check-page` 的 `raw-html`（只认 5 个标签，不查裸样式） |
| 3 | 空态/说明文案无自动扫描 | 部分：`check-copy` 四条规则（正文说明、按钮文案不查） |
| 4 | 375px 响应式无自动检查 | **未做**（无 Playwright，靠 checklist/人工） |
| 5 | `npm test` 未进 CI | **未做**（属 CI 配置） |
| 6 | 分页 UI 无单一实现 | **未做**（需组件抽取/产品决策） |
| 7 | 文档漂移 | **未做**（`check_docs.py` 已有，本片不动 docs） |
| 8 | 可访问性只到 aria-label | 复用现有 `lint-ui-standards.mjs`，本片不加新规则 |

## 常见错误

| 写法 | 为什么错 | 改成 |
|---|---|---|
| `<CardDescription>会话列表</CardDescription>`（标题也是「会话」） | 复述标题，占空间 | 删掉；要补充就写用户不知道的 |
| `<p>这里会显示您的自选股，您可以点击上方按钮添加…</p>` | 说明书 | `还没有自选股` + 「去添加」按钮 |
| `window.confirm("确定删除？")` | 不可控、不可样式化 | Dialog + 保留/失去说明 |
| 空态里放三个操作按钮 | 没有主任务 | 一个主按钮 + 一个文字链接 |
| 移动端 12 栏表格 | 横向滚动 | 表格转卡片流 |

## 自检

- [ ] 按 §0 禁止清单删过一遍文案
- [ ] 空态一句话 + 一个动作；错误态可重试
- [ ] 危险操作才确认，确认文案写了后果
- [ ] 375px 无横向滚动、16px 侧边距
- [ ] `check-copy.mjs` 与 `check-page.mjs` 绿（新增进 baseline 要写理由）
- [ ] `reference/page-checklist.md` 人工项过完
