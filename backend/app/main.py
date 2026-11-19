"""ashare-arena 后端入口。

目录结构（DDD 四层 + 9 领域，详见 backend/CLAUDE.md）：
  core/        —— 配置、日志、依赖注入
  shared/      —— 共享内核：kernel / security(防护层) / infra / events(事件中枢)
  marketdata/  —— 市场数据（数据源适配器，统一数据标准可切换源）
  analysis/    —— 分析（板块水位 / 情绪态 / 题材归因）
  strategy/    —— 策略（Role / Playbook / Plan）
  trading/     —— 交易（订单状态机 + 风控）
  agent/       —— 编排（Agent Bridge + MCP Server + 订阅/唤醒）
  identity/    —— 身份接入（pairing / apikey 认证授权配额）
  competition/ —— 竞技（赛制 / 战绩 / 排行榜）
  system/      —— 系统调度（dispatcher + 定时任务）
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import settings


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 启动时：初始化连接池、调度器等（后续填充）
    yield
    # 关闭时：优雅释放资源


app = FastAPI(title=settings.app_name, version="0.1.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health", tags=["system"])
async def health() -> dict:
    return {"ok": True, "app": settings.app_name, "env": settings.app_env}


@app.get("/", tags=["system"])
async def root() -> dict:
    return {"name": settings.app_name, "docs": "/docs", "health": "/health"}
