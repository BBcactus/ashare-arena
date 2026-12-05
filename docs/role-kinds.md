---
title: 角色类型与非交易硬闸
aliases: [Role Kind, 角色类型, 非交易角色, role.trading_disabled, strategy.config]
status: implemented
updated: 2026-12-06
tags: [doc/reference, domain/strategy, domain/identity, domain/trading]
code_anchor: [backend/app/strategy/domain/role_profile.py, backend/app/shared/kernel/capabilities.py, backend/app/agent/domain/tool_capabilities.py, backend/alembic/versions/20261227_role_kind.py]
---

# 角色类型与非交易硬闸（item 111 / S2）

> 「角色」过去只是**交易授权模板**：mandate + 打法白名单，20 个预设全是交易风格。
> 要让研究 / 风控 / 复盘类 agent 进竞技场，只加个标签等于只改了提示词——agent 照样能下单。
> 本片把「这个角色能不能交易」变成**数据库里可判定的事实**，并在用例最外层、
> 提示词按同一份判据生效。~~工具清单~~ 这一层已在 item 436（工具全放开 · S1）下线：
> 所有 MCP 工具对所有 agent 可见，「看得见」不再等于「放得开」。
>
> 提案与切片计划见 [proposal-agent-collaboration](proposal-agent-collaboration.md) §4；
> S1（成本计量与三级硬闸）见 [cost-budget](cost-budget.md)。

---

## 一、四个角色类型（`role.kind`）

| kind | 中文 | 会不会交易 | 典型产出 | 预设 |
|---|---|---|---|---|
| `trading` | 交易 | 会（默认） | 方向 / 仓位 / 理由 / 止损 | 存量 20 个（4 基础 + 11 游资 + 5 基金经理） |
| `research` | 研究 | 不会 | 可被别人执行的结论（标的 / 逻辑 / 催化 / 证伪 / 证据） | 研报挖掘 |
| `risk` | 风控 | 不会 | 风险判断与建议动作（提醒 / 减仓 / 清仓 + 触发条件） | 风控调研 |
| `review` | 复盘 | 不会 | 复盘笔记（今日操作 / 得失 / 明日计划） | 盘后复盘 |

- **取值就这四个**（`ROLE_KINDS`），新增要同时改迁移、默认档案与 prompt 文案——不做「自定义 kind」，
  因为每个 kind 都对应一套默认能力、运行预算和输出契约，没有实现的分支只会变成假标签。
- **存量行为不变**：迁移 `20261227_role_kind` 把已有行一律回填 `kind='trading'`、
  `trading_enabled=true`、`capabilities=["*"]`，并补上交易档案；升级瞬间没有任何 agent 被新闸门挡。
- **省略即 trading**：`build_role()` 收到 `kind=None/""` 走历史默认；只有显式写 `research/risk/review`
  才是非交易角色。

## 二、能力词表（`role.capabilities`）

| 能力 | 覆盖什么 |
|---|---|
| `*` | 全量（交易角色的默认值）。**不覆盖 `strategy.config`**——见下方「owner 配置面」 |
| `market.read` | 行情 / 涨跌停池 / 龙虎榜 / 板块 / 新闻 / 情绪 / 竞价… |
| `account.read` | 账户 / 持仓 / 委托 / 成交 / 资金流水 / 风控状态 / whoami |
| `trading.write` | `order_place` / `order_cancel` |
| `strategy.read` | 计划 / 笔记 / 议程 / 订阅 / 赛事查询 |
| `strategy.write` | 桌台 / 计划 / 笔记 / 自选 / 事件 / 订阅 / 报名 / 任务回执 |
| `strategy.config` | **owner 配置面**（17 个工具）：角色写 4 / 打法写 4 / 比赛 7 / 派活 `task_assign` / 本金池 `capital_pool_get`。item 436（工具全放开 · S1）后这 17 个工具**对所有 agent 可见**，`strategy.config` 只保留在能力词表里、不再当可见性闸门。角色/打法的**目录读**（`role_list`/`role_get`/`playbook_list`/`playbook_get`）归 `strategy.read` |

