---
title: 事件订阅管理的交互与展示方式（调研）
aliases: [subscription-ux, 订阅管理交互, 事件选择器, event picker]
status: draft
updated: 2026-11-28
tags: [doc/design, domain/frontend, domain/events, domain/agent]
code_anchor: [backend/app/shared/events/domain/catalog.py, backend/app/shared/events/application/subscription.py, backend/app/shared/events/api/subscription_routes.py, backend/app/agent/api/admin_agent_routes.py, frontend/src/components/agents/agent-subscription-panel.tsx, frontend/src/pages/admin/AdminAgentSubscriptionsTab.tsx, frontend/src/lib/event-catalog.ts]
---

# 事件订阅管理的交互与展示方式（调研）

## 0. 一句话与结论

**一句话：58 个事件类型按「一行一个」平铺，问题不在行，而在「行与行之间没有结构、也没有解释」——事件多了之后要同时满足三件事：找得到（搜索/分组）、看得懂（中文名 + 做什么 + 怎么产生）、改得动（启停 + 通配覆盖），而现在的两个入口各只做到一件。**

| 问题 | 结论 |
|---|---|
| 事件到底有多少 | **58** 个类型，10 个前缀域，界面上只有 **8** 个中文分组（`room` / `budget` 两个没有映射，会直接显示英文 code） |
| 现在「不好选」的根因 | 用户端是 58 颗 chip 平铺、说明只在 `title` tooltip；管理端是 24 行表格、无搜索无分组、说明同样只在 tooltip；两端都不显示「怎么产生的」 |
| 还有一个正确性问题 | 用户端按 `on` 里的**字面 pattern** 判断选中态；默认订阅含 `market.*` / `risk.*` / `schedule.*`，**14 个事件实际会被唤醒，界面却显示未订阅** |
| 推荐方案 | **A：单一列表 + 「当前订阅 / 全部事件」两段 + 域分组折叠 + 搜索 + 覆盖态**；管理端复用同一组件的只读态，用户端保留通配提示、建议订阅与预算卡 |
| 后端要补什么 | `origin`（谁产生）、`default`（是否默认订阅）、`covered_by`（被哪个通配覆盖）；并修 `GROUP_LABELS` 缺的 `room` / `budget` |
| 不建议现在做的 | 独立「事件目录页 + 详情抽屉」作为主入口（方案 C）：订阅是高频动作，详情化会把两次点击变四次；等目录长到 150+ 或管理端要「谁在订这个事件」的口径时再做 |

本方案**只出文档，不改代码**。最小落地切片见 §5，等 owner 拍板后进实现。

## 1. 现状证据（读代码确认，不是推测）

### 1.1 事件目录：58 个类型，8 个中文分组

`backend/app/shared/events/domain/catalog.py` 的 `EVENT_SEVERITY` 与 `EVENT_LABELS` 逐条相等，都是 **58** 条；`EVENT_LABELS` 的 `EventLabel(name, description)` 已经是「中文名 + 一句话说明」。

| 前缀域 | 条数 | 界面分组（`GROUP_LABELS`） | 说明 |
|---|---:|---|---|
| `market` | 8 | 行情 | 涨停/炸板/跌停/观察池命中/板块异动/龙虎榜/涨停池定版/资讯 |
| `risk` | 5 | 风控 | 越权拒单/止损/止盈/异常熔断/日亏损熔断 |
| `trading` | 7 | 交易 | 成交/部分成交/拒单/撤单/废单/T+1 异常/资金变化 |
| `agent` | 13 | Agent | 计划/议程/笔记/空转/收尾/解绑/删除/启停/自触发/任务/看盘 |
| `schedule` | 6 | 节律 | 盘前/竞价/开盘/收盘/复盘/研究 |
| `system` | 4 | 系统 | 配置变更/熔断开关/接入/执行端失联 |
| `contest` | 12 | 比赛 | 报名/审批/开赛/退赛/爆仓/结算/排行榜 |
| `human` | 1 | 人 | 人工指令 |
| `room` | 1 | **无映射** | 群聊摘要 |
| `budget` | 1 | **无映射** | 成本超限 |

严重度分布：**P0 10 / P1 25 / P2 23**。

两个已知缺陷，和交互无关但影响展示：

