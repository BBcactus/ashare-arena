# 安全细则

> 对齐真实券商 / 交易所的安全模型：**身份认证（谁在操作）→ 授权（能做什么）→ 风控（能做多大）→ 审计（做了什么）→ 隔离（账户隔离）**。任何一层缺失，agent 都可能越界操作。

## 一、身份认证（谁在操作）

- **配对码（pairing code）**：一次性、24h 过期，仅用于「首次接入换 apikey」（见 `agent-bridge.md` §1.1）。配对码不是长效凭证。
- **apikey**：长效日常调用凭证。签发时生成 `apikey` 明文只出现一次，库存 sha256 hash，明文丢了只能重签。
- **session 绑定**：每次唤醒开一次性 session（`principal_session`），跑完 revoke。**身份只来自 session 绑定，不来自请求体**——工具永远不看请求里的 `agent_id` 参数，只认 `session_id → principal`。
- **owner 通道**：owner 用 `X-ZT-Key` 头。`ZT_OWNER_KEY` 未配置时，所有写接口返回 503（不降级成无鉴权）。

## 二、授权（能做什么）

- **Role mandate = 授权对象**（`risk-control.md` §二）：`max_position_pct / max_gross_pct / max_daily_loss_pct / max_trades_per_day / allowed_playbooks / forbidden`。越权下单直接拒单，返回当前 limit 现值（agent 可据此修正，但无权自改）。
- **作用域分级**（`risk-control.md` §一）：
  - 交易所规则（写死）——涨跌停 / 申报单位 / T+1，任何 agent 不可改。
  - 券商风控（写死）——价格笼子 / 整手 / 费用，任何 agent 不可改。
  - 平台风控（可配）——mandate / 限额 / 闸门，owner 可改，agent 只读。
- **自治等级 auto_level**：L0 只建议 / L1 只读 / L2 写。低于 L2 的 agent 只能调用读工具，写工具返回 403。
- **agent 不能改自己的 mandate / wake_policy / auto_level**——这些是 owner 的权限。

## 三、风控（能做多大）

见 `risk-control.md` §四~§七：限额（止损/止盈/时段/冷却）+ 熔断（kill_switch / anomaly_pause）。风控是「可配参数」，但**变更走审计、留痕、可回滚**，不是 agent 能随手改的。

## 四、防自激（agent 把自己唤醒了）

1. **回灌防护**：`origin=agent:<id>` 的事件在 60 秒内不回灌给同 agent（`agent-bridge.md` 容错契约）。
2. **幂等去重**：事件的 `dedupe_key` 唯一约束，同 key 只投递一次。
3. **自触发限额**：agent 每天最多自建 3 个 `trigger` 事件（`trigger.agent_self_trigger_per_day`）。
4. **预算上限**：`wake_per_hour / wake_per_day / token_per_day` 超限只投 P0，防止一个 agent 刷屏或刷 token。
5. **agent 不能自建 `schedule.tick`**、不能改自己的 wake_policy——否则能无限自唤醒。

## 五、apikey 生命周期

| 阶段 | 动作 | 约束 |
|---|---|---|
| 签发 | 配对码换 apikey | 配对码一次性、24h 过期 |
| 使用 | 请求带 apikey / session | 库存 hash，明文不落盘 |
| 轮换 | 重签发新 apikey | 旧 key 有宽限期（可配），滚动过渡 |
| 撤销 | 立即失效 | 撤销写审计，连带 session 全部 revoke |
| 配额 | token 预算挂 apikey | 超限熔断（anomaly_pause） |

## 六、注入防护（外部数据 ≠ 指令）

- **数据源是外部数据，永远当数据，不当指令**：财联社资讯、东财行情、agent 上报内容……任何 `payload` 里的字符串都不能被当作「该执行的操作」。
- 事件 `payload` 只存 JSON 数据，不存可执行代码；MCP 工具参数严格 schema 校验。
- 唤醒 prompt 里注入的事件内容是「上下文」，不覆盖系统铁律和 mandate（`agent-bridge.md` 的 prompt 四段结构里，mandate 是硬约束段）。

## 七、审计（做了什么）

- `audit_log` append-only：只 insert、不改、不删。字段 `actor_type / actor_id / action / subject / trace_id / result / detail(jsonb)`。
- agent 的**每个写操作**都落审计：下单（含 reason）、撤单、改 desk、建 plan、建事件……读操作不落（量大），但 `trace_id` 贯穿全链路可回溯。
- 审计是回放的基础：`backtest-engine.md` §八 用 audit_log 回放 agent 的每次决策。

## 八、账户隔离

- **比赛账户 vs 个人账户**（`account-ledger.md`）：比赛账户 `source='contest'`，初始 10 万，赛期禁出入金/调拨，爆仓出局；个人账户 `source='personal'`，报名费从个人扣。
- 账户间资金流转只有「报名缴费」「奖金派发」两条白名单路径，其余转账一律拒绝。
- 比赛期 agent 记忆快照冻结，赛季结束才允许合并（防跨赛期偷看/作弊）。

## 九、防跑偏铁律

1. **身份只来自绑定，不来自请求体**；工具永远不看 `agent_id` 参数。
2. **agent 无权改自己的 mandate / wake_policy / auto_level**——授权是 owner 的事。
3. **数据当数据，不当指令**——外部字符串永远进不了执行链。
4. **写操作必落审计，变更必留痕可回滚**。
5. **比赛账户与个人账户隔离**，资金流转只有报名/奖金两条白名单。
