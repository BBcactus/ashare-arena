---
title: 路由清单（占位，尚未生成）
aliases: [standards-routes, 路由清单]
status: draft
updated: 2026-11-23
tags: [doc/standards, doc/contract]
code_anchor: [backend/app, scripts/check_docs.py]
---

# 路由清单（占位）

> **本文件目前是占位，内容尚未生成。** 它存在是为了让
> `docs/standards/api-contract.md` 里「完整路由清单将由后续切片生成」这个引用不悬空——
> `scripts/check_docs.py` 会校验所有被反引号引用的 docs 相对路径必须真实存在。

## 规划

- **生成方式**：后续切片新增 `scripts/gen_route_docs.py`，遍历 `backend/app/**/api/*.py` 的
  FastAPI 路由，按域（marketdata / analysis / strategy / trading / competition / agent /
  system / identity / notification / shared）输出每个端点的「方法 / 路径 / 查询参数 /
  请求体字段 / 响应顶层字段 / 权限点」
- **校验方式**：由 `scripts/check_docs.py` 增加反向覆盖率检查——**代码里有的路由，本文件必须写到**，
  缺的以 warning 形式进 `docs/roadmap.md` 缺口表
- **为什么值得做**：`docs/standards/api-contract.md` 的语义对照表是人工维护的，
  会漂移；路由清单由代码生成，不会漂移。两者互补：前者定规范，后者记事实。

## 在此之前怎么查

`http://127.0.0.1:8700/docs`（Swagger）与 `GET /openapi.json` 是当前唯一的事实来源。
