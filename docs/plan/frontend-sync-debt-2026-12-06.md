---
title: 前端同步欠账盘点（2026-12-06）
aliases: [frontend-sync-debt, 前端同步欠账]
status: draft
updated: 2026-12-06
tags: [doc/plan, domain/ui, doc/frontend]
code_anchor: [frontend/src/pages/NewsPage.tsx, frontend/src/lib/event-catalog.ts, backend/app/marketdata/infrastructure/sync_repository.py]
---

# 前端同步欠账盘点（2026-12-06）

> owner 反馈「后端改了很多，前端没同步，感知不到」。本片先补点名的资讯 url 跳转，
> 再把「后端已出、前端没接」的存量按可交付粒度列成表。口径：**只认已落到
> `origin/develop` 的 REST 字段 / 事件 / 工具**，不把 MCP-only 能力算成前端欠账。

## 一、本次已补（直接可见）

| 能力 | 后端落点 | 前端改动 |
|---|---|---|
| 资讯原文链接 `url` | `backend/app/marketdata/infrastructure/sync_repository.py:3604`（`search_news`）、`:3682`（`search_news_dedup_page`）；采集侧 `backend/app/marketdata/application/collect_news.py:71` | `frontend/src/lib/types.ts` 的 `NewsItem` 补 `url`；`frontend/src/pages/NewsPage.tsx` 标题变原文链接（新窗口、`rel="noopener noreferrer"`，无 url 仍是纯文本）；`frontend/src/components/market/news-mini-card.tsx` 有 url 的整条打开原文，无 url 退回资讯页 |
| 资讯平台分级 `severity` | `backend/app/marketdata/infrastructure/models.py:496`；读模型同上两条 | `NewsItem` 补 `severity`；资讯页只渲染 P0/P1 徽标（P2 是默认档，不渲染避免满屏噪音），并带 `title` 说明分级口径 |
| 交易复盘节律事件 `schedule.trading_review` | `backend/app/shared/events/domain/catalog.py:26`（常量）、`:87`（P2）、`:233`（中文名与说明） | `frontend/src/lib/event-catalog.ts` 补同名条目，事件页筛选、订阅页名称、动态里的类型标签不再露出原始 type |

`GET /news` 本来就是 `api_ok(result.to_dict())` 直出仓储 dict（`backend/app/marketdata/api/routes.py:617`），
两条读路径都已带 `url`/`severity`，**后端不需要补 DTO**。

## 二、存量欠账清单

优先级：P0 = owner 已点名/影响日常判断；P1 = 有明显使用场景但要做页面或联动；P2 = 字段级小补或低频入口。

| # | 后端能力 / 字段 | 后端落点 file:line | 前端现状 | 是否要补 | 优先级 |
|---|---|---|---|---|---|
| 1 | 资讯原文 `url` | `backend/app/marketdata/infrastructure/sync_repository.py:3604`、`:3682` | 本次已补 | 已完成 | P0 |
| 2 | 资讯分级 `severity` | 同上；`backend/app/marketdata/infrastructure/models.py:496` | 本次已补 P0/P1 徽标 | 已完成 | P1 |
| 3 | 事件 `schedule.trading_review` | `backend/app/shared/events/domain/catalog.py:26`、`:87`、`:233` | 本次已补前端事件目录 | 已完成 | P1 |
| 4 | `memory_search` 工具 | `backend/app/agent/api/mcp_server.py:2346` | 工具清单 `agent-tools-panel.tsx` 走 `useMyAgentTools` 数据驱动，自动出现 | 否 | — |
| 5 | `news_get` 关键词 `q` | `backend/app/agent/api/mcp_server.py:1266` | 资讯页搜索已透传后端 `q`（`useNewsList`） | 否（已接） | — |
| 6 | agent 级联网开关 | `backend/app/identity/api/user_routes.py:858`（PUT 路由） | `frontend/src/components/agents/agent-web-access.tsx` 已有开关 | 否（已接） | — |
| 7 | 订阅 `where` 正则 / 子串过滤 | `backend/app/shared/events/application/subscription.py:406`–`:435`、`backend/app/shared/events/domain/matching.py:132` | 订阅详情只读展示 `where` JSON（`frontend/src/components/agents/subscription-detail.tsx:183`），编辑面板刻意只改 `on` 与预算 | 是（编辑入口） | P2 |
| 8 | 个股涨速 `GET /market/speed/{code}` | `backend/app/marketdata/api/routes.py:123` | 前端无调用；个股详情指标网格没这一项 | 是（详情页加一格） | P2 |
| 9 | 相对强度 `GET /market/relative-strength/{code}` + 榜单 | `backend/app/marketdata/api/routes.py:492`、`:513` | 已补：行情页「相对强度」榜单 + 个股详情相对强度卡（2026-12-07） | 已完成 | P1 |
| 10 | 板块涨速 `GET /market/sector-speed/{code}` | `backend/app/marketdata/api/routes.py:134` | 前端无调用，板块详情只有资金流/成分 | 是 | P2 |
| 11 | 涨停原因 `GET /market/zt-reasons` | `backend/app/marketdata/api/routes.py:288` | 涨停池卡片已展示 `reason`（`frontend/src/components/market/limit-up-board.tsx:94`、`:321`） | 否（已接） | — |
| 12 | 交易复盘成绩包 | `backend/app/agent/application/trading_review.py` | 事件详情能看到 payload JSON，但没有「复盘」专门视图 | 观察（先看 agent 用不用） | P2 |
| 13 | 外盘按市场分时采集 | `backend/app/marketdata/application/sync_extras.py`（`only_due`） | 顶部外盘条 + 指数页已展示（`/market/index-snapshot` 的 `overseas`） | 否（已接） | — |
| 14 | 板块成分实时价 | `backend/app/marketdata/api/routes.py`（`/sector/{code}/members`） | `frontend/src/components/market/sector-detail.tsx` 已接现价/涨跌幅 | 否（已接） | — |
| 15 | 数据源路由切换 | `backend/app/system/api/admin_datasource_routes.py` | `frontend/src/pages/admin/source-routing-card.tsx` 已有 | 否（已接） | — |
| 16 | 飞书入站 / 派生通知 | `backend/app/notification/`、`/channels/feishu/*` | 无前端配置入口，当前按 env/绑定配置 | 否（当前设计，未承诺 UI） | — |

## 三、排查方法与边界

- 事件目录用脚本比对：后端 `EVENT_SEVERITY` 64 条 vs 前端 `EVENT_TYPES` 63 条，差集只有
  `schedule.trading_review`，本次补齐后两边一致。
- 行情侧把 `backend/app/marketdata/api/routes.py` 的全部路由与前端 `apiGet` 路径做差集，
  得到第 8–11 项；其中 `/market/overseas`、`/market/seal-snapshot/{code}` 属于「同一数据
  已由其它接口带出」，不算欠账。
- agent 侧重点核对了 12-03 至 12-06 的提交：`memory_search`、agent 级联网开关、
  记忆整理/交易复盘事件、`where` 过滤，前三个已接或数据驱动，`where` 编辑入口仍缺。
- 未覆盖：trading / competition / identity 的 REST 字段与前端逐项比对（本轮只按
  「owner 点名的资讯 + agent + 行情」三条线排查），需要时再开一轮。

## 四、验证

- 前端：`npm run typecheck` / `npm run lint` / `npm run test`（326 passed）/ `npm run build`
  （2853 modules）。
- 手动：资讯页有 `url` 的标题点击新窗口打开原文；`url` 为空的标题不可点；行情页资讯小卡
  有原文的整条打开原文，无原文的进 `/market/news`。
