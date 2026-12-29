---
title: 文档总览（LLM Wiki 入口）
aliases: [Docs Index, 文档索引, MOC]
status: living
updated: 2026-12-25
tags: [doc/index, domain/shared]
code_anchor: [docs, scripts/check_docs.py]
---

# ashare-arena · 文档总览

> 项目与 agent 分离，靠事件流桥接。**数字归工具，判断归 agent，执行归风控。**
> 本页是 `docs/` 的唯一索引（MOC）：按领域找规范，或按任务找最小阅读集。

## 怎么读

1. 第一次进项目：`CLAUDE.md`（根）→ 本页 → [architecture](architecture.md) → [glossary](glossary.md)。
2. 动手前：先查 [glossary](glossary.md) 与 [architecture](architecture.md)，用统一术语、放对的领域。
3. 交付前：跑 `pytest` / `ruff` / `typecheck`，再跑 `python scripts/check_docs.py`。

## 任务路由（按要做的事找最小文档集）

| 要做的事 | 先读 | 再读 |
|---|---|---|
| 改撮合 / 交易账务 | [trading-engine](trading-engine.md) | [trading-rules-reference](trading-rules-reference.md) → [account-ledger](account-ledger.md) → [risk-control](risk-control.md) → [data-model](data-model.md) 交易节 → [testing](testing.md) |
| 加执行链能力（原生止损 / 条件单 / 改单 / 自成交） | [execution-chain](design/execution-chain.md) | [execution-chain-research](design/execution-chain-research.md) → [trading-engine](trading-engine.md) → [risk-control](risk-control.md) → [mcp-tools](mcp-tools.md) → [event-catalog](event-catalog.md) |
| 写策略 / 做历史回测 | [backtest-baseline](backtest-baseline.md) | [backtest-engine](backtest-engine.md) → [testing](testing.md) §四 → [time-semantics](time-semantics.md) |
| 回测选股条件 / 查 T+N 前向收益与情绪分层 | [screen-backtest](screen-backtest.md) | [mcp-tools](mcp-tools.md) §三之九 → [pattern-screening](pattern-screening.md) → [api-reference](api-reference.md) 选股回测 |
| 改行情采集 / 数据源 | [data-source-port](data-source-port.md) | [data-source-adapter](data-source-adapter.md) → [data-source-inventory](data-source-inventory.md) → [collection-schedule](collection-schedule.md) → [time-semantics](time-semantics.md) |
| 评估逐笔 / L2、游资席位或盘口博弈数据（后续可选） | [l2-tick-seat-feasibility](design/l2-tick-seat-feasibility.md) | [data-source-port](data-source-port.md) → [data-model](data-model.md) → [backtest-engine](backtest-engine.md) → [collection-schedule](collection-schedule.md) |
| 做选股 / 形态筛选 | [pattern-screening](pattern-screening.md) | [glossary](glossary.md) → [data-model](data-model.md) kline 节 → [testing](testing.md) |
| 改板块水位 / 判板块热度（自身历史基线） | [sector-water-bowl](design/sector-water-bowl.md) | [glossary](glossary.md) 板块水位 → [data-model](data-model.md) 板块节 → [api-reference](api-reference.md) 行情接口 |
| 让 agent 盘中被动收到突破（盘中全市场扫描） | [live-market-screen](design/live-market-screen.md) | [pattern-screening](pattern-screening.md) → [collection-schedule](collection-schedule.md) → [event-catalog](event-catalog.md) |
| 改 token 计量 / 预算闸 | [cost-budget](cost-budget.md) | [agent-listener](agent-listener.md) 计量与单 run 闸 → [event-catalog](event-catalog.md) 的 `budget.*` → [data-model](data-model.md) run_record |
| 查某个事件怎样产生、投给谁、为什么没有唤醒 | [事件订阅、投递与消费](event-subscription-flow.md) | [事件类型目录](event-catalog.md) → [唤醒流转](agent-wake-flow.md) → [站内信分发](notification.md) |
| 查某轮 agent 到底收到了什么 prompt | [prompt-management](prompt-management.md) | [agent-context-management](design/agent-context-management.md)（按 CLI 会话看）→ [agent-wake-flow](agent-wake-flow.md) §4 prompt 拼接 → [agent-memory](agent-memory.md) |
| 接/改执行端 transport 与会话续用 | [provider-session-capability-matrix](provider-session-capability-matrix.md) | [agent-listener](agent-listener.md) §13.8 → [admin-console](admin-console.md) 上下文 → [api-reference](api-reference.md) session-policy / context-sessions |
| 改角色类型 / 做非交易 agent | [role-kinds](role-kinds.md) | [risk-control](risk-control.md) 授权节 → [mcp-tools](mcp-tools.md) 工具清单闸 → [agent-listener](agent-listener.md) prompt 分支 → [data-model](data-model.md) role 节 |
| 接 agent / 加 MCP 工具 | [mcp-tools](mcp-tools.md) | [tool-descriptions](tool-descriptions.md) → [agent-cycle-and-arena](agent-cycle-and-arena.md) → [agent-bridge](agent-bridge.md) → [event-catalog](event-catalog.md) → [security](security.md) |
| 改飞书渠道接入（每 agent 一个应用 + 长连接） | [channel-redesign-feishu-long-connection](design/channel-redesign-feishu-long-connection.md) | [channel-config-surface](design/channel-config-surface.md)（配置面现状）→ [event-driven-channels-feishu](design/event-driven-channels-feishu.md)（投递账本） |
| 写前端页面 | `frontend/CLAUDE.md` | **[standards/](standards/README.md)（先读，参数/单位/时间/组件/标签全在这里）** → [frontend-pages](frontend-pages.md) → [chat-ui](chat-ui.md) → [api-reference](api-reference.md) → [admin-console](admin-console.md) |
| 管理后台重构（admin-v2） | [admin-console-redesign](design/admin-console-redesign.md) | [审计](plan/admin-console-audit-2026-12-21.md) → [调研](design/admin-console-redesign-research.md) → [任务清单](plan/admin-console-redesign-plan.md) → [T4.2 sweep](plan/admin-console-t4.2-sweep.md) → [admin-console](admin-console.md) 权限与 API 合同 |
| 做策略试验预算 / 打法晋级退役 | [trial-budget](trial-budget.md) | [risk-control](risk-control.md) → [trade-journal](trade-journal.md) → [mcp-tools](mcp-tools.md) §五之五 → [api-reference](api-reference.md) |
| 做盘中声明式策略规则（校验→回放门槛→影子→小预算模拟盘执行） | [intraday-strategy-execution](design/intraday-strategy-execution.md) | [trial-budget](trial-budget.md) → [intraday-replay-backtest](intraday-replay-backtest.md) → [execution-chain](design/execution-chain.md) → [risk-control](risk-control.md) → [mcp-tools](mcp-tools.md) |
| 改接口参数 / 字段 / 单位 | **[standards/api-contract](standards/api-contract.md)** | [api-reference](api-reference.md) → [data-model](data-model.md) → [consistency-audit-2026-11-23](consistency-audit-2026-11-23.md)（台账） |
| 排障 / 查审计 | [observability](observability.md) | [event-catalog](event-catalog.md) → [security](security.md) → [deployment](deployment.md) |
| 在本地/新机器上跑起来 | [deploy-local](deploy-local.md) | [data-bootstrap](data-bootstrap.md)（初始化数据顺序）→ [collection-schedule](collection-schedule.md) → `.claude/skills/arena-onboard/SKILL.md`（体检与判据） |
| 不确定该跑什么门禁 / CI 红了 | `.claude/skills/arena-verify/SKILL.md` | [testing](testing.md) → `.github/workflows/ci.yml`（真实命令） |
| 开分支 / 写 commit / 开 PR / 处理 worktree | `.claude/skills/arena-git/SKILL.md` | `CONTRIBUTING.md`（分支 / commit / 合并 / PR 四节） |
| 定新术语 / 新领域 | [glossary](glossary.md) | [architecture](architecture.md) → [config-and-decoupling](config-and-decoupling.md) |
| 看接下来做什么 | [roadmap](roadmap.md) | [next-slices](next-slices.md) → [changelog](changelog.md)（已完成） |
| 评审用户与 Agent UUID 切换及测试数据清理 | [实施方案](plan/identity-uuid-cutover.md) | [数据模型](data-model.md) → [管理后台](admin-console.md) → [listener](agent-listener.md) |
| 把 Claude listener 从 `cli` 迁到 ACP stdio / 核对官方适配器版本 | [调研结论](plan/claude-acp-stdio-2026-12-19.md) | [能力矩阵](provider-session-capability-matrix.md) → [listener](agent-listener.md) §13.8 |
| 模型目录预加载 / Listener 免建会话预检上报（item 550） | [调研方案](plan/model-catalog-preload-2026-12-19.md) | [listener](agent-listener.md) §13.8 → [api-reference](api-reference.md) → [chat-ui](chat-ui.md) |