1. `GROUP_LABELS`（`backend/app/shared/events/application/subscription.py:25`）只有 8 个键，`room` / `budget` 回落成原始前缀，用户端会出现英文分组名——违反 `docs/standards/labels.md`「界面上不能出现裸 code」。前端镜像 `frontend/src/lib/event-catalog.ts` 里这两条分别并进了「人」和「Agent」，所以**前后端分组口径已经不一致**。
2. `docs/standards/labels.md` 写「49 个事件」，是旧数，实际 58。

### 1.2 订阅数据从哪来、带什么字段

| 入口 | 位置 | 字段 |
|---|---|---|
| 用户端读/写 | `GET/PUT /api/v1/my/agents/{id}/subscription`（`backend/app/shared/events/api/subscription_routes.py:81,96`） | `on[]`、`where{}`、`priority`、`budget{}`、`has_policy`、`available_types[]`、`role`、`role_preset[]`、`playbook_preset[]`、`preset[]`、`sources{role,playbook,manual}`、`suggested_subscriptions[]` |
| 管理端读 | `GET /api/v1/admin/agents/{id}/subscriptions`（`backend/app/agent/api/admin_agent_routes.py:622`） | 同上减去 `available_types`，多 `items[{pattern, source: role\|playbook\|manual, default}]` 与 `default_subscriptions[]`；**只读，没有编辑端点** |
| 管理端跨 agent 反查 | `listAdminEventSubscriptions` | 按 `event_type` 找谁订了它（`AdminEventsPage` 的「订阅」tab） |

`available_types[]` 的每一项（`backend/app/shared/events/application/subscription.py:51-66`）：

```python
{"type": "market.limit_up", "label": "涨停",
 "description": "标的封上涨停板（涨停池新增）",
 "severity": 1, "group": "行情"}
```

**没有的字段**：谁产生这个事件（origin）、是否默认订阅（按事件类型而不是按 pattern）、被哪个通配覆盖。这三样正是「怎么产生的」和「为什么我收到它」缺的部分。

订阅语义是**一个 agent 一行、整条替换**（`wake_policy` 主键 `agent_id`），`on` 是「事件类型或 `域.*` 通配」的列表，后端用 `match_type` 做通配匹配；`REQUIRED_SUBSCRIPTIONS = ("agent.config_changed",)` 不可退订（`域.*` 覆盖也算满足）。

### 1.3 现有实现：两个入口，各缺一半

**管理端** `frontend/src/pages/admin/AdminAgentSubscriptionsTab.tsx`（挂在 `AdminAgentsPage` 详情 tab「订阅」，`:1194`）：

```
Card「订阅事件 24」
└─ Table：事件(label + 分组小字) | 模式(mono pattern, description 只进 title) | 来源(Badge 角色预设/打法预设/手动) | 默认(Badge)
Card「唤醒预算」：优先级 + 四个预算键
```

**用户端** `frontend/src/components/agents/agent-subscription-panel.tsx`（挂在 `AgentSettingsSheet` 抽屉，`:147`）：

```
通配 Alert（可逐个移除）
建议 Card（「<角色> 建议再订阅 N 条」+ 一键采用）
Card「事件类型」
└─ 8 个分组小标题，每组一串 Button chip（58 颗，激活=实心+Check+来源小字，未激活=描边）
Card「唤醒预算」：每日唤醒上限 / token 上限 / 静默时段
顶部：保存按钮（整条替换）
```

### 1.4 「不好选」的五条具体症结

