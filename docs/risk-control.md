---
title: 风控引擎
aliases: [Risk Control, 风控]
status: stable
updated: 2026-12-26
tags: [doc/reference, domain/trading]
code_anchor: [backend/app/trading]
---

# 风控引擎（Risk Control）

> 「执行归风控」的落地。**真实世界的风控是三层**：交易所规则（硬约束，不可配置）+ 券商风控（硬约束，不可配置）+ 平台自设风控（可配置）。
> 本文件讲**平台风控层**（授权/限额/熔断/闸门）；交易所规则层见 `trading-rules-reference.md`，下单前置 7 项见 `trading-engine.md` §三。
> 设计参照早期风控实现（`risk.py`、`settings.py`、`identity.py`、`signals.py`）。

---

## 一、风控三层（真实世界视角）

| 层 | 谁定 | 可配置 | 内容 | 落地位置 |
|---|---|---|---|---|
| 1. 交易所规则 | 上交所/深交所/北交所 | **否（写死）** | 涨跌停价、价格笼子、申报单位、临时停牌、T+1 | `trading-rules-reference.md` |
| 2. 券商风控 | 券商 | **否（写死）** | 资金/持仓可用性、账户归属、禁止裸卖空（A股无卖空） | 下单前置 §二 |
| 3. 平台风控 | **平台/角色** | **是** | Role mandate 授权、熔断、初始配额；限额与四闸门**不建设**（§四/§六） | 本文件 |

> 铁律：**前两层拒单是「市场不接」，第三层拒单是「平台不授权」**，两者都要在 audit_log 里区分记录（`scope` 分别 `market` / `broker` / `platform`），不能让 agent 分不清是规则不允许还是自己越权。

---

## 二、下单前置 7 项（`risk.check_order`）

已在 `trading-engine.md` §三 详述，这里只列「三项分层」的归类：

| 序 | 检查 | 属于哪层 | 拒单码 |
|---|---|---|---|
| 1 | side 合法 | 券商 | `risk.bad_side` |
| 2 | 账户归属 | 券商 | `account.not_found`(404) |
| 3 | 代码存在 | 券商 | `stock.not_found`(404) |
| 4 | 申报单位 | 交易所 | `risk.bad_qty` |
| 5 | 行情新鲜 | 券商 | `quote.missing` / `quote.stale` |
| 6 | 涨跌停 + 价格笼子 | 交易所 | `risk.price_out_of_cage` |
| 7 | 资金/持仓 | 券商 | `risk.insufficient_cash` / `risk.insufficient_position` |

> 第 6 项是**两道校验合一**：主板只查涨跌停区间；科创/创业先查涨跌停区间再∩价格笼子（`[卖出基准×0.98, 买入基准×1.02]`），见 `trading-rules-reference.md` §2/§3。

**分层落库（实现现状）**：拒单时 `audit_log.result='rejected'`，`detail.scope` 记 `market` / `broker` / `platform`，与 `detail.error`（拒单码）并列，agent 一眼分清「市场不接」还是「平台不授权」。映射在 `backend/app/trading/domain/rejections.py::scope_of()`：

| scope | 拒单码 |
|---|---|
| `market` | `risk.bad_qty`、`risk.price_out_of_cage` |
| `platform` | `risk.mandate.*`、`risk.breaker.*`、`risk.frozen*`、`risk.held_*`（held 会话三道闸） |
| `broker`（兜底） | 其余（`risk.bad_side` / `risk.bad_price` / `quote.*` / `stock.not_found` / `account.*` / `risk.insufficient_*`） |

> 未知码按 `broker` 归类——宁可说「市场不接」，也不要把规则问题误报成 agent 越权。

---

## 三、账户 mandate（授权对象，平台风控的根）

每个**证券账户**有一个 **mandate（授权书）**，是**代码可校验的授权对象**，越权直接拒单。
item 275 把这几档从 `role` / `agent` 下沉到 `capital_account`（`docs/design/account-level-config.md`）：
同一 agent 可以管多个账户，每个账户有自己的上限；`agent.mandate` 四列从此只是**开户模板**，
运行时不再读——下单只认 `account.rules.mandate`。

| 字段（`AccountRules`） | 默认 | 含义 | 越权处理 |
|---|---|---|---|
| `mandate.max_position_pct` | 0.20（20%） | 单票仓位上限，**ratio**（0.20 = 20%） | 拒单 `risk.mandate.position` |
| `mandate.max_gross_pct` | 1.00（100%） | 总仓位上限，**ratio**（1.00 = 100%） | 拒单 `risk.mandate.gross` |
| `mandate.max_daily_loss_pct` | 0.03（3%） | 单日最大亏损，**ratio**（0.03 = 3%），触及即熔断当日禁新仓 | 拒单 + 熔断 |
| `mandate.max_trades_per_day` | 5 | 单日最大下单笔数（**整数笔数**，不是 ratio） | 拒单 `risk.mandate.trades` |
| `allowed_boards` | `{main}` | 允许买入的板块（main/gem/star/bse） | 拒单 `risk.mandate.board` |
| `allowed_playbooks` | `[]` | 允许的打法 key；空 = 不限 | 拒单 `risk.mandate.playbook` |
| `forbidden` | `[]` | 打法 key 黑名单（与 role/playbook 的 `forbidden` 同口径） | 拒单 `risk.mandate.forbidden` |

> `role.horizon`（持股周期）仍是角色上「提示不硬拒」的字段，不随 mandate 下沉。

> **单位统一为 ratio**：三档 `*_pct` 一律传小数比例（`0.03` = 3%、`0.20` = 20%、`1.00` = 100%），不是百分数 3/20/100；`/agent/me` 的 `mandate` 与 `account_query(...).fact.rules.mandate` 回显同一 ratio 口径。`max_trades_per_day` 是整数笔数，不是比例。

> **越权拒单不是 bug，是特性**。agent 试越权时，返回明确的 `risk.mandate.*` 码 + 它在 mandate 里的现值，让 agent 知道自己超了什么，而不是黑盒拒绝。

### 实现现状（2026-11-27）

全部七项已在下单路径生效（`risk.mandate.board` / `playbook` / `forbidden` 从「预留码」变成真闸门）：

- **四档**：`backend/app/trading/domain/mandate.py` 纯函数（`MandateLimits` / `equity_snapshot` /
  `check_mandate` + 四个单项函数），`place_order` 在「资金/持仓检查之后、入队之前」调用，
  拒单时 `audit_log.detail.scope="platform"`。`limits` 现在固定取 `account.rules.mandate`——
  agent 的 mandate 列只是开户模板，**运行时不读**（item 275 S2，`place_order` 的 `mandate` 入参已删）。