## 领域索引

### 全局与横切

| 文档 | 内容 |
|---|---|
| [architecture](architecture.md) | 9 业务领域 + shared + core × 四层 / 事件中枢 / 依赖方向 |
| [glossary](glossary.md) | 术语唯一事实来源，禁止别名 |
| [time-semantics](time-semantics.md) | 双时间戳 / 三对齐 / 交易日历 |
| [config-and-decoupling](config-and-decoupling.md) | 高内聚低耦合 / 配置四分类 |
| [observability](observability.md) | trace / log / metrics / audit |
| [security](security.md) | 认证 / 授权 / 防自激 / apikey |
| [testing](testing.md) | 测试金字塔 / 交易规则精确单测 / 对拍 |
| [deployment](deployment.md) | 环境隔离 / CI/CD / 备份 / 监控 |
| [deploy-local](deploy-local.md) | 本地跑起来：五平台矩阵 / 初始化五步 / 验证门 / 坑表 |
| [reuse-and-build](reuse-and-build.md) | 复用四档清单 / 数据源决策 |
| [prompt-protocol](prompt-protocol.md) | 提问协议与斜杠命令 |

### 市场与行情

| 文档 | 内容 |
|---|---|
| [data-source-port](data-source-port.md) | 适配器 Port 抽象 / 数据模型 / 硬约束 |
| [data-source-adapter](data-source-adapter.md) | 接入自己的数据源：六步 / 字段契约 / 降级链 / 验证 |
| [data-source-inventory](data-source-inventory.md) | 240+ 端点 / schema / 9 条坑 |
| [collection-schedule](collection-schedule.md) | 采集进程 / 时间轴 / 锁与租约 |
| [sector-water-bowl](design/sector-water-bowl.md) | 板块水位「碗模型」调研与设计（draft）：现状盘点（share 横截面热度 / crowd 5 日自身比 / rank_pct 语义漂移 / 四个死列）/ 资金度量选 share 自身比而非 f62 绝对净额 / 均值比而非 z-score / 0 水位=1.0 / 30·60 可做 220 数据不足 / 验证 IC（行业涨停率 0.055 优于 crowd 0.036，概念无效，小碗交互不显著）/ S0 口径修复→S1 读侧现算→S2 选股→S3 220 日 |
| [data-bootstrap](data-bootstrap.md) | 历史数据回补：数据从哪来 / 初次部署 / 日常增量 / 单位约定 |
| [pattern-screening](pattern-screening.md) | 选股形态筛选：条件注册表 / 口径 / REST / 防未来函数 / 全市场实测 |
| [screen-backtest](screen-backtest.md) | 选股回测与 T+N 前向收益：条件 + 日期区间逐日命中 / T+1 开盘→T+N 收盘 / 复权与 excluded 口径 / 情绪分桶 / 限额与只读 |
| [relative-strength](relative-strength.md) | 个股相对强度 RS：窗口/锚点/基准（一级行业等权或指数）/超额公式 / 分位与位次 / 接口与实测耗时 |
| [stock-screener-design](design/stock-screener-design.md) | 通用条件选股引擎设计（draft）：字段目录/DSL/双访问层（REST+MCP）/数据底座（估值/ST 历史/财务/复权）/agent 引导与短语翻译/human 选股事件与结构化回调/前端弹窗/P0–P2 切片 |
| [l2-tick-seat-feasibility](design/l2-tick-seat-feasibility.md) | 逐笔/L2 与游资席位数据可行性（draft 调研，item 638）：交易所 L2/逐笔产品与授权挂牌价 / 龙虎榜与席位披露口径 / Arena 能力边界表（可近似·须换数据·换数据也不等于真实）/ A·B·C 分档建议与未核实清单 |