1. **没有结构**：58 颗 chip 平铺在 8 个无折叠的小标题下；用户端抽屉里一屏只能看到 1–2 组，找 `contest.*` 要滚很久。管理端更直接——24 行表格，没有分组、没有搜索。
2. **说明不可达**：`description`（做什么 + 什么时候产生）只在 `title` tooltip 里。**移动端没有 hover**，触屏用户永远看不到；管理端表格更是只剩一列 `market.limit_up` 这样的 code。
3. **「怎么产生的」缺失**：能看到「来源=角色预设」，那是**订阅来源**；用户问的是**事件来源**（盘中巡检/定时/撮合/agent 自己/人/管理员）。目录文档 `docs/event-catalog.md` 有「触发时机」列，但没进 API，界面无从显示。
4. **选中态是错的**：用户端 `activeSet = new Set(draft.on)`（`agent-subscription-panel.tsx:222`），只认字面 pattern。默认订阅（`backend/app/identity/application/agents.py:43`）含 `schedule.*`、`market.*`、`risk.*`，24 条 pattern（22 去重）**实际覆盖 33/58 个事件**，其中 **14 个只能靠通配命中**（涨停、跌停、龙虎榜、资讯、板块异动、观察池、涨停池定版、止盈、六个节律事件）——界面上它们全是「未订阅」。用户会以为自己关掉了涨停唤醒，其实一直开着。
5. **改不动**：管理端只读，看不到也改不了；用户端能改，但没有「只看已订阅」的视图，想退掉一个事件得在 58 颗 chip 里找。
6. **默认订阅自带重复项**：`DEFAULT_SUBSCRIPTIONS` 有 24 条，其中 `agent.plan_invalidated`、`human.directive` 各出现两次（P0 自动全订 + 后面又显式列了一遍）；建 agent 时直接 `subscribe_on=list(DEFAULT_SUBSCRIPTIONS)`（`backend/app/identity/application/agents.py:196`）没有去重，`_validate_on` 只在保存时才去重。所以默认 agent 在管理端表格里会有两行重复，用户端「当前订阅」计数也会多 2。

> 结论：**「一个事件一行」本身不是问题，问题是「平铺 + 无解释 + 无筛选 + 选中态不准」。** 下面的方案都保留行/列表形态，改的是结构与状态表达。

## 2. 设计约束（来自项目既有标准，直接砍掉一批方案）

| 约束 | 出处 | 对方案的影响 |
|---|---|---|
| 布局自己解释，不加说明书式文案 | `frontend/CLAUDE.md` §0 | 不做「下面是全部事件，请勾选…」这类导语；用分组标题与计数表达结构 |
| 只用 `components/ui/` 里的组件，禁止裸写 | 同上 §1 | 列表行用 `div` + `Button`/`Switch`/`Badge`；折叠头用 `Button` + `Chevron`（没有 accordion 组件，不自造样式） |
| 三件套齐全（`EmptyState`/`ErrorState`/`TableSkeleton`） | `docs/standards/ui-components.md` §4 | 搜索无结果必须是 `EmptyState`「没有符合条件的事件」，不是空白 |
| 枚举上屏不出现裸 code | `arena-ui-design` 判据 8 | 分组名必须中文（先修 `GROUP_LABELS`）；`market.limit_up` 只能作小字辅助 |
| 375px 无横向滚动 | `frontend/CLAUDE.md` §5 | 行内两列布局：左列 `min-w-0` 允许折行，右侧开关 `shrink-0` |
| 一屏一个主任务 | `arena-ui-design` 判据 4 | 编辑订阅页只有一个主按钮「保存」；管理端只读态没有主按钮 |
| 危险操作才二次确认 | 同上判据 3 | 退订/通配展开不弹确认；通配展开用可撤销的草稿 + 保存 |

补充一条本页自己的约束：**订阅是「整条替换」写入**（PUT 全量 `on`），所以交互必须是「先改草稿、再保存」，不能做成逐条自动保存——否则用户连点几次会发出 N 次全量替换和 N 条 `agent.config_changed` 事件。

## 3. 三个方案

三个方案的差别是**信息架构**，不是配色：

- **A** 单列表 + 两段视图 + 分组折叠（在现有面板上演进）
- **B** 三视图分离：当前订阅 / 建议 / 全部目录（Master-Detail）
- **C** 独立事件目录页 + 详情抽屉（Browse-then-Act）

---

### 方案 A：单列表 + 「当前订阅 / 全部事件」+ 域分组折叠 + 搜索

**结构草图（用户端，`AgentSettingsSheet` 内，375px 全宽）**

```
Card「事件订阅」                                  [已改 2 项] [保存]
├─ 工具行 (flex flex-wrap gap-2)
│  ├─ SearchInput  w-full sm:w-56   「搜事件名 / 类型 / 说明」
│  └─ SegmentedControl [ 当前订阅 24 ] [ 全部事件 58 ]
├─ 通配 Alert（仅有 *.* 时）「3 个通配覆盖 20 个事件」 + [market.* ×] [risk.* ×] [schedule.* ×]
│                                            + Button(ghost)「展开为具体事件」
├─ 当前订阅视图（默认）
│  ├─ 行：涨停  market.limit_up   [角色]   ——  ← [×]
│  ├─ 行：行情全部事件  market.*  [默认]   覆盖 8 个
│  └─ …（24 行，按域分组标题分隔，可折叠）
├─ 全部事件视图
│  ├─ ▸ 行情（已订 8/8）        ← 折叠头，44px
│  ├─ ▾ 风控（已订 3/5）
│  │   ├─ 越权拒单  risk.mandate_violation   [P0][巡检]
│  │   │  下单超出 mandate 限制被风控拒绝                 [Switch on]
│  │   └─ 止盈提醒  risk.take_profit          [P1][巡检]
│  │      持仓盈利触及止盈线（提醒，不自动止盈）          [Switch on]
│  └─ ▸ 比赛（已订 0/12）…（默认收起）
└─ 预算 Card（保持现状）
```