- **板块 + 打法**：`account_rules.check_account_rules(rules, side=, code=, playbook=)` 纯函数，
  **只拦 BUY**（卖出永远放行，避免规则收紧把已有仓位锁成裸仓）。板块用
  `shared/kernel/trading_rules.board_of(code)`，不看 `securities.board`（那是细分行业）。
  打法取**账户主打法优先、agent 主打法兜底**（item 275 D2）：
  `capital_account.playbook_id → playbook.key`（`TradingRepository.playbook_key_by_id`），
  为空才回退 `agent.playbook_id → playbook.key`（`agent_playbook_key`）。订单与 MCP 面都不携带
  playbook，能表达「这张单按什么打法下」的只有账户/agent 的主打法；账户配了白名单但拿不到打法时
  **fail-closed 拒**（否则白名单对「没绑主打法的 agent」形同虚设）。**账户设了但打法行已删时不回退**
  agent 打法，同样按「没有关联打法」拒——否则删打法会悄悄换成另一套策略。
  只想配黑名单时，脚本单（无 agent / 无打法）照常放行——没有打法就没有越权。
- **行为变更（发布须知）**：迁移把存量账户 `allowed_boards` 回填为 `{main}`，上线后
  **创业板 / 科创板 / 北交所买入会被 `risk.mandate.board` 拒**，需按账户批量放开。
- **存量放开入口**：`PATCH /api/v1/admin/accounts/{id}/rules`（权限点 `account:account:write`），
  body 里 `max_position_pct / max_gross_pct / max_daily_loss_pct / max_trades_per_day /
  allowed_boards / allowed_playbooks / forbidden` 全部可选——传了就改、没传不动，`[]` 是显式清空。
  写 `AccountRules` 并落审计 `admin.account.rules`（detail 带 before/after）。这是 S3 之后
  「一键放开存量账户板块」的唯一入口，不需要直接改库。
- **新建账户的规则来源（S3）**：个人户 `role_name` 对应角色的 mandate / 打法 / 禁买回填，
  板块默认 `{main}`；比赛户按 `contest.params`（四档同名键 + `allow_boards` + `forbidden`）
  在建户时落快照，赛后不再随赛制变动（`UpdateContest` 对已有报名的比赛拒绝改四档/板块）。
  账户一旦建好，分配资金不会重置规则。
- **还没做**：`forbidden` 目前只按「打法 key 黑名单」判定，个股 / ST / 次新这类**标的禁买池没有实现**；
  `PulseEngine` 盘中日亏巡检仍按 agent mandate 口径（账户维度的巡检在后续切片）。

### 读路径与 prompt 口径（S4）

- **优先级固定为「账户规则 > `agent.mandate` > `Settings` 默认」**（设计稿 §7.1）：
  - mandate 四档取该 agent **默认账户**（`agent_account_binding.is_default=true`；没有默认则取第一条
    active 绑定）的 `rules.mandate`；**无任何账户绑定**才回退 `agent.mandate` → `Settings`。
  - `allowed_playbooks` / `forbidden` 取默认账户 rules；账户这两项为空时回退 role profile
    （item 261 的软描述），不把「未配」当成「禁止」。
  - `allowed_boards` 取默认账户 `rules.allowed_boards`；**无绑定 / 账户未配一律 `["main"]`
    （fail-closed）**，绝不回退成「全放开」。
  - 跨域取数走 identity 的 `AgentAccountRulesPort`（`backend/app/identity/infrastructure/account_rules.py`），
    adapter 用 `table()` 只读投影 `capital_account` + `agent_account_binding`，不 import trading 的 ORM。
    选投影而非复用 `SqlTradingRepository`：与 `SqlRoleCatalog` / events directory 同口径，避免 identity
    依赖 trading 的 ORM 会话边界（backend/CLAUDE.md §1 单向依赖）。
- **prompt 渲染**（`backend/app/agent/listener/prompt.py`）：`_role_description_lines` 在「允许打法」前
  输出「**允许板块**：主板 / 创业板 / 科创板 / 北交所」（按 `MARKET_LABELS` 取中文名；空 → 主板），
  打法白名单空 → 「不限」。板块/打法行只落 system 的 `role` 段（agent 会话内一次组装）；
  `who` 段只写身份与权限口径（板块数字不进 `who`），改板块/打法只发 `agent.config_changed`（S2a），
  不触发会话重建——重建判据是 `rebuild_key`，它不含这些文案。
- **账户主打法绑定**（item 275 D2）：`BindAccountPlaybook` 校验 agent 的 active 绑定 + 目标账户
  `allowed_playbooks` 白名单；owner 通道（`PUT /my/accounts/{id}/playbook`）不限绑定。白名单后续
  收紧**不清空**存量 `playbook_id`，下单时按上面的闸门拒单。
- **绑定硬校验**：`UpdateAgentProfile` 改主打法 / 附加打法时，`playbook.key` 必须在默认账户
  `allowed_playbooks` 白名单内（空数组 = 不限）；不在 → 403 `risk.mandate.playbook`，detail 带
  `playbook` / `playbook_id` / `allowed_playbooks`。**无账户绑定 / 未注入端口时跳过**（老 agent 不阻断）；
  role 侧 `allowed_playbooks` 仍只 warning，硬拦只在账户层。

> **没有「授权额度」这个基数**（2026-11-22 砍掉 `agent.capital`）：比例一律按账户权益
> `equity = cash + Σ(qty_total × last_price)` 算，真钱只有 `user_capital` 池与账户资金；
> 角色只定义打法 + 比例。

**落点**：`backend/app/trading/domain/mandate.py` 纯函数（`MandateLimits` / `equity_snapshot` /
`check_mandate` + 四个单项函数）；`place_order` 在「资金/持仓检查之后、入队之前」调用，
排在券商检查之后，拒单时 `audit_log.detail.scope="platform"`；
mandate 一律取**下单账户**的 `account.rules.mandate`（`place_order` 里已通过 `resolve_account`
拿到账户，零额外查询），**不看请求体 `agent_id`**（可伪造），也**不接受调用方传 mandate**
（S1 之前的 `mandate=` 入参已删，脚本/测试同样走账户规则，**没有旁路**）。

**公式**（`equity = cash + Σ(qty_total × last_price)`，同 `account-ledger.md` §五）：

| 检查 | 条件 | 边界 |
|---|---|---|
| 单票 | `(该股现有市值 + 本单金额) / equity > max_position_pct` | 严格 `>` |
| 总仓 | `(Σ持仓市值 + 本单金额) / equity > max_gross_pct` | 严格 `>` |
| 单日亏损 | `(day_start_equity − equity) / day_start_equity ≥ max_daily_loss_pct` | `>=`（触及即熔断） |
| 单日笔数 | `orders_today + 1 > max_trades_per_day` | 第 `max+1` 笔拒 |

