---
title: 中文标签规范
aliases: [Labels, 中文标签, 枚举文案]
status: stable
updated: 2026-11-23
tags: [doc/reference, domain/frontend, domain/shared, doc/standards]
code_anchor: [frontend/src/lib/labels.ts, backend/app/shared/events/domain/catalog.py, backend/app/shared/audit/actions.py, backend/tests/test_labels_inventory.py]
---

# 中文标签规范

> 一句话：**界面上不能出现裸 code。后端每加一个枚举值，就必须有一行中文名。**
> 这不是翻译问题，是「用户看不懂」和「改文案要改五处」的问题。

## 1. 为什么这份规范能强制住

`backend/tests/test_labels_inventory.py` 已经在跑，它盯住五层（文件头 docstring 第 1-5 条）：

| # | 断言 | 覆盖 |
|---|---|---|
| 1 | `EVENT_LABELS` 与 `EVENT_SEVERITY` **全集相等**（不多不少） | **49** 个事件类型（以 `catalog.py` 为准） |
| 2 | 扫 `app/**/*.py` 里所有 `action="..."` 字面量，必须在 `AUDIT_ACTION_LABELS` 里 | **94** 个审计动作 |
| 3 | 扫 `"域:资源:动作"` 形状字面量，必须在 `PERMISSION_LABELS` 里 | **30** 个权限点 |
| 4 | `NOTIFICATION_KIND_LABELS` 与 `NotificationKind` **全集相等** | **5** 个通知类型 |
| 5 | 前端 `labels.ts` 的事件目录与后端**逐条一致**；`EVENT_SUBJECT_LABEL` / `ENTRY_STATUS_LABEL` 与联合类型逐条相等 | 前端封闭枚举 |

**所以「新加一个 code 忘了写中文名」会在 CI 红**，不用靠自觉。

**但它没覆盖的**（本页要补的缺口）：

- 前端 27 个 `*_LABEL` 里，只有 **2 个**（`EVENT_SUBJECT_LABEL`、`ENTRY_STATUS_LABEL`）有逐条断言
- 「一个概念两处各定义一份」没扫
- `Record<string, string>` 退化成「什么都收」没扫

## 2. 后端：枚举旁边就必须有 label 映射

### 2.1 现有先例（照这个形式写）

`backend/app/shared/events/domain/catalog.py:90`

```python
EVENT_LABELS: dict[str, EventLabel] = {
    # market（行情）
    "market.limit_up": EventLabel("涨停", "标的封上涨停板（涨停池新增）"),
    "market.break_board": EventLabel("炸板", "涨停板被打开（封单撤走或被砸开）"),
    ...
}
```

`backend/app/shared/audit/actions.py:23`

```python
# 动作 code -> 中文名。名字说清「谁对什么做了什么」，不是把 code 逐词翻译。
AUDIT_ACTION_LABELS: dict[str, str] = {
    # ---- 交易（agent / 人下的单） ----
    "place_order": "下单",
    "cancel_order": "撤单",
    "expire_order": "日终废单",
    # ---- 管理端：股票账户 ----
    "admin.account.create": "新建股票账户",
    ...
}
```

`backend/app/identity/domain/permissions.py:13`

```python
# 权限码 -> 中文动作名。名字说清「能做什么」，不是把三段码逐段翻译。
PERMISSION_LABELS: dict[str, str] = {
    "account:account:read": "查看股票账户",
    "account:account:write": "编辑股票账户（新建 / 改名 / 归档 / 绑定）",
    ...
}
```

`backend/app/notification/domain/models.py:59`

```python
# kind 的中文名：界面（管理端通知页 / 用户通知中心）只显示这个，原始 code 以小字保留。
# 每个 kind 都必须有一行——`backend/tests/test_labels_inventory.py` 断言全集相等。
NOTIFICATION_KIND_LABELS: dict[NotificationKind, str] = {
    NotificationKind.RISK_ALERT: "风控预警",
    ...
}
```

### 2.2 全部 label 映射清单