**怎么分组 / 折叠**

- 按 `event_type` 前缀分组（`group` 字段），顺序固定为 行情 → 风控 → 交易 → Agent → 节律 → 系统 → 比赛 → 人 → 群聊 → 成本，命中频率高的在前，`contest` 12 条沉底。
- 组头显示「组名 + 已订/总数」，无 accordion 组件就用 `Button variant="ghost"` + `ChevronRight/Down` + `aria-expanded`，展开时渲染组体。
- 默认折叠规则：**「全部事件」视图默认只展开搜索命中的组；无搜索词时只有「已订 > 0」的组展开**；「当前订阅」视图全部展开（它本来就短）。搜索命中的组自动展开，并对命中项高亮 label，避免「搜到了但它在收起的组里」。

**事件多、类型多时怎么好找**

- `SearchInput` 同时匹配 `label` / `type` / `description`（本地过滤，58 条不需要后端搜索；到 300+ 再考虑服务端）。
- `SegmentedControl`：「当前订阅」是短视图（默认），「全部事件」才是 58 条。
- 分组头带「已订/总数」，等于 10 个入口，比一条 58 项的长列表好扫。
- 排序：组内按 severity（P0 在前）再按 catalog 顺序，稳定不跳动。

**三件事怎么同时呈现而不挤**

- 行内两行，不另开弹层：
  - 第一行：**中文名**（`text-sm`）+ 原始 type（`font-mono text-[11px] text-muted-foreground`）+ `[P0]` + `[角色]`（仅已订）。
  - 第二行：**做什么/怎么触发**（`text-xs text-muted-foreground`，`line-clamp-1`，窄屏 `line-clamp-2`，完整文本进 `title` 兜底）。
- **怎么产生的**（谁产生）：在 type 后面加一枚极小的 producer 徽章——`巡检`（rule）/`定时`（scheduler）/`撮合`（trading）/`agent`/`人`/`管理员`。6 个字以内，不新增一行。
  - 为什么不做成第三行：58 个事件里大多数 description 已经写了触发条件（「标的封上涨停板（涨停池新增）」「09:30 开盘」「管理员审批通过，扣费并建比赛账户」），再单独一行会重复。
  - 需要完整口径时放详情（见下）而不是堆在行里。

**启停放哪**

- 行内 `Switch`（`aria-label="订阅<中文名>"`），改的是草稿，顶部「保存」才落库。
- 被通配覆盖的事件：Switch 显示为选中且 `disabled`，旁边给 `Badge`「market.* 覆盖」；用户要去掉它，只能从顶部通配 Alert 里操作——**这是唯一不会误伤其他事件的做法**。通配 Alert 提供「展开为具体事件」，把 `market.*` 替换成 8 个具体类型（可撤销的草稿操作）。
- `agent.config_changed` 这类必订项：Switch 选中且 disabled，`title` 说明「平台改配置要靠它通知 agent」，不写长文案。

**375px**

- 抽屉本身是 `w-full sm:max-w-lg`，全宽，不需要为窄屏加弹层。
- 工具行纵向堆叠：搜索框 `w-full`，分段控件自带横向滚动。
- 行：`flex items-start gap-3`，左列 `min-w-0 flex-1`，Switch `shrink-0 mt-0.5`；description 两行截断。
- 组头 `min-h-11`（44px 触区），整行可点。

**优缺点**

| 优点 | 缺点 |
|---|---|
| 数据字段几乎不用动（只补 origin/default/covered_by） | 「全部事件」展开后仍是 58 行，只是有了结构 |
| 默认视图短（24 行「当前订阅」），符合「大多数时候只想退一个事件」 | 两个视图的状态要解释清楚，否则用户不知道「当前订阅」里没有的事件去哪了 |
| 修掉选中态错误，用户端与管理端共用一套语言 | 每次改都要点保存，多一步（但有「已改 N 项」提示） |
| 管理端可以整段复用（只读态） | 通配展开/收起是新增交互，需要测试「展开后再保存」的结果 |