**口径与判定**：

- **只拦买入**。卖出四个检查全放行——减仓在降低风险，止损通道必须一直通着。
  代价是 `max_trades_per_day` 语义变成「单日开仓次数」的上界（卖出也占额度但不被拒）。
  备选「只统计买入单」未采用：口径要能一句话说清，且「已入队订单」与 `oms_order` 一一对应、可审计。
- **笔数按已入队订单**：`submitted_at >= 当日 00:00`，submitted/partial/filled/cancelled 全算；
  拒单不入 `oms_order` 故天然不计；幂等命中在下单前返回，不重复计数。
- **日亏损用基准权益列**：`capital_account.day_start_equity` + `day_start_date`，
  由调度器每交易日 09:20 记录（`mandate-baseline`），首次买入再惰性补齐；
  只在「今天还没记过」时写，绝不覆盖。晚启动/首笔买入晚于 09:20 时基准就是首笔买入时点，
  这是一条已知盲区（不做历史推算，推算出来的数字没有可审计来源）。
- **缺数据 fail-closed**：有持仓但 `last_price <= 0` → 买入抛 `risk.mandate.equity_unpriced`（409），
  不把持仓当 0 估值；`equity <= 0` → `risk.mandate.equity_invalid`。卖出仍放行。
- **并发**：买入风控块先拿账户锁（`pg_try_advisory_xact_lock`，与 matcher 同一把），
  拿不到抛 `account.busy`（409）让 agent 重试；否则 count-then-insert 会一起放行。
  **已知边界（F5）**：同 key BUY 自然并发时后到者可能先撞账户 advisory 返回 409 `account.busy`
  （内部锁竞争、非业务拒单，agent 重试后返回 `duplicate=true`）；SELL 路径无此现象。
  **已知边界（F10）**：跨 side（SELL/BUY）同 key 并发时，BUY 在 `add_order` 撞唯一键后的
  rollback 可能丢掉本次已写的 `day_start_equity` 基准；`day_start_date` 保持 NULL，下一次 BUY
  会重新补基准（日亏损口径按该时刻起算，属可接受取舍）。

**已知限制**（不装看不见）：

- 未成交挂单不计入单票/总仓（只算已成交持仓）→ 多笔挂单可同时通过、成交后可能超限。
- `last_price` 只在成交时更新（无定时 mark-to-market）→ equity 是「最后成交价估值」，日亏损可能滞后。
- 本次只做**前置拒单**，没有生成 `risk.breaker.daily_loss` 熔断事件/当日禁新仓状态（§五 待补）。

---

## 四、限额风控（**不建设**，2026-11-22 决策）

> **不建设。** 平台不涉及真实交易，风控口径在**用户端**——每个 agent 的 `agent.mandate`
> （见 §三），由用户/管理员自己配（后台可编辑）。
> **管理端只做「初始配额」**：新建角色时 mandate 的默认值，存配置中心（group `risk`，
> scope `global`）。`POST /api/v1/strategy/roles` 不传 `mandate`、或只传部分字段时用它补齐；
> 传了的值照常校验（区间、整数、`max_position_pct <= max_gross_pct`）。**更新角色不套默认**
> ——更新是「改成什么就什么」，缺字段仍是错误。配置项不存在（空表）时用代码兜底常量
> `DEFAULT_MANDATE`（取 `seed.py` 20 个预设角色里最常见的一组）。

| 配置键 | 默认 | 含义 |
|---|---|---|
| `risk.default.max_position_pct` | `0.20` | 单票上限（占总资产） |
| `risk.default.max_gross_pct` | `0.60` | 总仓上限 |
| `risk.default.max_daily_loss_pct` | `0.03` | 日亏上限 |
| `risk.default.max_trades_per_day` | `8` | 每日最多笔数 |

下面这张是当初调研的**单账户口径**，保留仅供参考，**本平台不实现**——冷却时间、
股价区间、排除 ST、最大持仓只数、开仓时段这类平台级实时拦截都不做（要做也是用户端在自己的
agent 上做）。其中 `autoexec_enabled` 是例外：它是 `agent` 表的一列，已落地成真总开关，
见 §五·补三，不在这张「不建设」表的范围内：

