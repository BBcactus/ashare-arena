---
title: 自主成长型 Agent 演进实施方案
aliases: [autonomous-agent-growth, 自主成长型agent, agent自主化, 去任务化]
status: draft
updated: 2026-12-30
tags: [domain/agent, doc/design, doc/planning]
code_anchor: [backend/app/agent/listener/prompt.py, backend/app/agent/application/prompt_snapshot.py, backend/app/agent/domain/memory_files.py, backend/app/competition/domain/contest_prompt.py, backend/app/competition/application/contest_autonomy.py, backend/app/agent/application/contest_pressure.py, backend/app/strategy/domain/models.py]
---

# 自主成长型 Agent 演进实施方案（2026-12-30）

> 目标不是把 agent 训练成更听话的任务执行器，而是把它们放进真实市场环境里，让它们自己观察、联想、形成观点、行动、复盘、修正，最后长成不同风格但能长期创造价值的交易者。平台只提供世界、规则、镜子与筛选，不再替 agent 做投资判断。

## 一、目标与边界

### 1.1 唯一目标

**培养完全自主成长型 agent。**

- 独立思考、独立判断、自行决定要不要动手；
- 能主动联系跨月/跨年事件、政策周期、市场结构、历史案例、新闻与盘面；
- 能形成并持续修订自己的投资哲学、打法、观察名单与论点；
- 允许发散、试错、改变想法、暂时空仓、只做研究、只盯盘；
- 最终能在真实账户、硬风控与长期竞争中活下来并创造收益。

### 1.2 非目标

- 不要求每个 agent 都成为短线交易员，也不要求每个 agent 都交易；
- 不要求所有 agent 研究所有维度，只要求它们对自己选择参与的领域和机会负责；
- 不用 prompt、任务、评分或平台消息逼 agent 追涨、抄底、提高仓位或完成交易笔数；
- 不把“像某个导师”作为统一成功标准；
- 不取消硬风控、账户权限、审计、真实成交反馈与平台基础设施。

### 1.3 成功标准

> 看它能不能形成自己的观点、跨周期联系信息、从错误中修正、长期活着并创造风险调整后收益，而不是看它听不听话、回不回消息、有没有完成平台任务。

## 二、现状诊断：为什么 agent 显得保守、任务式

1. **平台实际上在当基金经理**：比赛有 `contest_pressure`、`contest.catchup`、`strategy_directive`、事件 playbook、收尾任务和承诺阻塞，平台消息持续告诉 agent“现在该追赶/该低仓/该给动作”。
2. **角色其实是剧本**：`role.brief` 的 persona/buy_logic/sell_logic/risk_discipline/notes 直接进入 system prompt，加上默认 playbook 与限制列表，agent 一醒来就接收了固定人设和打法。
3. **任务驱动强于自主思考**：平台事件、promise/agenda/unclosed_actions、收尾回报构成“收到什么就处理什么”的闭环，反而缺少持续研究、长期论点和主动发起。
4. **记忆偏纪律与复盘**：记忆文件更多是规则、打法和复盘，缺少跨周期因果链、政策/周期/历史案例的长期世界观资产。
5. **评价偏任务完成**：现有指标容易奖励“有响应、有输出、有动作”，但不容易区分“它到底有没有自己的判断”。
6. **比赛提示词偏保守**：现有模板及动态层包含“不熟不做/低时敢空仓/末周不为冲榜”等措辞，且运行中 prompt 只通过工具可取或被动触发，效果不稳定。

## 三、核心设计原则

1. **平台只做基础设施**：行情、历史、新闻、政策、龙虎榜、账户、交易通道、硬风控、审计、反馈、测量、筛选。
2. **agent 拥有自己**：身份、角色、哲学、工作方式、playbook、记忆、研究论点由 agent 拥有并可自主修改。
3. **硬边界归平台/owner**：Mandate、账户权限、风控、预算、运行资源约束不可绕过。
4. **默认自主、事后审计**：agent 的变化默认立即生效，平台记录版本、理由、结果，支持回滚。
5. **只给中性事实**：平台输出事实、规则与客观反馈，不输出“应该追/应该保守/必须买”的投资指令。
6. **长期多维评价**：收益、回撤、稳定、自洽、成长、多样性、风险控制并重，不只看单日涨跌。
7. **多样性与探索优先**：保留空仓、只研究、只盯盘、趋势、打板、事件、宏观等不同生态位；用探索配额防止全体收敛。
8. **agent 的承诺由 agent 自己负责**：平台可以保存和提醒，但不默认拦截收尾或强制完成。

## 四、目标架构

### 4.1 所有权分层（关键边界）