| 映射 | 位置 | 条目 | 有断言 |
|---|---|---|---|
| `EVENT_LABELS` | `backend/app/shared/events/domain/catalog.py:90` | 49 | ✅ #1 |
| `AUDIT_ACTION_LABELS` | `backend/app/shared/audit/actions.py:23` | 94 | ✅ #2 |
| `AUDIT_ACTOR_TYPE_LABELS` | `backend/app/shared/audit/actions.py:143` | 4 | ⬜ |
| `AUDIT_RESULT_LABELS` | `backend/app/shared/audit/actions.py:150` | 3 | ⬜ |
| `AUDIT_SUBJECT_TYPE_LABELS` | `backend/app/shared/audit/actions.py:156` | 28 | ⬜ |
| `SEVERITY_LABELS` | `backend/app/notification/domain/models.py:27` | 3（P0/P1/P2） | ⬜ |
| `NOTIFICATION_KIND_LABELS` | `backend/app/notification/domain/models.py:59` | 5 | ✅ #4 |
| `PERMISSION_LABELS` | `backend/app/identity/domain/permissions.py:13` | 30 | ✅ #3 |
| `SOURCE_LABELS` | `backend/app/agent/listener/prompt.py:18` | 10 | ⬜ |
| `SCHEDULE_LABELS` | `backend/app/system/domain/datasource.py:66` | 3 | ⬜ |
| `KIND_LABELS` | `backend/app/marketdata/application/sector_view.py:17` | 13 | ⬜ |
| `GROUP_LABELS` | `backend/app/shared/events/application/subscription.py:25` | 8 | ⬜ |

**规范**：

1. **label 映射放在枚举定义旁边**（同一个模块），不要另建 `labels.py`。理由：枚举加值时不用跨文件找。
2. **key 用枚举成员，不用字符串字面量**（`NotificationKind.RISK_ALERT`，不是 `"risk_alert"`）。这样拼错是编译错误。
3. **注释写分类**（`# market（行情）` / `# ---- 交易 ----`），一行一个 code。
4. **中文名说清「做了什么」，不是逐词翻译**。`place_order` → 「下单」不是「放置订单」；`admin.account.rename` → 「重命名股票账户」不是「管理.账户.重命名」。
5. **每个新 code 必须同时加一行 label**。加了 code 没加 label = CI 红（对已覆盖的四类）。

## 3. 前端：`Record<Union, string>` 而不是 `Record<string, string>`

### 3.1 为什么

```ts
// ✅ 漏一个 key 编译就红
export const AGENT_STATUS_LABEL: Record<AgentStatus, string> = {
  active: "活跃", paused: "暂停", disabled: "停用",
};

// ❌ 什么都收，漏了不报错，拼错也不报错
const STATUS_LABEL: Record<string, string> = { ... };
```

`Record<Union, string>` 由 TypeScript 保证**全集**：`AgentStatus` 加一个成员，这里立刻报缺。

### 3.2 现有导出（`frontend/src/lib/labels.ts`，478 行：20 个 `export type` + 32 个 `export const` + 3 个 `export function`）

| 常量 | 行 | 类型 |
|---|---|---|
| `AGENT_STATUS_LABEL` | 133 | `Record<AgentStatus, string>` ✅ |
| `AGENT_DELETED_LABEL` | 140 | `string`（常量，非映射） |
| `ADMIN_ROLE_LABEL` | 150 | `Record<AdminRole, string>` ✅（审计 `E6` 新增） |
| `adminRoleLabel(role)` | 158 | 函数，`labelOf(ADMIN_ROLE_LABEL, role)` |
| `WAKE_STATUS_LABEL` | 162 | `Record<WakeStatus, string>` ✅ |
| `RUN_STATE_LABEL` | 172 | ✅ |
| `WAKE_OUTCOME_LABEL` | 184 | ✅ |
| `ACCESS_LEVEL_LABEL` | 193 | ✅ |
| `TASK_KIND_LABEL` | 198 | ✅ |
| `TASK_TRIGGER_LABEL` | 204 | ✅ |
| `SEVERITY_LABEL` | 209 | ✅ |
| `AUDIT_ACTOR_LABEL` | 215 | ✅ |
| `AUDIT_RESULT_LABEL` | 222 | ✅ |
| `AUDIT_SUBJECT_LABEL` | 228 | ✅ |
| `EVENT_SUBJECT_LABEL` | 262 | ✅ + 断言 #5 |
| `LIVENESS_LABEL` | 277 | ✅ |
| `APIKEY_STATUS_LABEL` | 283 | ✅ |
| `PLAN_STATUS_LABEL` | 288 | ✅ |
| `ACTIVITY_CATEGORY_LABEL` | 298 | ✅ |
| `AGENDA_KIND_LABEL` | 315 | ✅ |
| `AGENDA_STATUS_LABEL` | 326 | ✅ |
| `AGENT_OUTPUT_KIND_LABEL` | 336 | ✅ |
| `CONTEST_STATUS_LABEL` | 342 | ✅ |
| `ENTRY_STATUS_LABEL` | 353 | ✅ + 断言 #5 |
| `STRATEGY_SOURCE_LABEL` | 369 | ✅ |
| `STRATEGY_AGENT_MINE_LABEL` / `STRATEGY_AGENT_OTHERS_LABEL` | 379 / 380 | 常量 |
| `SHARED_BADGE` / `PRIVATE_BADGE` | 383 / 384 | 常量 |
| `STRATEGY_STATUS_LABEL` | 386 | ✅ |
| `DATA_HEALTH_LABEL` | 397 | ✅ |
| `REPAIR_KIND_LABEL` | 406 | ✅ |
| `DATA_SOURCE_LABEL` | 429 | ✅ |
| `labelOf<T>` | 445 | 兜底函数 |
| `formatOrigin` | 472 | 开放值域 |