### 交易、账务与风控

| 文档 | 内容 |
|---|---|
| [trading-engine](trading-engine.md) | 订单状态机 / 五档吃单 / 账务规则 |
| [trading-rules-reference](trading-rules-reference.md) | 撮合/账务/风控的唯一事实来源 |
| [account-ledger](account-ledger.md) | 资金三态 / 四表 / T+1 / 对账不变量 |
| [risk-control](risk-control.md) | 三层 / mandate / 熔断 / 初始配额（限额与四闸门不建设） |
| [execution-chain](design/execution-chain.md) | 执行链设计（draft）：原生止损/止盈 OCO / 条件单 / 改单与批量撤 / 委托状态机 + `order_triggered` / 结构化拒因 / breakers / 自成交 / 交易时段发布边界 |
| [execution-chain-research](design/execution-chain-research.md) | 执行链现状调研（draft）：order_place 无条件单 / 止损只是提醒链 / 单笔撤单 / 五态无 rejected / MCP 丢 detail / breakers 仅 3 类 / 自成交零实现 / 可扩展点与边界 |
| [intraday-strategy-execution](design/intraday-strategy-execution.md) | 声明式盘中策略执行层设计（draft）：版本化不可变规则 / 白名单条件 DSL 与特征目录 / 两层校验 / 636 回放门槛 / 影子验证 / 3s runner 认领幂等 / 复用 place_order + trial budget + OCO / strategy_signal 与生命周期记录 / REST+MCP 131–144 / 用户端与 admin-v2 / 4 切片（S1–S4） |
| [backtest-engine](backtest-engine.md) | 回测引擎设计（draft）：已实现基线边界 / 目标设计 / 未实现清单 / 防未来函数 |
| [backtest-baseline](backtest-baseline.md) | 市场快照回放 / 策略接口 / MA20+放量基线实测 / 已知偏差 |