| 配置 | 默认 | 含义 |
|---|---|---|
| `auto_trade_enabled` | false | 允许自动下单 |
| `mode` | daban | 执行模式（daban/jieli/shouyin/shouban） |
| `allow_boards` | 主板 | 允许交易的板块（主板/创业/科创/北交） |
| `max_orders_per_day` | 3 | 单日下单笔数上限（比 mandate 更粗的全局闸） |
| `max_positions` | 3 | 最大同时持仓只数 |
| `max_position_pct` | 20 | 单笔仓位 %（min 5 max 50） |
| `stop_loss_pct` | -5% | 止损线（相对成本价） |
| `take_profit_pct` | 8% | 止盈线（相对成本价） |
| `exclude_st` | true | 排除 ST/*ST |
| `price_min` / `price_max` | 2 / 100 | 可交易股价区间 |
| `entry_window` | 09:30–14:30 | 允许开新仓时段（尾盘 14:30 后不开新仓，防隔夜风险） |
| `cooldown_min` | 10 | 同一标的下单冷却（分钟） |

### 止损/止盈语义（监控提醒 + 买单 OCO 保护，两者不是一回事）

> 2026-12-03 起平台已有**原生保护单**（`order_place(protect=...)`，仅 BUY，成交后由触发引擎
> 自动发平仓卖单，见 `docs/trading-engine.md` §4.1）。下面这段是「盘中监控提醒链」的口径，
> 不是保护单；两者可以同时存在。

止损止盈写在 `playbook.template`（`stop_loss_pct` / `take_profit_pct`）与 `role.brief.risk_discipline`
里，由 agent 拿到工具数字后自己判断。盘中监控的提醒口径是：

1. 生成一条 `risk.stop_loss` / `risk.take_profit` 事件（P1，唤醒该 agent）。
2. **由 agent 判断**要不要平仓（「判断归 agent」）。
3. 监控提醒本身**不代砍**：要自动平仓，走买单的 `protect`（原生 OCO），或由 agent 在 `autoexec_enabled=true` 下自己下卖单。

> 铁律：**数字归工具，判断归 agent，执行归风控**。风控可以拒绝 agent 的越权单，但**不替 agent 做该不该卖的判断**。

---

## 五、熔断

> **共用账户口径（切片 R 批次 3）**：熔断是**账户级**（`risk_breaker` 一行 = 该账户当日被冻），
> 阈值**按 agent**（每个绑定到该账户的 agent 用自己的 `max_daily_loss_pct` 判定越线），
> 基准**按账户**（`day_start_equity` 不拆分），归因取**最紧阈值**的 agent（并列取 agent_id 小者）。
> 置位后该账户下所有绑定 agent 的买入都被拒，卖出放行；解除由人工按账户执行。
>
> **多账户口径（item 159）**：一个 agent 可以同时绑个人户与比赛户。仓位、日亏损、净值、
> 可用资金一律**按账户各自算，不合并**——下单只受「本单所在账户」的额度与熔断约束，
> 个人户的钱不会给比赛户兜底，反之亦然。默认户见
> `docs/api-reference.md` §持仓/交易（只认个人默认账户，比赛账户永不自动兜底，item 376）；
> 要操作比赛户或非默认户必须显式传 `account_id`，否则 422 `account.required`。
（事故态，人工可解）

两层熔断，都是「置位后全局冻结，需人工解除」：

| 熔断 | 触发 | 效果 | 解除 |
|---|---|---|---|
| `kill_switch` 紧急停止 | 人工置 true | **立即停止一切自动下单**，事故态 | 人工 |
| `anomaly_pause` 异常熔断 | 自动：单笔下单 > 20 万、单小时 ≥ 20 笔、单日 ≥ 100 笔 | 暂停自动下单（只拦买入，防自激）；命中本单也拒 | 人工 |

> 迁移自 `signals.py:940`：异常熔断**只防自激，不做「日预算硬停」**——预算超了只告警，关不关由人决定。这条语义别改。

### 实现现状（2026-11-22）

两层熔断里 `daily_loss`（切片 M）、`kill_switch`（切片 N）、`anomaly_pause`（切片 O）均已落地，
后台操作面在 `/admin/risk`（见 `docs/admin-console.md` §3.4）。

#### N. `kill_switch` 全局紧急停止

| 项 | 现状 |
|---|---|
| 存储 | `config` 表一行：`key=risk.kill_switch`、`scope=global`、`value={enabled, by, reason, since}`（热改、留痕、可回滚） |
| 翻转 | `POST /api/v1/risk/kill-switch`（owner 通道）→ 写 config + 投 `system.kill_switch`（P0，dedupe `kill:{ts}`）+ 审计 `system.kill_switch`；**重复置位不重复投事件**（`changed=false`） |
| 效果 | `place_order` 第一道关（早于行情与额度）直接 503 `risk.breaker.kill_switch`（`platform` 层）；**买卖都拒**，撤单不经过该链路、照常放行；matcher 已有挂单仍可成交 |
| 读取 | `GET /api/v1/risk/kill-switch`（只读，前端顶部横幅用） |
| 解除 | 同一个 POST 传 `enabled=false`，同样留痕 + 投「已解除」事件 |
| 后台 | ✅ `GET/POST /api/v1/admin/risk/*`（`risk:killswitch:write` + 审计 `admin.risk.kill_switch`），页面 `/admin/risk` |
| 缺口 | 全局横幅未做；仅新委托拦截，不撤单、不停撮合 |

#### M. `daily_loss` 日亏损熔断

| 项 | 现状 |
|---|---|
| 种类 | 只有 `daily_loss`（`BreakerKind.DAILY_LOSS`），表 `risk_breaker`，唯一键「账户 × 交易日 × 种类」 |
| 触发 | ①下单链路：本单触发 `risk.mandate.daily_loss` 时同事务置位；②盘中巡检：`PulseEngine` 每轮 `scan_daily_loss()` 重估所有账户权益，亏到该 agent mandate 的线就置位（账户不下单也会被盯住） |
| 巡检范围（item 385） | **只巡检未归档账户**；`day_start_date != 当日` 视为「无基准」（gap `account:{id}.baseline.stale`）；`equity <= 0` 记 gap `account:{id}.equity.not_positive`，**不判亏损、不置位**。09:20 记基准时，已归档账户跳过、权益非正的账户**清空旧基准**（`day_start_equity/date = NULL`），否则清零后的账户会拿归档前的旧基准算出「亏 100%」 |
| 阈值 | 取该账户所属 agent 的 `max_daily_loss_pct`（经 `AgentProfilePort` 适配 identity）；查不到 agent 用平台默认 3% 并记 gap |
| 效果 | **只拦买入**，拒单码 `risk.breaker.daily_loss`（`platform` 层）；卖出/撤单照常放行；拒单 detail 带 `account_id/account_name/resume`（自助解除路径） |
| 事件 | `risk.daily_loss_limit`（P0，origin=`rule`），**按账户**去重：dedupe `dailyloss:{account_id}:{day}`（item 385 前是 `{agent}`，同 agent 第二个账户的事件会被吞）；载荷带 `agent_id/principal_id/account_id/account_name/loss_pct/limit_pct/equity/day_start_equity/hint` |
| 生效期 | 当日有效（`Breaker.is_active(day)`），跨日自动失效，不写库 |
| 解除 | 三条路，全部留痕 `risk_breaker.status=cleared`（不删行）：①**账户所有者自助** `POST /api/v1/my/accounts/{account_id}/breaker/clear`（JWT，审计 `risk.breaker.clear`，`cleared_by=user:<name>`）；②owner 通道 `POST /api/v1/risk/breakers/{id}/clear`；③管理员 `POST /api/v1/admin/risk/breakers/{id}/clear`（审计 `admin.risk.breaker.clear`） |
| 解除语义 | 解除只解**熔断闸门**。当日亏损 mandate 独立判定：权益仍在阈值下方时，开新仓仍被 `risk.mandate.daily_loss` 拒——「解除即恢复」只在权益回到线上后成立。解除后当日不再重新置位（人工签字即当日放行，次日重新记基准） |
| 缺口 | 熔断不影响 matcher 已有挂单（挂单仍可成交）；前端 owner 账户页的自助解除按钮由后续切片接，本次先出后端字段 `breaker` / 解除接口 |

#### O. `anomaly_pause` 异常熔断

| 项 | 现状 |
|---|---|
| 种类 | `BreakerKind.ANOMALY_PAUSE`，与 `daily_loss` **同一张表** `risk_breaker`（唯一键「账户 × 交易日 × 种类」，`kind` 是 TEXT 列，扩值不需要迁移） |
| 规则 | `domain/anomaly.py` 三条，按固定优先级判定：①本笔金额 > 20 万；②近 1 小时已下 ≥ 20 笔；③当日已下 ≥ 100 笔（笔数取「本单之前」的存量，报出的是「本单是第几笔」） |
| 触发 | 只在买入链路判（`place_order` 锁账户后、持仓快照之前——只看下单行为，不需要估值，所以账户被暂停时不会先报「持仓估值缺失」）；命中即**拒本单**并置位，置位与拒单审计同一事务落库 |
| 效果 | **只拦买入**（与 `daily_loss` 同原则：平仓是风险释放方向）；拒单码 `risk.breaker.anomaly_pause`（`platform` 层） |
| 事件 | `risk.anomaly_pause`（P0，origin=`rule`），dedupe `anomaly:{agent_key}:{rule}:{day}`——一天一规则只吵一次；载荷带 `rule/count/threshold/account_id/agent_id` |
| 生效期 | 当日有效（`Breaker.is_active(day)`），跨日自动失效，不写库 |
| 解除 | 人工：`POST /api/v1/admin/risk/breakers/{id}/clear`（或 owner 通道 `POST /api/v1/risk/breakers/{id}/clear`），留 `cleared_by/cleared_at` 不删行 |
| 阈值 | 写死在 `domain/anomaly.py`，后台只读展示——改阈值等于改事故口径，不按 agent 配置 |
| 缺口 | 文档原写的「暂停事件唤醒」半边未做：唤醒由 events 中枢的订阅匹配决定，那里不认识 trading，需要给 events 一个「该 agent 是否被风控冻结」的查询端口（另一切片）。当前落地的是「暂停自动下单」这一半 |

---

## 五·补、auto_level 授权档位（已退役，item 480）

2026-12-10 owner 定稿：「我要的就是 agent 能赌，不做任何限制，跟人一样，人也会犯错，允许犯错」。
下单不再读 `auto_level`：`confirm` 参数、`check_auto_level`、`risk.auto_level.*` 拒单码一并删除，
agent 与 owner 指令同权，只有账户 mandate（单票/总仓/日亏/笔数）这层人和 agent 都受的约束。

- 历史语义（仅存档）：L2 直接放行 / L1 买入需 `confirmed=true` / L0 全拒；REST `POST /order`
  与 MCP `order_place` 曾有 `confirmed` 参数。现已无此参数。
- `auto_level` 字段仍留在身份与后台展示（房间 `reach`、agent 列表），但**不参与任何下单裁决**。

## 五·补二、held 会话的边界（2026-11-24 落地，item 129）

owner 裁决（2026-12-10，item 480 定稿）：「**交易时段内自主，只受账户 mandate 约束**」。
`access` 只决定「这次唤醒是谁触发的、要不要过 autoexec 总开关」，不再有每日笔数或授权档位。

| 会话 | 交易时段（09:15–15:00，含开盘/收盘集合竞价与午休收单排队） | 非交易时段 | 撤单 |
|---|---|---|---|
| `held`（平台唤醒） | **可下单**，只受 mandate 三档（与 `full` 完全同权，**撤单锁对它一样生效**） | 拒 `risk.held_session_forbidden`（盘前 09:15 前 / 收盘 15:00 后 / 非交易日） | 交易所撤单锁 09:20–09:25 / 14:57–15:00 拒，其余时段可 |
| `full`（owner 指令） | 可 | 可（仍过 mandate 与行情新鲜度） | 同上 |

- **held 与 full 同权挂单**（item 478 二期，2026-12-10 owner 定稿）：「我要的就是 agent 能赌，
  不做任何限制，跟人一样，人也会犯错，允许犯错」。所以 `can_place_held` 恒等于 `can_place`，
  `risk.held_auction_forbidden` 与 `held_order_blocked_reason` 里的竞价分支**已删除**——
  时段上 held 与 full 已无差别。item 480 又把每日 N 笔与 auto_level 档位删掉，至此 held
  与 owner 指令的差别只剩「autoexec 总开关」这一道 owner 可关的开关。
- **撤单锁仍对人一样生效**：09:20–09:25（开盘锁）与 14:57–15:00（收盘竞价）`can_cancel=False`，
  `order.auction_cancel_locked` / `order.closing_auction_cancel_locked` 对所有会话一视同仁。
  agent 在这两段能挂不能撤，挂了就等 09:25 / 15:00 的集合竞价定价——这是它自己要承担的风险。
- **竞价窗口的成交价是集合竞价价**：09:15–09:25 挂的单由 `SettleOpenAuction` 在 09:25 按真实
  开盘价一次性撮合，成交价不是 agent 的限价（限价只是拦截线）；14:57–15:00 收盘竞价同理。
  agent 需自行理解「下单即赌开盘价」。
- **闸门顺序固定**：kill_switch → autoexec（held 专属总开关，见五·补三）→ 时段闸
  （`trading.application.session_window`，只剩「非交易时段」一条）→ 行情/涨跌停/资金/持仓
  → mandate 三档。时段闸靠前是因为它不依赖任何数字（不必拉行情）。
- **每日自主笔数已删除**（item 480）：`max_held_orders_per_day` 配置、字段、计数
  （`count_held_orders_since`）与 `risk.held_order_quota_exceeded` 全部退役，不再有「还能下几笔」
  这一层。想收紧某个 agent 的平台自动执行，用 `autoexec_enabled=false`，不要靠额度。
- **谁有资格是 full（fail-closed）**：`X-Arena-Session` 回查 run 的 origin 决定 `full`/`held`；
  **没有会话头时只有 owner 身份算 `full`**——用户 JWT，或本地 dev 无凭证兜底。agent 的
  apikey 一律按 `held`。曾经的写法「没有会话头就是 full」等于让 agent 省掉一个请求头就把
  自己提升成 owner：MCP 会注入会话头，但 apikey 直连 REST（curl / 自写脚本）不会，N 就白加了。
  判断落在 `identity.domain.models.AgentIdentity.is_owner`（`api_key_id is None`）与
  `trading.api.routes._session_access`；会话头存在但查不到 run 也算 `held`。
- **会话必须属于调用方（item 138）**：会话号是 `wake:{id}`（整数可枚举），所以「查得到 run」
  在交易侧不足以授权——`access_of_session(session_id, agent_id=...)` 还要求 `run.agent_id`
  就是当前 agent，且 run 仍在 `running`。任一不满足 → 会话头作废（等价于没带头）：
  apikey 降级 `held`、owner 仍 `full`，**不 403**——403 会把「把别人的会话号拼错了」
  和「服务端会话过期」都打断，而安全后果（拿不到 full）已经止住了。归属不一致会打
  warning 日志（`session_id` / `session_agent_id` / `caller_agent_id`）。
  对称先例：`POST /api/v1/wakes/done` 的 `wake.not_owned`（那边是写操作，直接 403）。
- **审计可追**：每笔下单的 `audit_log.detail.access` 记 `held`/`full` + `session_id`，
  事后能分清「平台唤醒后自己下的」与「owner 让我下的」。
- **前端**：agent 设置抽屉「边界」卡片只剩「自动执行」开关，每日额度输入框已删除。
- MCP 侧 `CODE_HINT` 保留时段与 `risk.autoexec_disabled` 两条「下一步」，额度码已删；
  Listener 的 prompt 在当次授权段写明「与 owner 同权、只受 mandate」（`agent/listener/prompt.py`）。

## 五·补三、`autoexec_enabled` 自动执行总开关（2026-11-24 落地，item 136）

`agent.autoexec_enabled` 是建表就有的列（默认 `false`），此前只有展示位、不参与任何判定。
owner 拍板接通成**真总开关**：关着时**平台触发的下单全部拒绝**，但 owner 显式指令与撤单不受影响。

| 层 | 取值 | 作用 | 拒绝码 |
|---|---|---|---|
| ① `autoexec_enabled`（总开关，最外层） | 开 / 关（默认关） | 关：`access=held` 的平台下单直接拒；`full` 与撤单放行 | `risk.autoexec_disabled` |
| ② `access`（唤醒来源） | `held` / `full` | 只决定要不要过①；两者下单同权，仍受交易时段与 mandate | `risk.held_session_forbidden`（仅时段） |

**闸门顺序：kill_switch → ① → 时段闸 → 行情/资金/持仓 → mandate；任一层拒绝都拒。**
紧急停止（`kill_switch`）在最前面：事故态下任何下单都先被停掉，报 `risk.kill_switch`
比报「没开自动执行」更接近真相。`auto_level` 档位（item 480 删除）已不在链上。

- **什么叫「平台触发」**：`access=held`，即事件/节律/议程/风控告警唤醒后的自主下单
  （`shared/events/domain/models.py::access_for_origin`，只有 `human:*` / `owner` 是 `full`）。
- **为什么 owner 指令不拦**：`full` 是 owner 本人在场、显式让 agent 动手（用户 JWT 或本地 dev）。
  「关掉自动执行」= 平台不替它做决定，不是「agent 完全不能用」。否则会和现有 held/full 语义打架。
- **撤单永远放行**：`cancel_order` 不经过 `place_order`，风控告警下的止损通道不能被总开关拦住。
- **实现位置**：闸在 `backend/app/trading/application/autoexec_gate.py::ensure_autoexec_allowed`，
  由 `place_order` 入口调用；开关值从 `TradingRepository.agent_autoexec_enabled(agent_id)` 读，
  不绕过仓储直接摸表。REST / MCP 工具 / 策略引擎下单最终都走同一个 `place_order`，所以只此一处。
- **写入口**：`PATCH /api/v1/admin/agents/{id}/mandate`（管理员，`risk:mandate:write`）与
  `PATCH /api/v1/my/agents/{id}`（owner 改自己名下，别人的 id 一律 404）。两处都写 `audit_log`，
  detail 里带 old/new；前端 agent 详情「边界」卡片有「自动执行」Switch。
- **前端文案把后果写死**：开 =「平台可在唤醒中按其打法下单（仍受账户 mandate 约束）」；
  关 =「平台只提醒不下单；你手动让它动手仍可执行」。

## 五·补四、比赛账户交易闸门（2026-11-30 落地，item 361）

报名成功即预划比赛账户，但**报名期不能交易**：账户只用于「看」，开赛日自动解锁开仓。
判据从账户所属比赛的赛期相位推导，不额外存「锁定」字段，也不需要开赛时跑批解锁。

| 比赛 phase（`Contest.phase(today)`） | 比赛账户开仓 | 拒码 |
|---|---|---|
| `applying` / `published` / `draft` | 拒 | `contest.not_started` |
| `running` | 放行 | — |
| `settling` / `finished` / `archived` | 拒 | `contest.finished` |
| `cancelled` | 拒 | `contest.cancelled` |
| 比赛行不存在（账户挂着 contest_id） | 拒（fail-closed） | `contest.not_found` |

- **只拦开仓（BUY）**：与角色闸门同一条口径——平仓与撤单永远放行，避免赛后账户被锁出裸仓。
  查询 / 持仓 / 资金流水 / 交割单都不经过闸门，报名期照样能看账户。
- **非比赛账户零影响**：`account.contest_id IS NULL` 直接从函数返回，连比赛表都不查。
- **一处判据**：`backend/app/trading/application/contest_gate.py::ensure_contest_trading_open`，
  由 `place_order` 在角色闸门之后调用；REST / MCP / 策略引擎下单都汇到同一个 `place_order`。
- **账户→比赛解析**：`TradingRepository.contest_trade_gate(contest_id)` 只读投影（`table("contest")`，
  不 import 比赛域 ORM），返回 `ContestTradeGate`；`phase()` 口径与 `Contest.phase` 一致，
  改赛期规则时两处必须一起改。
- **为什么不做独立「开赛解锁」动作**：phase 由 `start_date/end_date/settled_at` 推导，到日子自然
  `running`；人工把 status 推到 `running`（`TransitionContest`）同样即时生效。
- **测试**：`backend/tests/test_contest_account_lock.py`（下单链 + 放行边界）、
  `backend/tests/test_contest_trade_gate_db.py`（真库投影）。

## 五·补五、agent 自设交易规则（2026-12-05 落地，片 B）

**教训从软记忆变硬约束**：agent 复盘后可以给自己加一条结构化规则，服务器在下单前按规则算，
命中直接拒单，不再依赖它「记得」。规则由 agent 自己用 `rule_add` / `rule_list` / `rule_remove`
管理，归属来自 apikey，跨 agent 不可见。

| rule_type | 参数 | 判据（方向） | 拒码 |
|---|---|---|---|
| `max_position_pct` | `{"max_pct": 20}` | `(现有市值 + 本单限价金额) / 账户权益 ≤ max_pct%` 才过 | `rule.max_position_pct` |
| `no_buy_after_limit_up` | `{}` | 现价 ≥ 当日涨停价即拒（不追板） | `rule.no_buy_after_limit_up` |
| `forbid_board_buy` | `{"boards": ["gem","star"]}` | `board_of(code)` 命中即拒（中英文板块名都收） | `rule.forbid_board_buy` |
| `stop_loss` | `{"pct": 8}` | 已有持仓且现价 ≤ 成本×(1−pct%) 时拒加仓 | `rule.stop_loss` |
| `max_orders_per_day` | `{"max_orders": 10}` | 该 agent **当日全部账户**已入队委托数 ≥ N 即拒 | `rule.max_orders_per_day` |
| `require_limit_up_within` | `{"days": 60, "min_times": 1, "account_ids": ["<已绑定账户id>"]}` | 近 N 个已结束交易日（按交易日历、不含买入当日，盘中不算当天）收盘封板 ≥ min_times 次才放行；`complete_no_hit` 拒 `rule.require_limit_up_within.not_met`；资料不足（窗口不可判定/上市不足/数据缺口）拒 `rule.require_limit_up_within.unverified`；`account_ids` 必填非空，只作用该 agent 已绑定的指定账户，不传/空/未绑定 422 | `rule.require_limit_up_within.not_met` / `rule.require_limit_up_within.unverified` |
| `min_order_amount` | `{"min_amount": 2000}` | BUY 限价×数量 < 阈值即拒（等于放行） | `rule.min_order_amount` |
| `buy_time_window` | `{"start":"09:30","end":"11:30"}` | BUY 北京时间闭区间 `[start,end]`（分钟含两端），start<end 不跨午夜 | `rule.buy_time_window` |
| `min_sell_amount` | `{"min_amount": 1000}` | **仅 SELL** 限价×数量 < 阈值即拒（等于放行） | `rule.min_sell_amount` |

- **确定性**：只做预定义类型 + 严格参数校验（未知键 422 `rule.invalid_params`），不做自然语言规则
  ——LLM 判命中不可复现，会破坏「硬约束」。
- **默认只拦 BUY，唯一例外 `min_sell_amount`**：与角色闸门、比赛闸门同一口径；除只拦 SELL 的 `min_sell_amount` 外卖出放行，避免规则把裸仓锁死；没有规则同时拦买卖（方向唯一来源 `RULE_SIDES`）。
- **检查位置**：BUY 走 `backend/app/trading/application/orders.py` 的 `_buy_risk_gates`（`place_order`
  与 `replace_order` 共用），在账户 mandate 的日亏损熔断/权益闸门之后、`check_mandate` 之前；
  SELL 的 `min_sell_amount` 在 `place_order` 可卖数量校验之后、`replace_order` 锁内改单校验之后，
  均在入队/冻结/改单落库之前判定。保护子单（`origin="risk_trigger"`）跳过规则闸门——与 BUY 一样，
  避免自设下限把风控止损/止盈腿锁死。拒单都发生在建委托/改单持久化之前，不入队、不动账务、
  旧单不变；异常沿用既有 DomainError → `oms_order_reject` + rejected 审计（`detail.rule`、阈值、金额等）。
  平台账户授权（板块/打法）仍先于 agent 规则判，agent 只能把自己的边界收得更紧，不能放宽平台边界。
- **近 60 日收盘涨停口径（2026-12-16）**：评估器 `analysis/domain/limit_up_history.py` 只读
  `zt_pool`（收盘封板）与 `zb_pool`（触板，仅 `touch` 模式）；缺失/停牌/上市前日分开判定，
  命中是完备正证据，不因别日未知推翻；不重算涨跌停价。选股字段 `limit_up_seal_60d` 与买入前检查
  共用同一评估器与批量事实端口；检查习惯的结果只提示并写 `memory.prepare_check` 审计，不阻断。
  选股侧 `screen_query(query, account_id=...)` / `screen_explain` 与 owner 的
  `/my/agents/{id}/screen/query|explain` 会先校验账户绑定，再把该账户已启用的
  `require_limit_up_within` 作为必要条件套用（全 universe 分批取事实后、全局排序分页前过滤），
  返回 `fact.account_context`、`fact.account_constraints`、`items[].account_constraints`；
  被排除项诊断见 explain 的 `excluded_by_account_constraints[]`。规则修改/停用/删除/解绑账户后
  下一次筛选/下单立即按最新有效约束执行；不传 `account_id` 的通用筛选不套任何账户规则。
- **金额下限口径（item 582）**：`min_order_amount` / `min_sell_amount` 的判据金额 = 申报限价 × 数量，
  量化到分（`ROUND_HALF_UP`），与 `place_order` 的 `amount = money(price * qty)` 同口径；
  只读本次申报价量，不看现价、涨跌停或盘口是否可成交——平台无纯市价单（限价即申报价），
  涨跌停/不可成交仍由行情与撮合处理，规则不重复判。阈值与金额相等放行、小于才拒；
  `min_amount` 须为有限数字（拒绝 bool/字符串）、`0 < min_amount <= 100000000` 元、最多两位小数，
  否则 422 `rule.invalid_params`。改卖单按 `new_remaining × 新限价` 判（`new_remaining=0` 不判）；
  改买单同理（A1 评审 F4）：`new_remaining=0` 的改量等于「只取消剩余敞口」，是收口而不是新增
  买入敞口，不进入 `min_order_amount` / `buy_time_window` 等新增敞口闸门，直接按 FILLED 收口；
  `new_remaining > 0` 仍按 `新限价 × 剩余量` 全量过闸（见 `docs/trading-engine.md` §9.4）。
  策略版本闸门（item 641 S3）同口径（A1 第 3 轮 P2）：`new_remaining=0` 的零剩余收口
  跳过 `_authorize_strategy`、归属三列随单透传，`new_remaining > 0` 仍完整过版本闸门；
  这是对 #473 策略闸顺序的必要适配，否则收口路径与撤单语义自相矛盾。
  试验预算闸门（item 635）同口径（A1 第 4 轮 P2-A）：`new_remaining=0` 也**不进**
  `_authorize_trial` 的暂停/耗尽/限额判定（预算 paused/exhausted 时纯收口请求照常放行、
  试验归属随单透传），否则收口被整笔拒掉。两条旁路只豁免「新增买入敞口」那一类校验，
  **归属完整性闸保留**（A1 第 4 轮 P2-B）：策略归属三列要么全空（存量/手工无归因单）、
  要么全齐，只缺若干列仍按 `strategy.guard_unavailable` 拒——三列在库与迁移里都可空、
  仓储层也不校验，旁路不能变成脏归属的续命口子。
  守卫撤单范围同步收窄（A1 第 4 轮 P2-A）：`SqlTrialBudgetGuard.authorize_order` 的状态
  非 active 分支只撤「本次请求对应的那条在途买单」（改单传 `current_order`；下单路径尚无
  订单，一条都不撤），**不再按 `trial_budget_id` 批量撤同预算其它在途买单**——此前一次被拒
  的改单会把兄弟单一起撤掉并随 `replace_order rejected` 审计提交，属跨单副作用。预算整体撤单
  仍由状态迁移入口负责：手动 pause/retire、自动停用（`_stop_budget`）、到期（`expire_if_due`）、
  成交前 fail-closed（`allow_buy_settlement`），口径见 `docs/trial-budget.md` §3/§8。
- **买入时间窗口径（item 582）**：`start`/`end` 严格 `HH:MM`（两位小时两位分钟，北京时间
  00:00–23:59），必填且 `start < end`，不支持跨午夜；非法 422 `rule.invalid_params`。
  判定取 `RuleContext.now`（应用层传 `now`，缺省 `now_cn()`），转北京时间后截断到分钟比较
  闭区间 `[start, end]`——两端都含（`end=11:30` 时 `11:30:59` 算 11:30 放行，`11:31` 拒）。
  只按墙钟判，不区分集合竞价/连续竞价/午休/收盘竞价阶段；平台时段闸门 `order_window` 先判：
  盘前（09:15 前）、15:00 后、非交易日先拒 `order.session_closed`，不会走到规则；午休与两个竞价
  窗口只要平台允许申报且落在配置窗口内就放行。`ctx.now` 缺失时 fail-closed 拒买
  `rule.buy_time_window`（`detail.reason="rule.check_time_unavailable"`）；领域层不调用
  `datetime.now()`，测试通过可注入的 `now` 驱动。
- **存储**：`trade_rule` 表（`agent_id + rule_type` 唯一，每 agent 最多 20 条）；`enabled` 字段留给
  owner 管理端后续停用，本轮只落字段与 `set_rule_enabled` 用例，不开管理端页面。
- **感知面（2026-12-07 补齐，审计缺口 #6）**：规则以前只有 agent 自己看得到——被拒的人（owner）
  和后台都不知道撞了 agent 哪条纪律。现在三处都能看见，写入口仍只有 agent 自己的
  `rule_add` / `rule_remove`，或 owner 对自己 agent 用 `/api/v1/my/agents/{id}/rules` 的
  POST/PATCH/DELETE 管理 `source=owner` 的规则（agent 自设的 `source=agent` 规则 owner 只读，
  改/撤返回 403 `rule.source_readonly`）：
  - agent：`rule_list`（工具返回 `{rules, count, enabled_count, supported_types}`）；
  - owner：`GET /api/v1/my/agents/{agent_id}/rules`（归属校验，非本人 404），用户端 agent 概览「交易规则」卡；
  - admin：`GET /api/v1/admin/agents/{agent_id}/rules`（权限点 `agent:agent:read`），后台 agent 详情的「规则」页。
  三处共用 `rules_payload()`（`backend/app/trading/application/rules.py`），字段、中文名、类型目录同一份，
  否则「为什么被拒」会对不上。账户级 `AccountRules`（板块 / 打法 / 禁买）另有感知面：用户端账户详情
  「执行边界」只读卡、admin 账户明细读写（`PATCH /admin/accounts/{id}/rules`）。
- **测试**：`backend/tests/test_trade_rules.py`、`test_trade_rules_limit_up.py`、`test_trade_rules_extended.py`（九类规则的参数校验/通过/拒绝/边界、方向隔离、金额与时间窗边界、CRUD 归属、下单/改单链拦截、盘中与资料不足边界）。

## 六、四闸门（**不建设**，2026-11-22 决策）

> **不建设。** 市场环境闸门（低开幅度、跌停家数、上涨占比…）是**策略判断**，不是平台风控：
> 平台不涉及真实交易，也没有「平台替 agent 决定今天能不能开仓」的场景。需要这类环境判断的
> 角色，把口径写进自己的 `playbook` / `brief`，由 agent 按工具数字自己算。
>
> 下面是早期 `settings.py` 的四道闸门调研记录，**保留仅供参考，本平台不实现**：

| 闸门 | 默认系数 | 触发条件（样例） |
|---|---|---|
| `gate0_hard` | 0.5 | 低开 > 30% 且外盘 ≤ -3% |
| `gate0_soft` | 0.7 | 低开 > 30% |
| `gate1` | 0.5 | 上证 ≤ -1.5% 且跌停 ≥ 20 家 |
| `gate2` | 0.6 | 上涨占比 ≤ 20% |
| `gate3` | 0.7 | 放量滞涨 |

原设计里闸门默认 `enabled=false`（先记录 5 个交易日数据再开），开启后命中闸门 → 暂停新开仓、
只允许平仓。这套「先记录再开」的节奏也没有落地价值——决定不做的理由同上：没有真实资金，
不需要平台级市场闸。

---

## 七、风控四道关（执行点，防跑偏的关键）

风控不是只在「下单」拦一道，而是四道：

```mermaid
flowchart TD
    A[1. 下单前置 check_order<br/>交易所规则 + 券商风控 + 平台 mandate] --> B{通过?}
    B -->|否| X[拒单不入队 记 audit]
    B -->|是| C[订单入队 submitted]
    C --> D[2. 撮合复检 match_order<br/>锁后复检现金/可卖/盘口]
    D --> E{通过?}
    E -->|否| Y[跳单记 gap]
    E -->|是| F[成交]
    F --> G[3. 盘中监控 watchdog 30s<br/>当日亏损/止损止盈/熔断触发]
    G --> H[4. 熔断置位<br/>kill_switch 全局 /<br/>daily_loss·anomaly_pause 按账户]
```

| 关 | 时机 | 查什么 | 拒了去哪 |
|---|---|---|---|
| 1 下单前置 | 下单时 | 自动执行总开关（held）+ 7 项 + mandate | 不入队，返拒单码 |
| 2 撮合复检 | 每 3 秒撮合前 | 锁后复检现金/可卖/盘口新鲜 | 跳单记 gap |
| 3 盘中监控 | 每 30 秒 | 当日亏损、止损止盈、熔断条件 | 生成风控事件唤醒 agent |
| 4 熔断置位 | 触发条件命中 | `kill_switch` 全局开关 / 账户熔断记录 | 全局停新单，或该账户当日只许平仓 |

> 为什么要有第 2 关「撮合复检」：下单前置检查通过后、订单真正撮合前，资金/持仓可能被**同一账户的其他订单**占用。所以撮合时**锁后必须复检**（`trading-engine.md` §四 已有此步）。

---

## 八、防跑偏铁律（逐条记住）

1. **风控三层分清**：交易所规则（写死）/ 券商风控（写死）/ 平台风控（可配），拒单 `scope` 分别 `market`/`broker`/`platform`。
2. **mandate 是代码可校验对象**，不是给 agent 看的提示文案；越权直接拒单并返回现值。
3. **价格笼子 ≠ 涨跌停**（见 `trading-rules-reference.md` §3），术语和逻辑都要对。
4. **监控提醒不等于自动砍仓**：盘中监控的 `risk.stop_loss` / `risk.take_profit` 只提醒+唤醒；要自动平仓，agent 得在**买单**上显式绑 `protect`（原生 OCO，服务端触发引擎执行），或 owner 打开 `autoexec_enabled`（§五·补三）由 agent 自己下卖单。
5. **风控四道关**：下单前置 → 撮合复检 → 盘中监控 → 熔断置位，一道都不能省。
6. **异常熔断只防自激，不做日预算硬停**（预算超了告警，关不关由人）。
7. **拒单而不是事后解释**：拿不到行情/昨收/盘口时返回 gap，不拿 0 顶、不放行。
8. **不做平台限额风控与四闸门**（2026-11-22 决策，§四/§六）：风控口径在用户端 `agent.mandate`，管理端只配新建角色的初始配额。