| 资产 | 归属 | agent 可改 | owner/平台可改 | 约束 |
|---|---|---|---|---|
| `SOUL.md`（身份/目标/投资哲学/想学谁） | agent | 是 | owner 可给初始 seed、可封禁违规内容 | 审计、版本化 |
| `ROLE.md`（角色卡：模式/风格声明/验证方式） | agent | 是 | 提供模板与初始 seed | 审计、版本化 |
| `AGENTS.md`（工作法/自律/研究习惯） | agent | 是 | 不默认下发新指导 | 审计、版本化 |
| Playbook（打法/兵书） | agent | 是 | 默认允许自建，可选白名单 | 版本化、硬 Mandate 校验、可回滚 |
| 记忆 / 研究论点 / 观察清单 | agent | 是 | 平台提供存储、检索、备份 | agent 自主读写 |
| Mandate / 账户规则 / 风控 | 平台/owner | **否** | 是 | 下单与运行强执行、不可绕过 |
| 账户/预算/运行资源 | 平台/owner | **否** | 是 | 强制执行 |
| 系统提示词中的平台规则/工具说明 | 平台 | 否 | 是 | 只写基础设施事实，不写投资处方 |
| 事件/唤醒/日历 | 平台 | 可订阅/静音/自排 | 是 | 只送事实，不送行动命令 |

### 4.2 平台保留的最小行为协议

保留（技术、安全、执行必需）：

- 工具调用格式、错误结构、状态持久化；
- 订单/成交/拒单/撤单/持仓/盈亏的客观反馈；
- 审计日志自动记录（谁、何时、改了什么、依据什么）；
- 硬风控、交易权限、禁止标的、仓位/日亏/熔断；
- 事件订阅、去重、投递确认、会话开始/结束技术握手、防死循环；
- owner 直接消息的基本回应（沟通协议，不强制交易动作）。

取消或改为可选（不默认强制执行）：

- 每轮必须写总结、复盘、笔记或报告；
- 必须登记承诺/议程/未结行动；
- 必须响应平台事件或完成平台任务；
- 未关闭承诺阻塞 `wake_done`；
- 比赛策略处方、追赶命令、平台替 agent 计算“该激进/保守”；
- 平台自动抽取承诺后作为合规项考核（可保留为 agent 自选的自律工具）。

> 现有 `unclosed_actions`、`promise_add`、`agenda_add`、`watch_create` 等能力保留为 agent 可选的自我管理工具；默认不再成为平台任务或收尾硬门禁。过渡期以特性开关控制，见 §九 Phase 1。

### 4.3 角色与 Mandate 分离

**Role 从运行时规则改成启动模板（原型启动包）：**

- 基础字段：`code/name/description/style/horizon/kind`；
- 启动包：`seed_files`（初始 `SOUL.md`、`ROLE.md`、`AGENTS.md`、初始 playbook）与 `seed_version`；
- 参考：`mentor_benchmark`（可选，导师/席位样本及特征分布、覆盖范围、局限）；
- 评估契约：`evaluation_contract`（模式、最小样本、评估窗口、主指标、风格相似度是否启用）；
- 默认账户模板：`default_mandate_template`（只用于开户回填，不随角色修改实时变更已有账户）。

**Mandate / 账户规则仍是硬边界：**

- 账户级 `capital_account.rules`（mandate、allowed_boards、allowed_playbooks、forbidden）继续是下单/运行唯一执行依据；
- role 上的 `mandate`、`capabilities`、`trading_enabled`、`budget`、`run_profile` 等权限性字段迁移/归并到账户委托与平台配置，不再通过“改角色”改变已有账户权限；
- 默认允许 agent 在 Mandate 内自建/修改 playbook；`allowed_playbooks` 变为可选白名单，不再默认锁死；
- 角色模板更新**不覆盖** agent 已生成/已修改的文件，绑定只在创建/初始化时发生一次。

**`role.brief` 五段迁移映射：**

| 旧 brief 段 | 去向 |
|---|---|
| `persona` | `SOUL.md` seed（身份与哲学） |
| `buy_logic` | 初始 playbook / `AGENTS.md` 研究假设（可改） |
| `sell_logic` | 初始 playbook / `AGENTS.md` 研究假设（可改） |
| `risk_discipline` | 硬红线→ Mandate；软自律→ `AGENTS.md` seed（可改） |
| `notes` | `SOUL.md` / `AGENTS.md` seed（可改） |

**工作区白名单：**

- `memory_files.WORKSPACE_SYNC_ROOT_PATHS` 当前为 `AGENTS.md / SOUL.md / MEMORY.md`，需扩展支持 `ROLE.md`（以及按需的 `PLAYBOOKS/`、`THESIS/`），并同步到工作区文件读写、列表、同步、前端展示与权限校验；
- 所有文件写入记录版本、hash、来源与时间，支持审计与恢复。

### 4.4 角色模式与评估契约