### Agent 与桥接

| 文档 | 内容 |
|---|---|
| [agent-cycle-and-arena](agent-cycle-and-arena.md) | 创建-订阅-唤醒循环 / 四循环 / 赛制 |
| [role-kinds](role-kinds.md) | 角色类型（trading/research/risk/review）/ 能力词表 / 两道闸（用例·提示词；工具清单过滤已于 item 436 下线）/ 撤单平仓放行 / run_profile 档案 |
| [agent-bridge](agent-bridge.md) | 桥接接口 / 会话生命周期 / 容错契约 |
| [agent-wake-flow](agent-wake-flow.md) | 唤醒流转（事件→队列→claim→CLI→收尾）/ 四种会话 / prompt 拼接 |
| [prompt-management](prompt-management.md) | prompt 管理与审计设计（draft）：分段结构化 / 每轮上报入库 / 后台按轮查看与 diff / 模板分期 |
| [agent-context-management](design/agent-context-management.md) | 上下文管理（draft）：按 CLI 会话看 prompt / system_prompt 与易变内容的边界 / 全量注入根因 / session 视图数据模型与分片 |
| [agent-concurrency](design/agent-concurrency.md) | 对话与唤醒并发架构（draft 调研）：串行 claim 根因 / ACP 会话按线分键 / 记忆并发 / 回复按 batch_id 回投 / 四阶段落地 |
| [wake-cost-and-dynamic-prompt](design/wake-cost-and-dynamic-prompt.md) | 唤醒成本与动态 prompt（draft 定稿）：2.6 万固定地板 / 缓存折扣与 500 次成本模型 / prompt 三层与角色组装 / lite 静默轮 / 批量投递 / S1–S6 |
| [wake-quote-stream](design/wake-quote-stream.md) | 唤醒行情流与轨迹（draft 调研）：复用 events SSE 推 `event: quote` / 3 秒 × 敞口子集 + 30 秒 × 关注面全量 / listener ring buffer 与 `quote/` 目录 / 与 A 快照的「快照 vs 胶片」划界 / 推送≠唤醒 |
| [event-catalog-audit](design/event-catalog-audit.md) | 事件目录审计（draft 调研）：58 事件查死事件（9 个无 producer）/ 4 个 append 无派发 / 合并候选 / P0 收紧到 7 个 / 11 处契约面 / 6 片落地 |
| [agent-room-event-hub](design/agent-room-event-hub.md) | 跨用户 agent 群聊 + 统一事件中心（draft 定稿）：Phase 1 单用户多 agent 群聊（noop 两级过滤 / 三层 prompt / origin 工具裁剪 / 五态事件中心 / IM 前端 / 存储分层）/ Phase 2 跨用户 room 演进 / 现状 8 个断点 / S0–S8 与 P1–P4 分片 |
| [event-hub-layered-closed-loop](design/event-hub-layered-closed-loop.md) | 事件中心分层与联动闭环展示（draft）：存储六表与「谁投给谁」可查性逐段判断 / 五态回执现状缺哪几态 / 两层划分（L1 总事件中心 · L2 agent 事件中心，第三层不做）/ 事件详情投递矩阵 / 不直观六根因 / P0 聚合不改表 → P1 event_delivery |
| [event-driven-channels-feishu](design/event-driven-channels-feishu.md) | 事件驱动底座：通知 / 飞书接入与多通道输出（draft）：飞书入站复用 `human.directive`（新 origin）/ `agent.reply` 输出事件 / `event_delivery` 五态 + consumer_kind（feishu·notification）/ 通道绑定与双推语义 / dispatcher 挂 DataScheduler / S1–S5 |
| [channel-config-surface](design/channel-config-surface.md) | 渠道连接配置面（draft，B 口径）：渠道=平台级事件消费者 / 凭据 admin 页加密入库（env 仅兜底）/ 绑定 per-agent 在 agent 管理页 / `event_delivery` fan-out console+渠道 / `channel_app`·`channel_link_code` 新表 / 配对码 / 密钥只写不回读 / 企微能力边界 / S2–S6 |
| [market-indexes](design/market-indexes.md) | 行情页全量指数（draft 盘点）：现有 6+10 日线 / 参考图品类缺口与东财 secid / 分时可行性 / `/indexes`·日线·分时三接口 / 不新增数据源边界 |
| [concept-sectors](design/concept-sectors.md) | 概念板块与游资标签（draft 调研）：个股详情/候选池只吃行业 / `sector_member` 概念全覆盖 / 唤醒板块被动态板块占满 / 龙虎榜席位无 grade·tags / S1–S5 分片 |
| [marketdata-source-topology-survey](design/marketdata-source-topology-survey.md) | 行情源拓扑调研（draft）：28 端点中 22 个东财 / 只有 4 条链路有备源 / 三处源定义漂移 / 自动漂移不能全覆盖的 9 个数据点 |
| [marketdata-multisource-architecture](design/marketdata-multisource-architecture.md) | 行情多源架构改造方案（draft）：能力注册表 / 源健康持久化 + 能力级路由 / provenance 与 gap / P1–P3 切片与验收 |
| [marketdata-alt-source-feasibility](design/marketdata-alt-source-feasibility.md) | 等价源实测（draft 调研）：9 个东财单源逐点实测 / 分时等价、竞价三池成分部分等价、资金流历史·LHB席位·两融历史·DAX/KOSPI 无等价源 / P4 分档与映射成本 |
| [marketdata-batch-path-reconcile](design/marketdata-batch-path-reconcile.md) | P5 收编清单（draft 调研）：137 的 4 处热修 + 7 条建议对账 / 4 已覆盖·6 需适配·1 无等价源 / 批量直连未过能力路由 / 日线混源前置修 provenance / P5.1–P5.7 |
| [live-market-screen](design/live-market-screen.md) | 盘中全市场选股扫描（draft）：漏检=今日无日线 / 箱体从 `kline_daily` 现算最近 20 根完成日线（「物化行 + 补一天」会多一根，漏报）/ 今日价量走 ulist 批量 f2·f3·f5·f6·f10 / 新表 `screen_live_hit` + 事件 `market.box_breakout`(P1, dedupe `screen:{pattern}:{day}:{code}`) / 180s 连续竞价 / S0–S3 与门禁 |
| [agent-memory](agent-memory.md) | 记忆三层 / 四张记忆表 / 换机器·换 CLI·换 agent 的丢失边界 |
| [trade-journal](trade-journal.md) | 交易日志 / 事后反事实复盘（post_hoc）/ 版本化打法账本 / 统计归因（样本不足提示） |
| [agent-proactive-memory](design/agent-proactive-memory.md) | 主动记忆（定稿，分片实施中）：核心锚点与场景必取 / 机械记忆触发→检查→动作→结果 / 会话续用策略与跨日刷新 / 软配置每轮下发 / 最小交接卡 / 静默补看与异构合批契约 / 近 60 日涨停案例 / `memory/session/` 异步摘要与水位 |
| [agent-listener](agent-listener.md) | 常驻 daemon / SSE / 本机唤起 / 权限分级 / 安装器五项体检 / ACP adapter 与传输降级（§13.8） |
| [provider-session-capability-matrix](provider-session-capability-matrix.md) | Coding Agent 会话/ACP 能力矩阵（DSH、ZCode、Pi、QwenPaw、Qoder、WorkBuddy 官方核实）：MCP·permission·stream·cancel·storage·context·usage，Arena 四层拆分 |
| [cost-budget](cost-budget.md) | token 计量口径 / 三级硬闸（单 run·单 agent 日·单 room 日）/ 成本视图 |
| [agent-lifecycle](agent-lifecycle.md) | agent 身份与状态迁移 |
| [agent-onboarding](agent-onboarding.md) | 首次配置向导 / 与 owner 的初始化问答 / agent 自读的接入七步（`/api/v1/install.md`、`/api/v1/install/{engine}.md`、技能包 `/api/v1/skill.zip`） |
| [agent-chat-latency](agent-chat-latency.md) | 对话时延基线 / 分层归因 |
| [notification](notification.md) | 唤醒提示与站内信 / 通知白名单 / 收件人解析与查询 |