- 词表定义在 **`backend/app/shared/kernel/capabilities.py`**，不是 strategy 域。理由：strategy 写角色、
  identity 透传给 agent、trading 在用例层判定，三方共用一份常量；任何一方自建一份词表，
  拼写漂移就会让闸门**静默失效**（判定方认不出写方的词，等于放行）。
- `can_trade(capabilities, trading_enabled)` 是唯一的交易判据：**开关与能力是「与」关系**，
  两个都满足才放行。`/agent/me`、`place_order` 都调它（MCP `tools/list` 自 item 436 起不再过滤）。
- 未知能力在写入时 400 `strategy.role.invalid_capability`（不静默忽略，否则打错一个字就变成「没这个权限」）。

### owner 配置面（item 274 片4）

- **为什么不放进 `*`**：交易角色的默认能力就是 `*`，配置面若被 `*` 通则分层永远不生效。
  当时的可见性判据是 `has_explicit_capability()`——`strategy.config` 必须**字面写着**才算有；
  `CAPABILITIES_NOT_IMPLIED_BY_ALL` 就是这条例外的登记处。item 436 后**没有闸门再读它**
  （工具全可见），归一化规则仍保留，别删常量。
- **归一化保留例外**：`["*", "strategy.config"]` 不会被压成 `["*"]`（其余细项照旧被 `*` 压掉）。
- **怎么开**（item 274 片5 起有单 agent 入口）：两条路二选一——
  1. **单个 agent**（推荐）：后台 Agent 详情 →「工具」tab 打开「owner 配置面」开关，或直接调
     `PATCH /api/v1/admin/agents/{id}/capabilities`，body `{"capabilities_override": [...]}`。
     写入 agent 表的 `capabilities_override`（jsonb，可空）：**null = 跟随角色**；数组 = 整份替换角色能力。
     关掉开关时若这个数组恰好等于角色能力，会写回 null，不留一份「和角色一样」的死覆盖。
  2. **整个角色**：改角色 capabilities（`PUT /api/v1/strategy/roles/{name}`，MCP `role_update` 同样可用，
     但它本身也是配置面工具，item 436 后对所有 agent 可见、直接可调）。例如 `["*", "strategy.config"]`。
  读路径（`/agent/me`、`place_order`）统一走
  `effective_capabilities(role_capabilities, override)`：**覆盖优先，null 回落角色**。
  单个 agent 覆盖只影响 `can_trade` 判据，不再影响工具可见面（item 436 起全量可见）。
- **默认可见面**（item 436 · S1 后）：所有角色都是**全部 85 个已注册工具**——工具清单过滤整层下线，
  `strategy.config` 与 `trading_enabled` 都不再决定「看不看得见」。能力词表本身保留，
  `can_trade` 仍是下单闸门的唯一判据。展示用的分组只是 prompt/前端的分栏，不构成权限。

## 三、两道闸（从外到内，同一份判据）

1. **提示词（说不说）**：listener 的 system prompt 按 kind 分支。非交易 agent 不再自称
   「交易 agent」，不写 held/full 下单话术，改为声明「你的角色不参与交易 +
   `role.trading_disabled`」，并把 `output_contract` 的交付要求写进去。
   工具清单段对非交易角色也是**全量**，但会明说「工具全可见，能不能开仓由角色闸门判」，
   少走弯路的责任留在这一段。
2. **用例层（做不做得了）**：`place_order` 的最外层（`ensure_not_killed` 之前）读
   `agent.role → role.kind/trading_enabled/capabilities`，非交易角色开仓直接
   `403 role.trading_disabled`。**owner full 也拒**——角色类型不是 owner 可以放宽的开关，
   要交易就换交易类角色。REST 与 MCP 走同一条用例，所以**换掉 MCP 直接打 REST 一样被拒**。

> 顺序是有意的：**提示词是让人（agent）少走弯路，用例层才是拦得住。**
> 过去还有一层「工具清单让它看不见」，item 436（工具全放开 · S1）把它删了——
> 看得见不等于放得开，隐藏工具只会让 agent 以为自己缺能力、转而要求 owner 开通。
> 任何一层单独存在都不算实现。