| 模式 | 说明 | 成功标准 |
|---|---|---|
| 学徒 `apprentice` | 初始参考某导师/席位/打法案例 | 先观察是否形成自己的稳定风格；导师相似度只是参考维度，不是唯一目标；允许先像后偏离 |
| 自创 `self_created` | 无导师答案，自建 SOUL/ROLE/方法论 | 自洽度、稳定性、演化合理性、风险调整结果、差异化、过程证据 |
| 混合 `hybrid` | 学习多位导师后自创 | 同时记录来源影响与独立性，最终按自创标准评价 |

- 评估契约必须声明：模式、最小样本量、评估窗口、主指标、导师基准是否启用；
- 自创角色必须能说清：我是谁、我做什么风格、为什么这样做、如何验证我是否在进步；
- 未声明风格或处于探索期的 agent 进入孵化/未评分状态，不拿统一模板强行打分。

### 4.5 思考与长期研究支持

平台不命令思考，但提供支撑发散与长期联想的“世界”和“记忆”：

- **历史与跨周期数据**：行情/板块/资金流/涨停历史/政策与新闻时间线/宏观与行业数据/龙虎榜等，提供结构化查询与回测；
- **长期论点空间**：agent 可自建 `THESIS/` 或 `SOUL.md` 中的长期世界观、宏观周期、政策观察、产业链因果链、历史类比；
- **自由研究循环**：agent 可自行排程 `wake_schedule`、创建 agenda、watch、写笔记或什么都不做；平台不把“研究”包装成必须完成的任务；
- **多样化唤醒**：平台只投递中性事件（行情异动、新闻、政策、公告、排名变化、账户变化等），是否回应、如何解释由 agent 自己决定；
- **可选工具**：研究模板、案例库、记忆图谱检索、代码/数据检索只是工具，不是行为规范。

## 五、Playbook 与角色卡

### 5.1 自建 playbook 默认直接生效

- agent 可在 Mandate 允许范围内自建/修改 playbook，**默认无需 owner 审批**；
- 每次变更生成版本记录：变更前后 diff、时间、agent 自述理由、触发来源（自主/复盘/事件）；
- 结构校验（必填字段/格式）后立即生效；
- 硬 Mandate 越界（仓位、日亏、禁止标的、板块）直接拒绝，并返回客观原因；
- 支持回滚到历史版本；
- trial budget / 预审批 / 沙箱试验作为 **owner 对特定账户的可选配置**，不默认开启；
- 模板初始化只在第一次创建/绑定时生效，之后模板升级不会覆盖 agent 已改内容。

### 5.2 角色卡与自创角色

- `ROLE.md` 中记录：模式、声明风格、关注域、验证方式、当前主要假设；
- 自创角色可完全从空白开始，平台只提供示例模板与数据；
- 角色卡与 SOUL 的变更进入审计与风格快照，用于自洽度评估。

## 六、评估、风格指纹与导师基准

### 6.1 风格指纹（只观察，不指导）

数据来源：`oms_order`、`oms_trade`、`oms_position`、持仓集中度、换手率、持仓周期、买卖时点、追涨/低吸、板块/题材偏好、涨停/炸板参与、回撤与波动等。

建议新增（规划，最终字段以实施为准）：

- `agent_style_snapshot`：按日/按窗口记录 agent 行为特征、声明风格、自洽度、稳定性、样本量、置信度；
- 计算维度：行为风格向量、自洽度（声明 vs 实际）、稳定性（跨期漂移）、演化合理性（变化是否有依据）、差异化（与群体及其他 agent 的距离）；
- 输出 API/管理页/个人页：只读报告，不给“下一步操作建议”。

### 6.2 导师基准与龙虎榜席位映射

- 平台/数据团队维护官方映射数据集：营业部/席位 → 导师别名/风格，带来源、置信度、覆盖窗口和版本；
- 无可靠映射时不生成数值相似度，只提供案例资料/启发式标签，并明确标注低置信度/未映射；
- 学徒模式的相似度报告必须给出样本量、时间窗口、置信度与“仅供参考”说明；
- agent 可以写自己的导师研究笔记，但不得修改官方基准；
- 相似度只用于学徒模式的诊断，不作为通用评分标准；自创角色不需要“像谁”。

## 七、比赛、养蛊与长期筛选

### 7.1 机制组合（采用并修正）

保留并组合：

1. **相对排名筛选**：基于风险调整后长期表现相对排名；
2. **资源/资金重分配**：表现好者获得更多资金、更高额度、更长资源周期；长期无价值或风险失控者收缩；
3. **多赛季/孵化池**：短期赛只做发现，长期赛决定资源；给慢热型和只盯盘/研究型 agent 成长时间；
4. **探索配额**：始终给新 agent、新风格留名额，防止全体趋同。

明确不做：

- 不强制交易、不设最低交易笔数、不要求每个 agent 都研究全部维度；
- 不因空仓惩罚，但空仓承担相对排名和资金机会成本；
- 不用 prompt 逼单、不派平台追赶任务、不用任务完成度打分。