**适用场景**：单个 agent 的订阅管理（用户端设置抽屉、管理端订阅 tab）。

---

### 方案 B：三视图分离（当前订阅 / 建议 / 全部目录）+ 详情抽屉

**结构草图**

```
Sheet/Dialog「订阅」
├─ SegmentedControl [ 当前 24 ] [ 建议 3 ] [ 目录 58 ]
├─ 「当前」：24 行，每行 中文名 + type + 来源 Badge + [×]；空态「没有订阅，「目录」里挑」
├─ 「建议」：3–6 行，每行说明 + [采用]；空态「角色已全部覆盖」
└─ 「目录」：搜索 + 分组折叠 + 每行 [详情 >]（不直接开关）
        点行 → 右侧 Sheet（移动端 bottom Sheet）
        ┌ 涨停  market.limit_up  P1  巡检
        │ 标的封上涨停板（涨停池新增）
        │ 触发：15:05 …（若有 trigger 字段）
        │ 投递：广播 / 定向
        │ 典型订阅者：打板/接力打法
        └ [订阅] [取消订阅]
```

**怎么分组 / 折叠**：目录视图按域分组折叠（同 A）；「当前」「建议」不分组（本来就短）。

**怎么好找**：搜索放在「目录」视图；「当前」视图靠它短。

**三件事怎么呈现**：目录行只放名称 + type + producer 徽章；「做什么 / 怎么产生的」全部进详情 Sheet，行不挤。

**启停放哪**：详情 Sheet 底部的主按钮。行内不放开关注。

**375px**：目录行单行；详情用 `Sheet side="bottom"`（`max-h-[80vh]` + `ScrollArea`）。

**优缺点**

| 优点 | 缺点 |
|---|---|
| 三个视图各自极简，「当前」和「建议」不需要滚动 | 改一个事件要「搜 → 点行 → 弹层 → 开关 → 关闭」，四步 |
| 详情有空间放完整口径（触发、投递范围、payload 摘要） | 三种视图 = 三套空态、三套计数口径，维护成本高 |
| 「目录」可以长成未来的独立事件百科 | 详情化把高频动作（退订）变慢，和 §0.2「能就地编辑就不跳页」相反 |

**适用场景**：事件目录继续膨胀、且「查事件是什么」比「改订阅」更常见的场景。

---

### 方案 C：独立「事件目录」页 + 详情抽屉（管理端为主）

**结构草图**

```
PageHeader「事件目录」        [SearchInput] [Segmented: 全部/P0/P1/P2] [来源: 角色/打法/手动/未订]
Table（分组粘性表头）
  行情
  涨停        market.limit_up    标的封上涨停板（涨停池新增）   巡检   8 个 agent   [详情]
  …
  比赛
  …
点行 → 右侧 Sheet：事件说明 / 触发时机 / payload / 典型订阅者 / 谁在订（跳 AdminEventsPage 订阅 tab）
```

**怎么分组 / 折叠**：表格按域分组，表头粘性；不折叠（表格本来就是拿来扫的）。

**怎么好找**：搜索 + severity 分段 + 「订阅人数」排序；这个视图回答的是「平台有哪些事件、谁在用」，不是「我这个 agent 订了什么」。

**三件事怎么呈现**：表格列「事件 / 做什么 / 怎么产生 / 订阅人数」，详情 Sheet 放完整口径。

**启停放哪**：管理端只读，不放开关；要改就进对应 agent 的订阅 tab（或未来加管理员编辑端点，需要审计）。

**375px**：表格转卡片流（每张卡两行：名称/type + description），或直接只保留搜索与折叠列表。

**优缺点**

| 优点 | 缺点 |
|---|---|
| 一次看全 58 个事件，适合排查「为什么这个 agent 被叫醒」 | 订阅动作不在这个页面，用户要多跳一次 |
| 「订阅人数」能暴露冷门事件与死事件（长期 0 人订阅） | 需要后端补聚合字段（`count(distinct agent_id)`）与新的只读接口 |
| 表格密度高，桌面端好扫 | 与方案 A 的用户端语言不同，两套要各自维护 |

