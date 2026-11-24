# 页面交付 checklist（脚本覆盖不到的部分）

脚本能查的见 `scripts/check-copy.mjs` 与 `scripts/check-page.mjs`。下面这些**本脚本不检查**，
交付前人工过一遍。

## 信息架构

- [ ] 这页回答用户哪一个问题？首屏能看到答案吗？
- [ ] 主任务只有一个，主按钮只有一个；次要操作降级为文字按钮或收进菜单。
- [ ] 次要信息后置/折叠，不靠灰字大段解释。
- [ ] 页面标题与导航当前位置一致（5 栏：行情/自选/对话/大赛/我的）。

## 文案

- [ ] 没有复述标题的 `CardDescription`。
- [ ] 控件旁没有「请输入…」「点击这里…」式解释。
- [ ] 没有括号注解语义差（如「状态（status）」）。
- [ ] 空态一句话 + 一个动作，≤16 字。
- [ ] 按钮动词开头：创建/保存/确认/删除，不用「提交」「确定」混用。
- [ ] 危险操作确认框写了「保留什么、失去什么」。

## 三态

- [ ] 加载态有骨架或 loading，不用空白页。
- [ ] 空态区分「还没有数据」与「筛选后没有结果」。
- [ ] 错误态展示 `gap`/错误信息，并提供重试。
- [ ] 没有 `?? []` / `?? "-"` 把错误吞成空值（脚本只查前者的一部分）。

## 移动端（375px）

- [ ] 16px 侧边距，无横向滚动。
- [ ] 表格转卡片流或只保留关键列。
- [ ] 详情/下单用 bottom sheet，不用窄弹窗。
- [ ] 底部 tab 不被内容遮挡；安全区留白。

## 组件与可访问性

- [ ] 没有裸 `<button>/<input>/<table>/<select>/<textarea>`，用 `components/ui`。
- [ ] 图标按钮有 `aria-label`（`lint-ui-standards.mjs` 只覆盖 `<Button size="icon">`）。
- [ ] 表单错误就地显示，不只用 toast。
- [ ] 键盘可操作：焦点可见、Dialog 可 Esc 关闭。
- [ ] 数字列右对齐、`tabular-nums`；涨红跌绿用主题色。

## 交付

- [ ] `node .claude/skills/arena-ui-design/scripts/check-copy.mjs`
- [ ] `node .claude/skills/arena-ui-design/scripts/check-page.mjs`
- [ ] `sh .claude/skills/arena-frontend/scripts/check-frontend.sh`
- [ ] `docs/standards/frontend-integration-checklist.md` 过完
