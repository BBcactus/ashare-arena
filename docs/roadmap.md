# 路线图与梳理清单（Roadmap）

> 记录「已梳理」与「待梳理」的边界，避免遗漏。**当前阶段：文档梳理已完成，进入实现（第一切片：shared 内核 + marketdata）。** 每落地一片就更新第六节。

## 一、已梳理（wiki 已记录，✅）

| # | 文档 | 覆盖内容 |
|---|---|---|
| 1 | `CLAUDE.md`（根） | 项目目标 / 架构入口 / 铁律 6 条 / 文档索引 |
| 2 | `docs/architecture.md` | 9 领域四层 / 事件中枢 / Agent Bridge / 多租户 / 目录全貌 |
| 3 | `docs/glossary.md` | 术语表 8 类（交易/时段/agent/桥接/竞技/数据/技术/可观测） |
| 4 | `docs/time-semantics.md` | 交易日时间轴 / 双时间戳 / 三对齐 / 交易日历实现 / 可重放 |
| 5 | `docs/agent-cycle-and-arena.md` | 创建-订阅-唤醒循环 / 四循环 / reflect产出结构 / Role/Playbook/Plan / 四赛制 |
| 6 | `docs/agent-bridge.md` | 桥接接口 / 会话生命周期 / 容错契约 / pairing code |
| 7 | `docs/observability.md` | trace / log / metrics / audit 四支柱 |
| 8 | `docs/reuse-and-build.md` | 复用四档清单 + 数据源决策 |
| 9 | `docs/data-source-inventory.md` | 240+ 端点 / 表 schema / 算法 / 9 条坑 |
| 10 | `backend/CLAUDE.md` | 后端 rules：DDD 四层 / 命名 / 返回结构 / 时间 / 错误 / 风控 / 事件 / 可观测 / 技术栈 |
| 11 | `frontend/CLAUDE.md` | 前端 rules：组件统一 / 四类组件用法 / 数据获取 / 颜色 token / 响应式 / 交付 |
| 12 | `docs/trading-engine.md` | 撮合引擎：订单状态机 / 下单时序 / 五档吃单算法 / 账务规则 / 撤单+资金冻结解冻 / gap 码 |
| 13 | `docs/trading-rules-reference.md` | 真实 A 股交易规则基准（涨跌停精确计算 / 价格笼子 / 申报单位 / 费用口径 / 交收三态 / 临时停牌） |
| 14 | `docs/risk-control.md` | 风控引擎（三层 / Role mandate / 限额 / 熔断 / 四闸门 / 四道关） |
| 15 | `docs/account-ledger.md` | 账户资金模型（资金三态 / 四表 / T+1 / 对账不变量） |
| 16 | `docs/collection-schedule.md` | 采集调度表（常驻进程 / 交易日时间轴 / 锁与租约） |
| 17 | `docs/mcp-tools.md` | MCP 工具清单（交易6对齐券商柜台 / 行情6 / 分析5 / 唤醒3 / 字段级schema） |
| 18 | `docs/backtest-engine.md` | 回测引擎（同链路重放 / 防未来函数 / 评估指标） |
| 19 | `docs/security.md` | 安全细则（认证/授权/风控/防自激/apikey 生命周期/注入防护/隔离） |
| 20 | `docs/notification.md` | 通知通道（三方向 / Push 唤醒通道 / 可靠性 / 优先级映射 / 通知模板） |
| 21 | `docs/testing.md` | 测试规范（金字塔 / 交易规则精确单测 / 回测对拍 / 数据质量） |
| 22 | `docs/frontend-pages.md` | 前端页面结构（5 栏 行情/自选/对话/大赛/我的 / 组件树 / 数据获取 / 图表封装） |
| 23 | `docs/deployment.md` | 部署运维（环境隔离 / 服务拓扑 / CI/CD / 备份 / 监控告警） |
| 24 | `docs/config-and-decoupling.md` | 高内聚低耦合 + 配置分离（耦合两条路 / 配置四分类 / 配置服务统一入口） |
| 25 | `docs/agent-listener.md` | 本地常驻监听进程（长连接+轮询兜底 / 本机无头唤起 / 权限分级 full·held / 限流隔离） |
| 26 | `docs/agent-onboarding.md` | 首次配置向导（边界配置5问 / 档位→mandate / 用户只定边界·agent自主决策） |
| 27 | `docs/contest-config.md` | 比赛赛制参数化（赛期/资金/约束/淘汰/奖励/token预算/记忆 7 组参数，管理员后台配） |
| 28 | `docs/data-model.md` | 全项目数据字典（证券行情/事件中枢/身份/agent状态/交易/比赛/横切 7 领域表+字段+关系） |
| 29 | `docs/event-catalog.md` | 事件类型目录（market/risk/trading/agent/schedule/system/contest/human 8 类 40+ 事件） |
| 30 | `docs/api-reference.md` | REST API 清单（前端调用，统一 /api/v1 + envelope + 错误码，与 MCP 并行） |
| 31 | `docs/data-source-port.md` | 数据源适配器接口（Port 抽象 / Quote·Kline·Snapshot·News / Adapter 清单 / 10 条硬约束） |

## 二、已聊但记录零散（⚠️ 需补强成系统）