### 契约与数据

| 文档 | 内容 |
|---|---|
| [data-model](data-model.md) | 7 领域表结构 / 字段 / 约束 |
| [event-catalog](event-catalog.md) | 全部事件 type / severity / payload |
| [事件订阅、投递与消费](event-subscription-flow.md) | 事件生产者 / 订阅与账户受众 / 资讯批次 / 消费确认与历史排查 |
| [api-reference](api-reference.md) | REST API 清单（前端调用） |
| [mcp-tools](mcp-tools.md) | MCP 工具清单（agent 调用）；技能包按场景从本文件切出 `references/tools-{index,market,trading,agent,strategy}.md`（构建时现切，不手抄） |
| [tool-descriptions](tool-descriptions.md) | 工具描述 = prompt / 七段模板 |

### 竞技与后台

| 文档 | 内容 |
|---|---|
| [contest-config](contest-config.md) | 赛制全字段参数化 |
| [admin-console](admin-console.md) | 管理后台（v2 `/admin-v2/*` 路由/RBAC/9 模块 + v1 历史注记） |
| [admin-console-redesign](design/admin-console-redesign.md) | 管理后台全量重构设计（draft，item 585）：目标 IA / admin-v2 壳与组件规范 / 六态契约 / 刷新策略 / 安全权限 / 切换与清理 / 每页 DoD |
| [admin-console-redesign-research](design/admin-console-redesign-research.md) | 开源管理后台调研（2026-12-21 实查 7 个项目）：IA / 导航 / 表格表单 / 权限 / 数据获取，可借鉴与不照搬 |
| [admin-console-audit-2026-12-21](plan/admin-console-audit-2026-12-21.md) | 管理后台现状全量审计（基线 5d19755b）：24 路由 / 36+10 文件 / 逐页证据 / P0–P3 问题清单 / 保留资产 |
| [admin-console-redesign-plan](plan/admin-console-redesign-plan.md) | 管理后台重构分阶段任务清单（T0–T5，578–584 合并后开工）/ Parity 矩阵 24 行 / 等待条件 |
| [admin-console-t4.2-sweep](plan/admin-console-t4.2-sweep.md) | T4.2 权限 / 可访问性 / 响应式 sweep 记录（super_admin + viewer/analyst × 四视口截图、键盘路线、403 路由矩阵、对比度抽查） |