**类型定义齐全**（`AGENT_STATUS_LABEL` 的 `AgentStatus` 等联合类型在 `frontend/src/lib/types.ts`）。

### 3.3 未知值兜底

`frontend/src/lib/labels.ts:445`

```ts
export function labelOf<T extends string>(map: Record<T, string>, value: T | string): string {
  return map[value as T] ?? value;
}
```

**规范**：

| 规则 | 说明 |
|---|---|
| **未知值原样返回** | 不显示 `undefined`、不显示「未知」、不显示空 |
| 理由 | 后端新加一个状态时，界面直接露出原始 code——**看到就知道该补哪一行**，比空白好排查（`labels.ts:439-444` 注释） |
| **必须走 `labelOf`** | 禁止 `map[value]`（可能是 `undefined`）、禁止 `map[value] || "未知"` |
| 开放值域用 `Record<string, string>` | **仅当值域真的开放**（如 `origin` 的 `human:<id>`），且必须配 `formatOrigin` 这类「翻译已知部分 + 原样带出未知部分」的函数 |

### 3.4 原始 code 保留

**规范**：原始 code **不删除**，放在 `title` 属性或小字里。

现成范例：`backend/app/notification/domain/models.py:58` 注释「界面只显示这个，原始 code 以小字保留」；`frontend/src/pages/CapitalPage.tsx:50` 的 `TRANSFER_LABEL`（`Record<TransferKind, string>` 正确写法）。

**为什么**：用户报障说「风控预警」，你得能反查到是 `risk_alert` 还是 `risk.anomaly_pause`。没有原始 code，客服要靠猜。

## 4. 两处各定义一份的残留清单

### 4.1 已修（审计 `E1`–`E6`，`967a6fc` 落地）

| 审计 | 位置 | 修法 |
|---|---|---|
| `E1` | `frontend/src/pages/admin/AdminDashboardPage.tsx` | 删本地 `CONTEST_STATUS_LABEL`（**键全是错的**，且退化成 `Record<string,string>`），改用 `labels.ts` |
| `E2` | `frontend/src/pages/admin/AdminContestsPage.tsx` | 删重复 `STATUS_LABEL` |
| `E3` | `frontend/src/pages/AccountDetailPage.tsx` | 删本地 agent 状态表，统一 `AGENT_STATUS_LABEL` |
| `E4` | `frontend/src/pages/AgentDetailPage.tsx` | 同上 |
| `E5` | `frontend/src/pages/admin/AdminStrategyPage.tsx` | 删本地 `SOURCE_LABEL` / `STATUS_LABEL`，统一 `STRATEGY_SOURCE_LABEL` / `STRATEGY_STATUS_LABEL` |
| `E6` | `frontend/src/pages/admin/AdminAdminsPage.tsx` + `frontend/src/components/admin/admin-layout.tsx` | 两份 `ROLE_LABEL` 措辞不同（「超管」vs「超级管理员」），统一 `adminRoleLabel()`；`labels.ts` 新增 `AdminRole` 类型 + `ADMIN_ROLE_LABEL`（超级管理员 / 运营 / 分析员 / 只读） |

### 4.2 未修（本片只登记）