| # | 主题 | 现状 | 补到哪 |
|---|---|---|---|
| A | **风控引擎细则** | ✅ 已补 → `docs/risk-control.md`（三层/mandate/限额/熔断/四闸门） | 完成 |
| B | **撮合 / 订单状态机** | ✅ 已补 → `docs/trading-engine.md`（时序图 + 五档吃单 + 账务 + gap 码） | 完成 |
| C | **账户 / 资金模型** | ✅ 已补 → `docs/account-ledger.md`（资金三态/四表/T+1/对账） | 完成 |
| D | **MCP 工具清单** | ✅ 已补 → `docs/mcp-tools.md`（20工具/交易6对齐柜台/统一返回） | 完成 |
| E | **采集任务调度表** | ✅ 已补 → `docs/collection-schedule.md`（进程/时间轴/锁与租约） | 完成 |
| F | **前端页面结构** | ✅ 已补 → `docs/frontend-pages.md`（8页/组件树/数据获取/图表封装） | 完成 |
| G | **回测引擎** | ✅ 已补 → `docs/backtest-engine.md`（同链路重放/防未来函数/评估指标） | 完成 |
| H | **安全细则** | ✅ 已补 → `docs/security.md`（认证/授权/防自激/apikey/注入/隔离） | 完成 |
| I | **通知通道** | ✅ 已补 → `docs/notification.md`（三方向/通道/可靠性/优先级） | 完成 |
| K | **测试规范** | ✅ 已补 → `docs/testing.md`（金字塔/精确单测/对拍/数据质量） | 完成 |
| J | **部署 / 运维** | ✅ 已补 → `docs/deployment.md`（环境/拓扑/CI/CD/备份/监控） | 完成 |
| L | **高内聚低耦合 / 配置分离** | ✅ 已补 → `docs/config-and-decoupling.md`（耦合两条路/配置四分类/统一入口） | 完成 |
| M | **Agent Listener（本地监听）** | ✅ 已补 → `docs/agent-listener.md`（长连接+兜底/本机唤起/权限分级/限流隔离） | 完成 |

## 三、尚未梳理（❌ 缺口）

（暂无 —— A~K 已全部梳理完成）

## 四、前后端 rules 待补

**backend/CLAUDE.md**（已覆盖 DDD/命名/返回/时间/错误/风控/事件/可观测）待补：
- 数据源适配器模板（新增一个数据源的完整步骤）
- MCP 工具编写模板（含 `{fact,gap,evidence,as_of}` 完整示例）
- 测试规范 → 已落 `docs/testing.md`，backend/CLAUDE.md 加一句指向

**frontend/CLAUDE.md**（已覆盖组件统一/四类组件/数据获取/颜色/响应式/交付）待补：
- 页面结构约定 → 已落 `docs/frontend-pages.md` §二（5 栏 + 组件树）
- 数据获取细化 → 已落 `docs/frontend-pages.md` §三（queryKey/乐观更新/三态）
- 图表统一 → 已落 `docs/frontend-pages.md` §四（KlineChart/IntradayChart/DepthChart/SectorHeatmap）

## 五、梳理顺序建议

按依赖优先级（上游先定，下游才能写）：

1. **trading 域核心**：风控引擎（A）→ 撮合/订单状态机（B ✅ 已完成）→ 账户/资金模型（C）
2. **agent 的「手」**：MCP 工具清单（D）
3. **marketdata 的「眼」**：采集任务调度表（E）
4. **agent 的「脑」**：回测引擎（G）——依赖 A/B/C 定完
5. **横切**：安全细则（H）/ 通知通道（I）/ 测试规范（K）
6. **外围**：前端页面结构（F）/ 部署运维（J）

## 六、实现进度（代码）

### ✅ 已落地：shared 内核 + marketdata 第一切片（2026-11-19）

- `backend/app/shared/kernel/`：`time`（时段边界 + 双时间戳 + `snapshot_as_of`）、`trading_rules`（板块/涨跌停/申报单位/费用）、`errors`（DomainError 体系）、`result`（`{fact,gap,evidence,as_of}`）、`trace`、`envelope`
- `backend/app/shared/infra/`：`calendar`（从指数日线倒推，不硬编码节假日）、`cache`（TTL + 防击穿）、`raw_store`（先落盘 JSONL）
- `backend/app/marketdata/`：domain models/ports、东财适配器（行情/五档明确 gap/K 线/涨停池/龙虎榜/板块资金流/日历）、腾讯五档适配器、用例（GetQuote/GetDepth/GetKline/GetIndexKline/GetZtPool/GetDragonTiger/GetSectorFlow）、REST `/api/v1/market/*`、容器组装
- 真实数据源已抽查通过：行情、五档、K 线、涨停池（41 只）、龙虎榜（82 条）、板块资金流（100 条）
- 单测 55 条通过、ruff 全绿：时段边界 / 日历 / 涨跌停与费用 / 数据源解析 fixture / gap 不当 0 / 涨停池时点解析

### ⏭ 下一片

- `agent` 域：MCP Server 注册行情 6 工具（复用同一批用例）
- 采集调度（`system`）：涨停池/龙虎榜/资金流定时落库 + 交易日历初始化
- `trading` 域：账户账本 + 撮合引擎（先资金三态与 T+1）
