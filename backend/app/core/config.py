"""应用配置：统一从环境变量 / .env 读取。"""
from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # 服务
    app_name: str = "ashare-arena"
    app_env: str = "dev"
    host: str = "0.0.0.0"
    port: int = 8700
    log_level: str = "info"

    # 数据库
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/ashare_arena"

    # Redis / 队列
    redis_url: str = "redis://localhost:6379/0"

    # 行情数据源（东财公开接口）
    eastmoney_base: str = "https://push2.eastmoney.com"
    eastmoney_his_base: str = "https://push2his.eastmoney.com"
    eastmoney_ex_base: str = "https://push2ex.eastmoney.com"

    # 采集 / 缓存
    raw_store_dir: str = "data/raw"
    raw_store_enabled: bool = True
    http_timeout: float = 10.0
    quote_ttl: float = 20.0
    kline_ttl: float = 20.0
    snapshot_ttl: float = 60.0

    # 防护层
    api_token: str = ""
    cors_origins: str = "http://localhost:5173"
    rate_limit_per_min: int = 120

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