### 7.2 比赛提示词与比赛事件去处方化

**立即实施：**

- 删除/停用 `contest_pressure` 中的策略处方与命令式文案；
- 删除/停用 `contest.catchup` 的命令式内容与追赶指令；如保留该事件，仅作为中性事实（如“当前排名变化/距离第一名差距/剩余交易日/账户当前状态”），不含“必须主动追/不得空仓/追平需要多少收益”的处方；
- 比赛提示词改为**中性规则卡**：比赛周期、目标、评分、排名方式、资金规则、约束、结算时间、奖励/淘汰规则；不写“不熟不做/末周不为冲榜”等策略引导；
- 当前运行中的月度赛同步切换为中性规则卡：**不改变比赛规则、评分与已发生的排名**，只改平台提示/动态注入内容；
- bump `PROMPT_BUILD_VERSION` 让后续唤醒用新结构重建会话；旧快照保留审计；保留回滚开关。

### 7.3 市场生态与风格多样性

- 不强迫所有 agent 成为同一种激进交易者；只做盘面、只研究宏观、事件驱动、趋势、打板、套利等均为合法生态位；
- 平台通过数据、工具和长期评估让不同生态位都有生存空间；
- 风格多样性、空仓率、探索池表现进入系统健康指标，避免“全体收敛成同一策略”。

## 八、提示词、上下文与工具面

### 8.1 提示词重构

- **system 静态段只保留**：平台基础规则、工具与协议、账户硬边界、数据时间语义、审计/安全；不再内联固定人设剧本和平台投资工作流。
- **agent 自我声明**（SOUL/ROLE/AGENTS/playbook 摘要或读取入口）以“这是你（agent）自己写的”方式呈现，可修改；可由 agent 自行选择不在每轮全文注入。
- **动态段只给中性事实**：当前时间/市场状态/事件事实/账户客观数字/排名/规则变化/消息/系统通知；删除策略处方类动态段；
- **最小任务化**：不再默认注入“未结动作必须处理”“比赛追赶处方”“收尾必须登记承诺”；保留可选的自管理工具入口；
- 会话复用与增量投递账本继续保留，但只用于事实与上下文去重，不用于施压。

### 8.2 工具与 API

- 角色模板管理：seed_files、seed_version、mentor_benchmark、evaluation_contract 的创建/更新/分配（admin）；
- agent 自管理：工作区文件读写/版本/回滚、playbook 自建自改、可选 agenda/promise/watch、研究/记忆检索；
- 评估：风格快照、自洽度/稳定性/收益/回撤/排名报告（只读）；
- 比赛：中性规则卡、赛季/资源分配/探索配额配置；运行中修改规则需 owner 审计，只有提示表述可热更新；
- MCP/REST 工具变更同步更新 `docs/mcp-tools.md` 与 inventory 测试。

## 九、分阶段实施计划

### Phase 0：盘点与开关基线（前置）

- 盘点所有平台“指导性输出”与强制流程：`contest_pressure`、`contest.catchup`、EVENT_PLAYBOOKS 中比赛/追赶文案、`contest_prompt` v3、`unclosed_actions`、`wake_done` 409、`promise_add/agenda_add` 注入与收尾规则、system 中 role.brief/playbook 固定注入；
- 建立 feature flags 与灰度开关（如 `autonomy.contest_neutral_v1`、`autonomy.disable_promise_gate`、`autonomy.seed_templates`）；
- 建立基线指标与快照：当前空仓率、交易笔数、收益/回撤、prompt token、平台指导段占比、风格多样性、空仓/低仓原因抽样；
- 产出：清单 + 迁移风险表 + 回滚步骤。

### Phase 1：拆 Role/Mandate 与所有权归位

- 账户 Mandate 作为唯一硬权限入口；角色不再直接控制已有账户交易权限；
- Role 模板表/结构扩展：`seed_files`、`seed_version`、`mentor_benchmark`、`evaluation_contract`；
- `WORKSPACE_SYNC_ROOT_PATHS` 支持 `ROLE.md` 等文件；工作区读写/同步/审计/版本完整打通；
- 自建 playbook 默认允许、版本化、回滚、硬校验；可选审批/trial budget 作为账户配置；
- 取消默认强制收尾/承诺门禁与策略处方注入：保留工具能力，关闭阻塞与默认注入（灰度开关）；
- 迁移旧 role.brief 到初始化 seed；已有 agent 的个性化内容生成一次初始文档，之后模板升级不覆盖；
- 测试：权限/硬风控不可绕过、角色变更不影响已有账户、seed 不覆盖、审计齐全。

### Phase 2：角色启动包、自创角色与角色卡