**适用场景**：管理端平台视角、运营/排查；不适合作为用户改订阅的主入口。

## 4. 对比与推荐

| 维度 | A 单列表两段 | B 三视图 + 详情 | C 目录表 |
|---|---|---|---|
| 找到某个事件 | 搜索 + 分组，2 步内 | 搜索 + 点行，2 步内 | 搜索/排序，1 步 |
| 看懂是什么/怎么产生 | 行内 description + origin 徽章 | 详情 Sheet（最完整） | 表格列 + 详情 |
| 改订阅成本 | 1 次点击 + 保存 | 4 步 | 不支持（跳转） |
| 375px | 好（全宽抽屉） | 好（bottom Sheet） | 需转卡片流 |
| 后端改动 | 3 个字段 | 4–5 个字段 | 聚合接口 + 详情 |
| 代码量 | 1 个共享组件 + 2 处替换 | 2 个组件 + 详情页 | 新页面 + 接口 |
| 维护成本 | 低（一端一套语言） | 中 | 中高 |

**推荐：A，管理端订阅 tab 复用同一组件的只读态。**

理由不是「改动最小」，而是三点与项目约束对得上：

1. **订阅是就地编辑的高频动作**（`frontend/CLAUDE.md` §0.2），A 把它留在行内；B/C 都把它推进了详情页。
2. **「当前订阅」视图直接回答 owner 的问题**——大多数时候要看的是「我这个 agent 现在会为什么醒来」，24 行足够；58 行的全目录是第二视图，不是默认。
3. **A 能顺手修掉通配覆盖的选中态错误**，而这个错误在三个方案里都存在；不修的话，三个方案都会给出错误的「已订」数。

B 的「三视图」里最有价值的是「建议」独立，但现有面板已经把建议做成独立 Card 且带「一键采用」，保留即可，不必升级成视图。

C 保留为后续：等 `contest` 事件继续增长、或管理端需要「这个事件谁在订 / 订了之后被唤醒几次」时，再做独立目录页。它不冲突，可以到时候复用 A 的行组件。

## 5. 推荐方案的最小落地切片

### 5.1 组件

| 新建 / 复用 | 位置 | 说明 |
|---|---|---|
| 新建 `EventSubscriptionList` | `frontend/src/components/events/event-subscription-list.tsx` | 单一列表组件：props `{items, on, sources, coveredBy, readOnly, onToggle}`；内部负责工具行（搜索 + 分段）、分组折叠、行渲染、空态。约 180–220 行 |
| 复用 `SearchInput` | `components/ui/search-input.tsx` | 工具行左侧，`className="w-full sm:w-56"` |
| 复用 `SegmentedControl` | `components/ui/segmented-control.tsx` | 「当前订阅 / 全部事件」，计数放 label |
| 复用 `Switch` / `Badge` / `Card` / `Tooltip` | `components/ui/` | 开关、徽章、容器、必订项说明 |
| 复用三件套 | `components/market/data-state.tsx` | 搜索无结果 `EmptyState message="没有符合条件的事件"`；加载 `TableSkeleton` |
| 改 `AgentSubscriptionPanel` | `components/agents/agent-subscription-panel.tsx` | 用 `EventSubscriptionList` 替换「事件类型」Card；保留通配 Alert、建议 Card、预算 Card、保存按钮与草稿逻辑 |
| 改 `AdminAgentSubscriptionsTab` | `pages/admin/AdminAgentSubscriptionsTab.tsx` | 用同一组件 `readOnly` 替换 Table，保留预算 Card；来源与「默认」用 Badge 呈现 |

### 5.2 数据字段：够不够

| 要展示的 | 现在有没有 | 结论 |
|---|---|---|
| 中文名 | ✅ `label` | 够 |
| 做什么 / 触发条件 | ✅ `description`（58/58 有值，多数已写触发） | 够；详情若需要更细再补 `trigger` |
| 分组 | ⚠️ `group` 有，但 `room` / `budget` 回落英文 | **补 `GROUP_LABELS` 两条**（群聊 / 成本），并与前端镜像对齐 |
| 严重度 | ✅ `severity` | 够 |
| 怎么产生的（谁产生） | ❌ 只在 `docs/event-catalog.md` | **补 `origin`**：`rule` / `scheduler` / `trading` / `agent` / `human` / `admin` / `system`，逐类型映射 |
| 是否默认订阅 | ⚠️ 管理端只有 pattern 级 `default`；用户端没有 | **补 `default`**（按事件类型：`type` 本身或其通配在 `DEFAULT_SUBSCRIPTIONS` 里即算） |
| 被哪个通配覆盖 | ❌ 前端自己 `Set` 字面量判断（就是 bug 源） | **补 `covered_by[]`**（每类型给覆盖它的 pattern 列表）；由后端算，前端不再复刻 `match_type` |