## 四、撤单与平仓为什么放行

- **撤单**：`cancel_order` 不经过 `place_order`，角色闸门管不到也不该管。撤单只会**减少**风险敞口。
- **平仓（SELL）放行**：闸门只拦 `side=buy`。让非交易角色连卖出都做不了，等于在行情崩的时候
  把已有持仓焊死——「不留裸仓」优先于「角色不交易」。非交易角色的 mandate 仍按原样生效
  （预设给了 0.01 / 日亏 1% / 每日 0 笔，但它本来也没账户绑定）。
- 反过来，**买入一定拒**：这是本片的 done-means，也是 `role.trading_disabled` 的唯一触发面。

## 五、换角色/改 kind 的语义

- `UpdateRole.execute` 里 `kind` 变了且调用方**没显式传** `capabilities / trading_enabled / budget /
  run_profile / output_contract` 时，这几项走**新 kind 的默认档案**，不沿用旧的。
  否则 `trading → research` 会把 `capabilities=["*"]` 和 `trading_enabled=true` 一起带过去，
  听起来改了类型、实际还是交易角色。
- 显式传了就按传的来；非交易 kind 传 `trading_enabled=true` 直接 400
  `strategy.role.invalid_trading_enabled`（配置自相矛盾，不静默改成 false）。
- 角色行被删 / agent 引用了不存在的角色名时，仓储返回 `None`，闸门**按历史行为放行**（不是 fail closed）：
  角色是授权模板，删角色不该让存量 agent 在升级后突然不能交易。真正的禁交易只有
  `trading_enabled=false` 这条显式配置。

## 六、档案三件套（S3 的输入）

`budget` / `run_profile` / `output_contract` 都是 JSONB。S2 只落字段、默认值与校验，
**不执行**（执行归 S3 的编排层）。

```jsonc
// run_profile（交易角色）
{"run_timeout_seconds": 900, "max_wakes_per_day": 96,
 "max_run_tokens": null, "checkpoint_required": false, "resume_limit": 0, "model": null}

// 研究角色
{"run_timeout_seconds": 3600, "max_wakes_per_day": 24, "max_run_tokens": 23,
 "checkpoint_required": false, "resume_limit": 1, "model": null}
// 风控：1800s / 24 次；复盘：7200s / 12 次 / checkpoint_required=true / resume_limit 缺省 0
```

| kind | budget 默认 | output_contract.deliverable | sections |
|---|---|---|---|
| trading | `{}`（沿用 S1 的 agent 级预算） | `trade_decision` | 方向 / 仓位 / 理由 / 止损 |
| research | `{max_tokens_per_day: 20000000}` | `research_report` | 结论 / 证据 / 反证 / 跟踪项 |
| risk | `{max_tokens_per_day: 10000000}` | `risk_memo` | 风险点 / 触发条件 / 建议动作 / 证据 |
| review | `{max_tokens_per_day: 20000000}` | `review_note` | 今日操作 / 得失 / 明日计划 / 证据 |

- 键的语义（S3 按这个读）：`run_timeout_seconds` 单轮墙钟上限；`max_wakes_per_day` 每日唤醒上限；
  `max_run_tokens` 单轮 token 上限（`null` = 用 agent 级默认）；`checkpoint_required` 是否必须落中间检查点；
  `resume_limit` 失败后允许续跑次数；`model` 指定模型（`null` = 用全局默认）。
- 校验策略：**已知键校验类型、未知键保留**（前向兼容：S3 加键不需要改 S2 的校验），
  缺失键用默认档案补齐。
- 交易角色的 `budget` 保持 `{}`：S1 的三级硬闸（run / agent 日 / room 日）在 `wake_policy` 与
  事件层，不在角色上；角色只放「这个角色的运行档案」，不复制一套预算。

## 七、3 个非交易预设