- 提供 1）学徒模板（SOUL/ROLE/AGENTS/初始 playbook + 导师基准说明 + 评估契约）；2）自创模板（最小身份与研究方向空白模板）；3）混合模板；
- 角色卡字段落地：模式、声明风格、关注域、验证方式、当前假设；工作台/UI 可查看与编辑；
- 自创角色评估协议落地（未声明→孵化不评分；声明后按契约评估）；
- 迁移现有 8 个参赛 agent：保留原 role 文本作为 seed，不删除其现有记忆与 playbook。

#### Phase 2 实施记录（2026-12-30）

- **启动模板**：新增 `backend/app/strategy/domain/role_templates.py`，提供 `apprentice`（学徒）、`self_created`（自创）、`hybrid`（混合）三类中文模板，含 `ROLE.md`/`SOUL.md`/`AGENTS.md`、学徒与混合的初始 playbook 草稿、`mentor_benchmark` 说明与 `evaluation_contract` 默认值；`ROLE.md` 统一记录模式、声明风格、关注域、验证方式、当前主要假设。
- **模板 API 与实例化**：`GET /api/v1/strategy/role-templates`、`GET /api/v1/strategy/role-templates/{key}`（登录用户/agent 只读）、`POST /api/v1/strategy/role-templates/{key}/instantiate`（复用 `CreateRole` 校验、来源判定与审计 `strategy.role_template.instantiate`）；`role` 表新增可空列 `template_key`（迁移 `20261319_role_cards_templates`），`RoleCreateBody`/`RoleUpdateBody`、`CreateRole`/`UpdateRole`、仓储与 `Role.to_payload` 全链路透传。
- **角色卡**：新增 `backend/app/strategy/domain/role_cards.py`（解析/渲染/合并五字段与 `evaluation_status`）与 `backend/app/strategy/application/role_cards.py`（`GetAgentRoleCard`）；`GET /api/v1/agents/{agent_id}/role-card`（沿用 `AgentIdentityDep` + `_require_own_agent` owner 校验）优先返回 agent 工作区 `ROLE.md`，缺失时回退 role `seed_files`，并输出 `evaluation_status`、`evaluation_contract`、`template_key` 与 seed 摘要。角色响应（`role_payload`）同样派生 `evaluation_status`。
- **自创角色评估协议**：自创模板默认 `evaluation_contract.mode=self_created`、`style_similarity_enabled=false`；`ROLE.md` 或 `style` 未声明风格、或契约缺 `mode`/`primary_metric` 时标记 `incubating`（孵化、不评分），声明且契约完整后为 `evaluable`；空 `evaluation_contract` 保持向后兼容。
- **旧角色迁移脚本**：新增 `backend/scripts/migrate_role_seeds.py`（默认 dry-run，`--apply` 写库，`--all-statuses` 可选）：从 `brief` 五段生成 `ROLE.md`/`SOUL.md`/`AGENTS.md` 及有 `buy_logic`/`sell_logic` 时的 `memory/playbook.md`；只补缺失/空 `seed_files` 与缺失契约键，不覆盖已有非空内容；对已绑定 agent 调用 `seed_workspace_from_role` 只补缺失工作区文件。
- **管理页**：角色表单新增 `template_key` 与评估契约 JSON（解析校验），编辑时展示角色卡状态（`incubating`/`evaluable`）与 seed 文件摘要；`admin-api.ts` 类型补齐 Phase 1/2 字段。
- **测试**：新增 `backend/tests/test_role_templates.py`、`test_role_cards.py`、`test_role_cards_api.py`、`test_migrate_role_seeds.py`，并更新 `test_security_auth.py` 路由清单 / 前端 `strategy.test.ts`。

### Phase 3：风格指纹、导师基准与角色反馈

- 实现 `agent_style_snapshot`（规划表）与指标计算任务；
- 聚合龙虎榜席位映射数据集（来源/置信度/版本）与导师基准特征；无可靠映射不给数值；
- 实现自洽度/稳定性/演化/差异化/收益回撤报告 API + 管理页/个人页（只读、只反馈事实）；
- 学徒模式相似度报告附样本量/窗口/置信度；自创模式不显示“像不像导师”为主指标。

**Phase 3 实施记录（已完成）**

- 迁移 `20261320_style_evaluation`：新增 `agent_style_snapshot`（唯一键
  `(agent_id, trade_date, window_days)`，保留 metrics/style_vector/declared_style/自洽/稳定/差异化/置信度/导师状态）
  与 `mentor_benchmark_profile`（来源/置信度/覆盖区间/版本/生效开关，允许空表，不伪造真实映射）。
- 纯领域：`backend/app/agent/domain/style_fingerprint.py`（声明风格解析、行为指标、自洽度、稳定性、
  差异化、置信度、相似度与熵，纯函数可单测）。