### 前端

| 文档 | 内容 |
|---|---|
| [standards/](standards/README.md) | **前端对接标准（入口）**：语义对照 / 参数命名 / 时间 / 组件 / 标签 / 检查清单 |
| [standards/api-contract](standards/api-contract.md) | 前后端语义对照表 / 查询参数规范 / 序列化类型 / 单位 / 金额 / 日期 / 错误 / 空值 / 不一致清单 |
| [standards/time](standards/time.md) | 时间与时区：库内 UTC / 出口 `+08:00` / 前端只走 `time.ts` |
| [standards/ui-components](standards/ui-components.md) | 按钮文案与形态 / 图标按钮 / 三件套 / 确认弹窗 / Dialog vs Sheet |
| [standards/labels](standards/labels.md) | 中文标签：枚举必有映射 / `Record<Union,string>` / 未知值兜底 |
| [standards/frontend-integration-checklist](standards/frontend-integration-checklist.md) | 对接前逐条打勾 |
| [frontend-pages](frontend-pages.md) | 5 栏结构 / 组件树 / 图表封装 |
| [chat-ui](chat-ui.md) | 对话三栏 / 未读·引用·撤回 / API 契约 |

### 路线图与过程记录

| 文档 | 内容 |
|---|---|
| [roadmap](roadmap.md) | 当前缺口 / 待补强 / 切片计划 |
| [next-slices](next-slices.md) | 「接下来做什么」的排队表 |
| [consistency-audit-2026-11-23](consistency-audit-2026-11-23.md) | 前后端一致性台账（9 类 59 条，逐条 `文件:行` + breaking + 修没修） |
| [audit-2026-11-24-rebind](audit-2026-11-24-rebind.md) | listener 重装/重绑复盘：误报成功根因、greet 幂等、撤回边界、控制字符 400 防护 |
| [retro-2026-11-23](retro-2026-11-23.md) | 交易日复盘：实际时间线 / 四条教训（日历、冒烟、task_run、看板）/ 下一交易日开盘清单 / 未闭环风险 |
| [changelog](changelog.md) | 已落地记录（append-only） |
| [proposal-agent-record](proposal-agent-record.md) | 提案：agent_record 战绩归档 |
| [proposal-bust-scan](proposal-bust-scan.md) | 提案：爆仓巡检 |
| [proposal-contest-isolation](proposal-contest-isolation.md) | 提案：比赛账户硬隔离 |
| [proposal-prize-payout](proposal-prize-payout.md) | 提案：奖金派发幂等落账 |