| # | 位置 | 现状 | 正确来源 |
|---|---|---|---|
| 1 | `frontend/src/pages/admin/AdminRiskPage.tsx:53` | `KIND_LABEL: Record<string, string>` | 后端 `KIND_LABELS`（`marketdata/application/sector_view.py:17`）需要前端对应 —— ⬜ **`labels.ts` 里还没有** |
| 2 | `frontend/src/pages/AgentsPage.tsx:43` | `AUTO_LEVEL_LABEL: Record<string, string>` | ⬜ **`labels.ts` 里还没有 `AUTO_LEVEL_LABEL`**，应新增 |
| 3 | `frontend/src/pages/admin/AdminDatasourcesPage.tsx:57` | `HEALTH_LABEL: Record<string, string>` | `DATA_HEALTH_LABEL`（`labels.ts:377`） |
| 4 | `frontend/src/pages/admin/AdminDatasourcesPage.tsx:48` | `PARAM_LABELS: Record<DatasourceParam, string>` | 类型正确，但约定是「所有 label 表进 `labels.ts`」——需评估是否值得搬（只有一处用） |
| 5 | `frontend/src/pages/NewsPage.tsx:37` | `SOURCE_META`（label + 颜色混在一起） | ⬜ 应拆：label 进 `labels.ts`，颜色留页面 |
| 6 | `frontend/src/components/chat/message-blocks.tsx:86` | `SIDE_LABEL: Record<string, string>` | 订单方向，与 `orders-table.tsx` 重复 |
| 7 | `frontend/src/components/chat/message-blocks.tsx:91` | `STATUS_LABEL: Record<string, string>` | 订单状态，与 `orders-table.tsx:20` 重复 |
| 8 | `frontend/src/components/portfolio/orders-table.tsx:20` | `STATUS_LABEL: Record<OrderStatus, string>` | 类型正确，但**不在 `labels.ts`**，与 `message-blocks.tsx` 两份 |
| 9 | `frontend/src/components/market/news-mini-card.tsx:13` | `SOURCE_LABEL: Record<string, string>` | 与 `NewsPage.tsx` 的 `SOURCE_META` 两份 |
| 10 | `frontend/src/components/market/stock-detail.tsx:45` | `BOARD_LABEL: Record<string, string>` | 板块类型 |
| 11 | `frontend/src/components/arena/contest-info.tsx:8,15,22,29` | `STATUS_TEXT` / `STATUS_CLASS` / `DURATION_TEXT` / `ELIGIBILITY_TEXT` | `CONTEST_STATUS_LABEL` 等 |

**统计（合并 `967a6fc` 后实测）**：**11 处残留**，其中 **10 处是重复定义**、**2 处（#1 #2）是 `labels.ts` 真的缺**。

**为什么还留着**：`labels.ts` 已经 478 行、55 个导出，再往里塞会变成杂物间。**新规范是「一个域一个文件」**（`labels.ts` 是 shared 的；`labels/market.ts`、`labels/admin.ts` 是后续切片的拆法）。在拆之前，**新增 label 一律进 `labels.ts`**，不要复制到页面里。

**迁移方案**（后续切片）：

1. `labels.ts` 补 `AUTO_LEVEL_LABEL` / `SECTOR_KIND_LABEL` / `ORDER_SIDE_LABEL` / `ORDER_STATUS_LABEL`。
2. 11 处删除本地定义，改 import。
3. `test_labels_inventory.py` 加第 6 层：扫 `frontend/src/pages/**` 与 `frontend/src/components/**`，出现 `Record<string, string>` 且变量名以 `_LABEL` 结尾就失败。**这条是唯一能把「顺手又写一份」挡在评审前的门闸**——第 1–5 层只比「有没有漏」，比不了「有没有重复」。

## 5. 判定方式

**写代码时**：

1. 我要显示的值是**枚举**吗？→ 是 → 去 `labels.ts` 找。找不到 → **先在 `labels.ts` 加**，不要在页面里写。
2. 加的那一行，key 是**联合类型的成员**吗？→ 类型是 `Record<string, string>` → 先补联合类型。
3. 页面上会显示 `undefined` / 空 / 「未知」吗？→ 会 → 改成 `labelOf(MAP, value)`。

**代码评审时**：

```bash
# 页面里还在自己定义 label 吗
grep -rn "Record<string, string>" frontend/src/pages frontend/src/components

# 还在 map[value] 裸取吗
grep -rn "LABEL\[" frontend/src/pages frontend/src/components
```

两条都必须为空。

## 6. 本规范由什么保证

| 规范 | 现状 | 应该写成什么 |
|---|---|---|
| 四类 code 有全集断言 | ✅ `backend/tests/test_labels_inventory.py`（11 个测试） | 保持 |
| 前端事件目录与后端一致 | ✅ 同文件 #5 | 保持 |
| 页面不重复定义 label | ⬜ 11 处 | `test_labels_inventory.py` 加第 6 层：扫 `pages/**` 的 `*_LABEL` 定义 |
| 不用 `Record<string,string>` | ⬜ 8 处 | 同上 |
| 不裸取 `MAP[value]` | ⬜ | 同上 |
| 未知值原样返回 | ⬜ | ESLint 禁 `MAP[value] ||`，只许 `labelOf` |
| 原始 code 保留在 `title` | ⬜ | 代码评审清单（[frontend-integration-checklist](frontend-integration-checklist.md)） |

现在**唯一**生效的强制点是「后端四个映射 + 前端两个枚举」。其余全是待实现。