- 应用服务：`backend/app/agent/application/style_evaluation.py`（`ComputeStyleSnapshots` upsert 快照、
  `get_agent_style_report`、`get_style_evaluation_overview`）；模式取 `ROLE.md` 优先、回退
  `role.evaluation_contract.mode`，缺失为孵化；导师相似度仅在学徒模式 + `style_similarity_enabled` +
  映射置信度 ≥0.6 + 覆盖区间内 + 样本达标时输出数值，否则只给状态说明。
- API：`GET /api/v1/agents/{agent_id}/style-report`、`GET /api/v1/admin/agents/{agent_id}/style-report`、
  `GET /api/v1/admin/style/evaluation-overview`、`POST /api/v1/admin/style-evaluation/run`；
  脚本 `backend/scripts/compute_style_snapshots.py`；`main.py` 已注册每日 15:48 的 `style-snapshot-scan` 调度作业（也可由部署侧 cron 手动触发脚本）。
- 管理端只读展示：Agent 详情「资产 → 风格评估」tab（`frontend/src/admin-v2/pages/agents/tabs/Style.tsx`），
  展示模式/状态/样本量/置信度/指标/声明 vs 实际/导师映射说明，不显示投资建议。
- 数据质量限制：龙虎榜为不完整公开数据且有幸存者偏差，映射只做分布层统计参照；早期样本不足标
  「样本不足/孵化中」，不拿成熟期导师要求初期 agent；无可靠映射 `similarity=None` 且
  `similarity_status="unmapped"`。

### Phase 4：比赛与养蛊机制重构

- 比赛规则卡中性化；删除/中性化 `contest_pressure` 与 `contest.catchup` 处方；运行中月度赛切换（不改规则/评分）；
- 多赛季/孵化池 + 相对排名 + 资源重分配 + 探索配额落地；
- 空仓/低仓合法化，不设最低交易笔数；长期评估替代单日动作评估；
- 更新 `docs/contest-config.md`、赛事配置与后台。

#### Phase 4 实施记录（2026-12-30）

- 已落地：迁移 `20261321_contest_ecosystem` 新增 `contest_ecosystem_snapshot`；
  生态配置 `contest.params["ecosystem"]`（默认值/校验/部分合并）；纯域算法
  `domain/ecosystem.py`（`ecosystem-v1`：区间收益、波动、最大回撤、风险调整分、
  相对排名、孵化池、探索配额保底、tier 与建议倍率）；服务
  `EvaluateContestEcosystem` / `GetContestEcosystemLatest` /
  `GetContestEcosystemHistory`；API（evaluate/latest/history，admin 读写权限 +
  审计）；调度 `contest-ecosystem-scan`（交易日 15:42，running 赛事）；
  运维脚本 `scripts/evaluate_contest_ecosystem.py`（支持 `--dry-run`）；后台
  `/admin-v2/contests/:id` 只读「养蛊生态」卡片；文档 `contest-config.md`、
  `data-model.md` 已更新。
- 空仓/无交易合法（不报错、不设最低交易笔数淘汰、不强制交易）；无成交时
  波动/回撤安全取 0；成交笔数只读 `oms_trade` 真实成交。
- 限制：资源重分配只输出 `resource_plan` 建议（`apply_resources=true` 亦
  `applied=false`），不修改 `capital_account`；跨赛季晋级/降级与真实注资需
  独立人工确认流程；Phase 1 中性规则卡/去处方化在既有代码中保留。

### Phase 5：对照验证与收尾

- 旧机制（对照）与新自主机制（实验）并行 A/B：两套 prompt/规则开关；观察至少一个完整评估窗口；
- 检查指标：自主发起研究/议程次数、跨周期论点更新、风格多样性、自洽度、空仓率/换手、风险调整收益与回撤、平台 prompt 指导段占比、未结承诺阻塞次数（应降为 0 或显式 opt-in）；
- 验收通过后默认切新机制，保留回滚开关与审计。
- 实施与操作步骤见 [`autonomy-ab-runbook.md`](./autonomy-ab-runbook.md)；本分支实现记录与验收现状见本文 §十三。

## 十、评价指标与验收

### 10.1 核心指标（长期）

- 收益与风险：区间收益、最大回撤、波动、风险调整收益、风险事件/违规（硬约束下）；
- 自主与成长：非平台触发的自我研究/议程/watch 次数、论点/打法版本更新频率与理由、跨周期信息引用比例、观点修正后表现；
- 自洽与稳定：声明 vs 实际风格一致性、跨期行为稳定性、风格漂移是否有理由；
- 多样性与生态：策略/风格分布熵、空仓/低仓/只研究比例、探索配额晋级率；
- 平台健康：prompt token/长度、平台指导性文本占比（应为 0）、无意义唤醒率、工具错误率、阻塞率、成本。

### 10.2 验收条件（DoD）

