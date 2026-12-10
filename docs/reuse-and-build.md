---
title: 复用与自建决策
aliases: [Reuse and Build, 复用]
status: stable
updated: 2026-12-10
tags: [doc/reference, domain/shared]
code_anchor: []
---

# 复用与自研边界（Reuse & Build）

> 铁律：**能开源就开源，能迁移就迁移，绝不重复造轮子。** 全项目模块分四档，只有第 ④ 档必须自研。

## ① 直接用开源（零自研，已选型）

| 模块 | 选型 | 用途 |
|---|---|---|
| Web 框架 | FastAPI | REST + MCP HTTP transport |
| ORM / 驱动 | SQLAlchemy 2.0 async + asyncpg | 数据访问 |
| 迁移 | Alembic | 表结构版本管理 |
| 数据库 | PostgreSQL 16 | 主存储 |
| 缓存/队列后端 | Redis 7 | arq 队列后端 + 缓存 |
| 异步任务队列 | arq | 采集/agent 长任务的可靠执行（下单不走队列，写表 + 轮询撮合） |
| 调度 | APScheduler (AsyncIOScheduler) | 定时采集、cron tick |
| 校验/配置 | pydantic v2 + pydantic-settings | 请求校验 + 环境变量 |
| HTTP 客户端 | httpx (AsyncClient) | 全异步抓取 |
| 数据处理 | pandas | 数值计算（丢线程池） |
| MCP 协议 | mcp（官方 SDK） | MCP Server 实现 |
| 结构化日志 | structlog | 全链路日志（带 trace_id） |
| 指标 | prometheus-client | 技术/业务指标采集 |
| 前端框架 | React 18 + TypeScript + Vite | — |
| 样式 | Tailwind CSS + shadcn/ui | 组件统一（见 frontend/CLAUDE.md） |
| 图表 | ECharts | K线/分时/水位图 |
| 服务端状态 | TanStack Query | 数据获取 |
| 客户端状态 | zustand | UI 状态 |
| 路由 | react-router-dom | 前端路由 |
| 图标 | lucide-react | 图标统一 |

## ② 迁移旧项目（已经造好的轮子，别重写）

来源：早期研究实现的 240+ 端点 + 算法 + 表结构（已跑通）。

| 资产 | 迁移方式 |
|---|---|
| 240+ 个 REST 端点抓取逻辑 | 从 `requests` 适配到 `httpx.AsyncClient`，其余逻辑照搬 |
| 数据表 schema | 迁到本项目 Alembic 迁移 |
| 板块水位算法（share / rank_pct 横截面名次 / crowd 前 5 日均值 / share_delta = 当日 − 上一已收盘交易日） | 照搬（口径见 glossary「板块水位」） |
| 涨停判定阈值（主板 9.7 / 创业科创 19.5 / 北交 29.5） | 照搬 |
| 连板数（窗口函数 grp + row_number()-1） | 照搬，注意那个 -1 |
| 情绪态 / 题材归因 / 封单曲线 | 照搬 |
| 9 条数据源坑（软限流/UTF-8/涨停池15:05/财联社不翻页…） | 见 docs/data-source-inventory.md |

**数据源决策（已拍板，2026-11-19）**：制定**统一数据标准（Port）+ 数据源适配器（Adapter）**，可随时切换源、后续接 level2。

- **主源**：东财公开接口（含个股日线自采集 + 每日检查回补）。
- **备用源**：akshare（同为东财数据，作对拍/兜底）。
- **未来**：level2 等更高频数据源。
- 关键约束：**数据标准先行**——marketdata 领域先定统一数据契约（OHLCV/分时/逐笔/板块/龙虎榜等标准 schema），底层源换成什么都不影响上层。

## ③ 参考开源设计（看它怎么想，业务语义自己写）

| 模块 | 参考对象 | 借鉴什么 | 自己写什么 |
|---|---|---|---|
| Agent Bridge | `Fei2411/Agent-Bridge`、`raysonmeng/agent-bridge`、`xx025/openab` | 桥接骨架、多 agent 连接、会话管理 | A股上下文包注入、交易操作事件回收 |
| 唤醒循环 | 早期设计 `spec/agent-cognition.md` | 多唤醒通道、pairing code、四循环 | 事件中枢、订阅、注意力预算 |
| 回测引擎 | backtrader / qlib | 事件驱动回测骨架、绩效指标 | **时点上下文重放**（我们独有的"agent 当时看到什么"；目标态，当前只有策略快照回放与贴板排队回放两条脚本） |
| 接入 | 自助接入（install.md / skill.md / pairing code） | 自助接入流程 | A股交易规则 Skill |

## ④ 必须自研（业务核心，无现成）

| 模块 | 为什么必须自研 |
|---|---|
| **事件中枢 + 订阅 + 唤醒循环** | 项目灵魂（创建-订阅-唤醒），无开源对应 |
| **风控引擎** | "执行归风控"，价格笼子/仓位上限/熔断，业务特有 |
| **赛制 + 战绩** | 四赛制/爆仓/胜率→爆仓率→收益，业务特有 |
| **A股算法** | 板块水位/情绪态/题材归因/封单曲线，无开源 |
| **时点上下文重放** | 目标：回测/复盘/审计共用的"agent 视角"重建（未实现；当前回测是两条独立只读脚本，复盘只做实盘数据聚合） |
| **Agent Bridge 的 A股语义** | 注入的是 A股上下文包，收的是交易操作事件 |

## 决策记录

- [x] **数据源**：统一数据标准 + 适配器可切换；主源东财 + akshare 备用 + 未来 level2
- [x] **接入方式**：pairing code 自助接入（见 docs/agent-bridge.md §1.1）
- [x] **命名对齐**：Agent Bridge / session / wake / subscribe / pairing code 对齐业内