## 文档元数据（frontmatter）

每篇文档头部必须有：

```yaml
---
title: 术语表                 # 人类可读标题
aliases: [Glossary, 术语]     # Obsidian 别名，便于搜索与双链
status: stable                # stable | living | implemented | draft | deprecated
updated: 2026-11-22           # 最后实质修改日期
tags: [doc/reference, domain/shared]   # Obsidian 标签，doc/* + domain/*
code_anchor: []               # 关联代码路径，必须真实存在
---
```

- `status: living` = 持续更新（roadmap、next-slices、changelog、本页）。
- `status: implemented` = 提案已落地，保留作决策依据。
- 新增文档必须在本页登记，否则 `check_docs.py` 会报「未被索引」时先补索引。

## 防漂移门闸

```bash
python scripts/check_docs.py          # error 退出码 1；warning 只提示
python scripts/check_docs.py --warn-only
```

校验范围：

- frontmatter 必填字段、status 枚举、日期格式、`code_anchor` 路径存在；
- 文档间 `docs/*.md` 引用与相对链接目标存在；
- `data-model.md` 表名 ⊆ 代码 `__tablename__`（规划表见白名单）；
- `event-catalog.md` 事件 ⊆ `backend/app/shared/events/domain/catalog.py`；
- `mcp-tools.md` 工具名与总数 ⊆ `backend/app/agent/api/mcp_server.py`；
- 反向覆盖率（代码有、文档无）输出 warning，进 [roadmap](roadmap.md) 缺口表。

CI 在 `.github/workflows/ci.yml` 中把 `check_docs.py` 与 ruff / pytest 一起跑。

## 用 Obsidian 管理与查看

1. Obsidian →「打开文件夹作为仓库」→ 选 `docs/`。
2. `tags` 直接进标签面板（`doc/reference`、`domain/trading` 等可折叠）。
3. `aliases` 让中英文名都能被快速切换器搜到。
4. 图谱视图自动按文档间链接生成；本页是图谱中心。
5. 建议把 `docs/.obsidian/workspace.json` 加入 `.gitignore`（个人布局不入库）。

## 维护规则

- **一篇文档一个主题**：落地日志进 [changelog](changelog.md)，不往规范文档里塞流水账。
- **唯一事实来源**：字段/事件/工具以代码 + 本页校验为准；文档先改、代码后改的领域（事件、工具）以文档驱动。
- **新增术语**：先登记 [glossary](glossary.md) 再写代码。
- **新增文档**：建文件 → 加 frontmatter → 在本页登记 → 跑 `check_docs.py`。