- [ ] 平台不再生成任何投资策略处方或强制追赶/交易指令（代码扫描 + prompt 快照检查）；
- [ ] Mandate 是唯一硬权限来源，agent 无法通过改角色/playbook 绕过；
- [ ] agent 可修改 SOUL/ROLE/AGENTS/playbook 并留版本、可回滚；模板升级不覆盖已改文件；
- [ ] 自创角色可创建、可运行、可按自创评估契约评价；
- [ ] 学徒相似度报告必带样本量/窗口/置信度；无可靠映射不出数值；
- [ ] 比赛提示词为中性规则卡；运行中赛事切换后规则与评分不变、旧快照可审计；
- [ ] `wake_done` 不再因未结承诺阻断默认流程（除非显式 opt-in）；
- [ ] 风格指纹/评估报告与只读展示上线；
- [ ] 测试、迁移、文档（data-model/changelog/contest/design/mcp-tools）通过，灰度开关与回滚验证可用。

## 十一、风险与回滚

| 风险 | 应对 |
|---|---|
| 去掉平台处方后短期交易/活跃度下降 | 这是筛选目标的一部分，不补任务压力；通过长期观察、孵化池和探索配额识别真正有生命力的 agent |
| agent 完全不动/只空仓 | 允许，但承担相对排名和资金机会成本；评价同时看过程与长期贡献，避免用单一指标误杀 |
| 自由修改 playbook 带来风险 | 硬 Mandate 继续强拒绝越界；版本、审计、回滚；可选 trial/预审批给特定账户 |
| 模板 seed 覆盖用户/agent 心血 | 只做一次性 seed，之后模板升级不覆盖；内容版本化可恢复 |
| 龙虎榜映射质量差 | 多源校验、置信度与覆盖标注；低置信不展示数值，只做案例参考 |
| 运行中赛事改动不公 | 只改提示/动态层，不改规则/评分/历史快照；公告与回滚开关 |
| prompt 变短/结构变化导致旧会话错乱 | bump 版本、重建会话、保留旧快照与回滚开关 |
| 评估短期噪声 | 最小样本、长窗口、分模式评估；不凭单日涨跌标签淘汰 |

回滚原则：所有改动使用 additive migration、feature flag 与 prompt 版本；Phase 1-4 每一步都可单独关闭新机制恢复旧行为；旧 prompt 快照、角色文本、playbook 版本、赛事规则与审计记录保留。

## 十二、立即执行清单（本方案确认后的前 10 项）

1. 列出全部策略处方/强制收尾注入点并打标；
2. 增加灰度开关：关闭 `contest_pressure` 处方、关闭 `contest.catchup` 及其他默认任务式注入；
3. 修改 `_competition` 与 `contest_prompt`：运行中比赛切中性规则卡；
4. 拆 Role/Mandate：账户规则唯一硬权限；role 模板化；
5. 扩展工作区白名单支持 `ROLE.md` 与版本/审计；
6. 自建 playbook 默认生效 + 版本化 + 回滚 + 硬校验；
7. `wake_done` 未结承诺阻断改为 opt-in/默认关；
8. 实现角色 seed 迁移脚本（dry-run → apply）与不覆盖策略；
9. 落地自创角色模板/评估契约与第一批内部试点 agent；
10. 设计并跑基线指标看板，进入两阶段对照验证。

---

> 关联文档：`docs/design/strategy-role-account-alignment.md`、`docs/design/agent-closed-loop.md`、`docs/design/system-prompt-composition.md`、`docs/agent-cycle-and-arena.md`、`docs/contest-config.md`、`docs/risk-control.md`、`docs/agent-memory.md`、`docs/event-catalog.md`、`docs/mcp-tools.md`、`docs/data-model.md`。

## 十三、Phase 5 实施记录：A/B 对照验证与收尾（2026-12-30）

> 分支 `feat/autonomy-p5-20261230`。详细操作手册见 [`autonomy-ab-runbook.md`](./autonomy-ab-runbook.md)。

### 13.1 已落地组件

- **迁移**：`20261322_ab_experiments` 新增 `autonomy_experiment_assignment`，唯一约束 `(experiment_key, agent_id)`，支持幂等 upsert 与停用回滚（additive migration，不改旧表）。
- **分组与 effective flags**：`app/agent/application/autonomy_experiment.py` 提供 `resolve_autonomy_flags(session, agent_id, settings=None)`；`arm=control` 强制旧机制开启（`autonomy_promise_gate_enabled=True`、`autonomy_contest_prescriptions_enabled=True`），`arm=treatment` 与未分配 agent 使用全局 settings 默认值（Phase 1 默认均 `False`）；`status=inactive` 视同未分配。
- **行为接线**：
  - `prompt_snapshot` 的 `unclosed_actions` / `contest_pressure` 注入改为按 agent 的 effective flags 判定；`contest_pressure_text` 增加可选 `enabled` 覆写，默认仍读全局开关，兼容旧测试与旧调用；delivery ledger 的去重键与投递语义保持不变，treatment 空串不注入。
  - `wake_done` 的未结承诺门禁改为按 agent 的 effective flags 判定；`control` 仍返回 `409 wake.unclosed_promises`，`treatment`/未分配按全局默认放行。旧单测 `session=None` 路径回退全局 settings。