不建议在这个切片里补：`payload` 摘要、典型订阅者、投递范围（定向/广播/账户隔离）。它们是「目录/详情」才需要的，等 C 或详情弹层时再说。

### 5.3 后端改动（additive，向后兼容）

1. `catalog.py` 增加 `EVENT_ORIGINS: dict[str, str]`（与 `EVENT_LABELS` 同位置、逐条），并在 `backend/tests/test_labels_inventory.py` 加一条「与 `EVENT_SEVERITY` 全集相等」的断言——现有测试已经用同一手法盯 `EVENT_LABELS`，加一行即可。
2. `GROUP_LABELS` 补 `"room": "群聊"`、`"budget": "成本"`，同步 `frontend/src/lib/event-catalog.ts` 的分组（现在它把 `room.digest` 放「人」、`budget.exceeded` 放「Agent」，改完两边必须一致）。
3. `DEFAULT_SUBSCRIPTIONS` 去掉 `agent.plan_invalidated` / `human.directive` 两条重复项（P0 已经全覆盖它们），或在建 agent 写入时 `dict.fromkeys(...)` 去重；顺手让「当前订阅」的行数与真实 pattern 数一致。
4. `available_event_types()` 每项加 `origin`、`default`。
   - `DEFAULT_SUBSCRIPTIONS` 现在在 `backend/app/identity/application/agents.py:43`，而 `shared/events` 不能反向 import identity（依赖方向）。**把它移到 `shared/events/domain/`（如 `defaults.py`），identity 侧 re-export**，保持调用方 import 路径不变。
5. `GetAgentSubscription.execute()` 给每个 `available_types` 项补 `covered_by`（用现有的 `match_type(pattern, type)` 算）；`available_event_types()` 保持纯函数，不带 agent 上下文。
6. 管理端 `GET /admin/agents/{id}/subscriptions` 复用 `available_event_types()`（+ 同一份 `covered_by`），让两端组件同源；否则管理端只能拿前端镜像拼，出现「后端加了事件、前端没同步」的空窗。
7. 不需要新表、不需要迁移。

### 5.4 分期

| 期 | 内容 | 验收 |
|---|---|---|
| S1 | `EventSubscriptionList` + 用户端接入；搜索、分组折叠、当前/全部、覆盖态修正 | 375px 抽屉里能搜到「止盈」并一步退订；默认订阅的 33 个覆盖事件全部显示为已订 |
| S2 | `origin` / `default` / `covered_by` 字段 + 行内 producer 徽章 + 管理端只读复用 | `available_types` 58 条字段齐全；label 测试全绿；管理端与用户端同一份「已订 N」 |
| S3（可选） | 通配「展开为具体事件」、管理端编辑端点（含审计）、独立事件目录页（方案 C） | 按 owner 决定 |

## 6. 给 owner 的四个决定点

1. **管理端订阅 tab 要不要可编辑？** 现在只读。可编辑需要新增 `PUT /admin/agents/{id}/subscriptions` 并落审计（`agent.subscription.update`，`source=admin`）。不做的话，管理端只是「看得更清楚」。
2. **通配订阅怎么处理？** 默认订阅含 `market.*` / `risk.*` / `schedule.*`。建议保留通配、界面显示「覆盖 N 个事件」+ 提供「展开为具体事件」，**不做静默展开**（会一次写入几十条 pattern，且以后新增事件不再自动覆盖）。
3. **「怎么产生的」要做到多细？** 最小是行内一枚 producer 徽章（巡检/定时/撮合/agent/人/管理员）；要显示「触发时机 + 投递范围 + payload」就得进详情弹层，字段和交互都更重。
4. **要不要独立的事件目录页（方案 C）？** 它回答的是平台视角的问题（哪些事件没人订、谁在订），和「改我的订阅」是两件事；可以延后，不阻塞 S1/S2。