| 角色 | kind | 订阅（预设） | 说明 |
|---|---|---|---|
| 研报挖掘 | research | `market.news_flash` / `market.sector_surge` / `market.zt_pool_final` | 看公告、板块异动、涨停池定版后写「可执行结论」 |
| 风控调研 | risk | `market.limit_down` / `market.limit_up` / `trading.order_rejected` / `risk.take_profit` | 盯跌停、异动、拒单与止盈提醒，出风险备忘 |
| 盘后复盘 | review | `market.zt_pool_final` / `market.limit_up` / `trading.order_filled` / `trading.order_rejected` | 收盘定版后对着成交与拒单写复盘 |

- 三个都不绑打法（`allowed_playbooks=[]`）：没有可执行的交易动作，绑打法只会误导。
- mandate 取最小值（比例 0.01、每日 0 笔）——`Mandate` 校验要求比例在 (0,1]，不能写 0 表达「禁交易」，
  真正的禁交易是 `trading_enabled=false`。
- 预设订阅**只订 P1+**：P0（日亏熔断 / 越权 / 止损 / kill_switch）由平台按安全底线统一附加，
  预设剪不掉它，也不该在预设里重复登记（`test_preset_priority_is_bounded_by_severity_scale` 守着）。
- 与历史迁移的关系：3 个新预设**只进 seed**，不进任何历史迁移；老库启动期 `seed_presets()`
  （`ON CONFLICT DO NOTHING`）会补齐，新库同样走启动期 seed。`test_preset_roles_16_migration_matches_seed`
  断言「迁移没覆盖的角色正好是这 3 个」，防止以后又漏同步却不自知。

## 八、迁移

`backend/alembic/versions/20261227_role_kind.py`（`down_revision=20261226_run_token_usage`）：

- `ADD COLUMN kind text NOT NULL DEFAULT 'trading'`
- `ADD COLUMN capabilities jsonb NOT NULL DEFAULT '["*"]'::jsonb`
- `ADD COLUMN trading_enabled boolean NOT NULL DEFAULT true`
- `ADD COLUMN budget / run_profile / output_contract jsonb NOT NULL DEFAULT '{}'::jsonb`
- `UPDATE role SET run_profile=…, output_contract=… WHERE kind='trading'`（存量行补交易档案）
- `downgrade` 逆序 drop 六列；已在开发库实跑 upgrade → downgrade → upgrade 往返。

服务端默认值刻意取「历史行为」（`trading_enabled=true` / `capabilities=["*"]`）：
**宁可在 S2 放过，也不要在升级瞬间把某个存量 agent 关在门外。**

## 九、已知限制 / 留给 S3

- **S3 已落地（item 111 切片 3）**：`run_timeout_seconds` / `resume_limit` / `checkpoint_required`
  经 `/wakes/claim` 回执下发到 listener（交易档 900s、研究 3600s、复盘 7200s；下发值夹在平台
  `agent_wake` 分档内），超时记 `partial` + 断点 + 最多续跑 1 次，心跳带 `run_tokens` 写
  `run_record.token_live`。见 [agent-listener](agent-listener.md) §7.1.4。
- **仍未接线**：`max_wakes_per_day`（发给/频率仍走订阅 budget）、`max_run_tokens`（单 run 硬闸仍读订阅
  `budget_max_run_tokens`）、`model`（CLI 模型覆盖）。`output_contract` 仍只进 prompt，未做交付物校验。
- 前端只加了新字段（`/strategy/roles` 响应加而不减），没有做按 kind 分组的 UI 与「禁交易」徽标。
- `/agent/me` 新增 `role_kind / trading_enabled / capabilities / budget / run_profile / output_contract`
  六个字段，listener 需要升级到带分支的版本才会用它们；旧 listener 照旧按交易 agent 说话，
  但**下单仍会被用例层拒**（提示词不是闸门）。
- 工具可见性过滤已下线（item 436 · S1）：`order_place` 对非交易角色也可见，硬调仍被用例层拒，
  返回 `role.trading_disabled`——让 agent 知道原因，而不是以为工具不存在。