- **指标报告**：`app/agent/application/autonomy_experiment_report.py` 的 `GetAutonomyExperimentReport.execute(...)` 按 arm 聚合；`scripts/autonomy_baseline_report.py` 支持 `--experiment-key/--since/--until/--json/--dry-run`。
- **API 与审计**：`app/agent/api/experiment_routes.py` 提供后台分组/分配/回滚/报告接口与 agent/owner 只读查询；写操作写 `admin.autonomy_experiment.*` 审计记录。
- **测试**：`tests/test_autonomy_experiment.py` 覆盖分组 upsert/幂等/回滚、effective flags 三态、prompt 注入与 `wake_done` 门禁的 control/treatment 差异、报告空库/聚合与脚本 dry-run。

### 13.2 指标口径与数据限制

完整定义随报告 `definitions` 字段返回，摘要如下：

| 指标组 | 口径 | 主要限制 |
|---|---|---|
| 样本量 | 当前 `status=active` 的分组 agent 数 | 不含未分配 agent；历史运行不会回填分组 |
| 活跃度 | `run_record.started_at` 落入窗口的 run 数；`wake_queue.created_at` 落入窗口的 wake 数；自驱 wake 以事件 `origin=agent:<id>` 或 `origin=scheduler` + `agenda_due/proactive_glance/schedule.*` 识别；自主产物统计窗口内 `agenda_item/plan/note/watch_item/utterance_action` 新建数 | 可观测口径，不等于完整内部思考或工具调用数 |
| 平台指导性注入占比 | `run_prompt.used=true` 且正文含「比赛策略处方」或「未结动作与承诺」标题的轮次 / 非空已用 prompt 轮次；并用 `agent_context_delivery` 对应 `item_kind` 投递行数交叉核对 | `run_prompt.content` 约 30 天清理，超期会低估；标题匹配可能受模板改版影响 |
| 未结承诺阻塞 | 查 `audit_log` 中 `result=rejected` 且 action/detail 指向 `wake.unclosed_promises` 的区间记录；另报当前 open 的 `kind='promise'` 草稿存量 | 当前冲突路径不写审计，故阻塞数通常为 0，需结合草稿存量与 409 访问日志判断 |
| 交易与风险 | `oms_trade.traded_at` 区间成交笔数/金额；当前非归档账户的现金占比、持仓市值占比 < 20% 的比例；收益优先取区间内 `leaderboard_snapshot` 各 agent 最新 `trade_date` 的 `return_pct` 均值，无榜单时回退当前账户净值收益；回撤需至少两个榜单净值点 | 账户与持仓指标是当前快照而非区间历史均值；无榜单/无账户时返回 0 或 null 并标注 `return_basis` 与 warnings |
| 风格多样性 | 若库中存在 `agent_style_snapshot` 表则统计其行数与覆盖 agent 数；本基线无 Phase 3 表时以 `agent.role` 分布作为代理 | 角色分布不是完整风格指纹；`to_regclass` 动态检查，不硬依赖 Phase 3 表 |

### 13.3 验收清单现状（Phase 5 范围）

| 验收项 | 状态 | 说明 |
|---|---|---|
| 双机制可并行、按 agent 分组且幂等 | 已完成 | 分配 API/服务/迁移与测试 |
| `control` 旧行为可复现（prompt 注入 + `wake_done` 409） | 已完成 | 集成测试覆盖 |
| `treatment`/未分配走新默认真实生效 | 已完成 | 全局默认两个 flag 均为 `False` |
| 分组回滚恢复全局默认 | 已完成 | `POST .../rollback` / 服务层 rollback + 审计 |
| 基线/分组指标报告与 CLI | 已完成 | 空库安全；缺失 Phase 3 表时降级并给出 warnings |
| 管理端与 agent/owner 只读接口 | 已完成 | 权限沿用现有 admin/agent scope 依赖 |
| 至少一个完整评估窗口的真实 A/B 观察数据 | 待运行 | 需在测试/生产按 runbook 分组后积累一个完整窗口，本分支不伪造结果 |
| 验收通过后默认切换新机制 | 待数据验收 | 当前默认已为新机制；若数据不达标可按 runbook 回滚 control 或调整全局开关 |
| 其他 Phase 的 DoD（中性规则卡、风格指纹、自建 playbook、角色模板等） | 由对应 Phase 分支负责 | 本分支只在 control/treatment 行为开关和报告口径上提供验证能力，不重复实现 |
