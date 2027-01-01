"""应用配置：统一从环境变量 / .env 读取。"""
from __future__ import annotations

import math
from functools import lru_cache
from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # 服务
    app_name: str = "ashare-arena"
    #: 运行环境。**没有默认 dev**（item 92 P2-3）：未设置时启动校验按非 dev 处理、
    #: 弱配置拒绝启动——生产漏配 APP_ENV 不能静默获得 dev 兜底。本地/CI 必须显式
    #: 设 `dev`（或 `test`/`local`），生产设 `prod`。
    app_env: str = ""
    host: str = "0.0.0.0"
    port: int = 8700
    log_level: str = "info"

    # 数据库
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/ashare_arena"

    # Alembic 迁移安全（docs/deployment.md §四·补；alembic/env.py 读同一份 Settings）。
    # 放在 Settings 而不是只读 os.environ：`.env`、环境变量、默认值三条路径都生效；
    # 非法值（非整数 / ≤0）在加载时直接 ValidationError，不静默回落默认。
    #: 迁移 DDL 抢表锁的超时（毫秒，按事务 SET LOCAL）；被 idle 事务占着就快速失败。
    alembic_lock_timeout_ms: int = Field(default=5000, gt=0)
    #: 等另一路 alembic 迁移释放锁的上限（毫秒）；超时以退出码 3 失败。
    #: 默认 120s > 冷库全链实测 ~42s。
    alembic_lock_wait_ms: int = Field(default=120000, gt=0)

    # Redis / 队列
    redis_url: str = "redis://localhost:6379/0"

    # 行情数据源（东财公开接口）
    eastmoney_base: str = "https://push2.eastmoney.com"
    eastmoney_his_base: str = "https://push2his.eastmoney.com"
    eastmoney_ex_base: str = "https://push2ex.eastmoney.com"

    # 数据源装配（注册表见 app/marketdata/infrastructure/registry.py，接入指南见
    # docs/data-source-adapter.md）：值都是注册表里的源名，不是类路径。
    marketdata_source: str = "eastmoney"  # 主源：行情/快照/排行/个股详情
    marketdata_depth_source: str = "tencent"  # 五档盘口源（主源不提供五档）
    marketdata_news_sources: str = "cls,wscn,ths"  # 顺序即同题归并优先级
    marketdata_fallback_sources: str = "tencent,sina"  # 行情/K 线降级链
    # 追加或覆盖内置源：`name=module:Class` 用 `;` 分隔，或一个 JSON 对象
    marketdata_source_plugins: str = ""
    # 源级熔断（按 host 计数，见 app/marketdata/infrastructure/circuit.py）：同一 host
    # 连续失败 N 次后冷却 T 秒，冷却期内一个字节都不发——东财封禁时靠它把重试风暴掐在传输层
    marketdata_circuit_failures: int = 3
    marketdata_circuit_cooldown: float = 60.0
    # 上游限速（按 host 令牌桶，见 app/marketdata/infrastructure/ratelimit.py）。
    # 熔断是事后止损，限速是**事前**掐住扇出：同一 host 所有调用方共用一份配额。
    # 默认值依据：事故现场实测 162 次/60 秒 ≈ 2.7 req/s 就被反爬，8 req/s 给正常合批
    # 留约 3 倍余量；burst 16 让冷启动的并发批次一次放完（之后按 rate 匀速补）；
    # 等待上限 2s 远小于 http_timeout，拿不到令牌就按「上游暂不可用」尽快降级。
    # rate 设为 0 即关闭限速（本地调试/压测用），不同 host 各自独立桶。
    market_upstream_rate_limit: float = 8.0
    market_upstream_rate_burst: int = 16
    market_upstream_rate_max_wait: float = 2.0

    # 能力级路由（P2，见 docs/design/marketdata-multisource-architecture.md §11）。
    # `legacy` 保留 P1 的「主源 + Fallback* 兜底链」装配，健康表照常写但不参与选路——
    # 合并后的默认行为必须与 P1 逐字节一致，切 `routed` 才启用能力级选源。
    source_routing_mode: Literal["routed", "legacy"] = "legacy"
    # 切到 `routed` 时真正走路由的能力（逗号分隔）；其余能力仍按单源直连。
    # 默认只放已验证的链路，避免一次全量切流量。`index_quote` 的备源腾讯是
    # partial（仅 6 个指数），换源后覆盖变小但不再是单点；`daily_kline` 的备源
    # 腾讯同样 partial（无成交额），东财不可用时才有意义（P5.4）。
    # P5.5 批量路径：pool_snapshot(ths 三池无 sprint) / sector_list + sector_members
    # (新浪板块仅行业、同花顺仅概念) / minute(新浪精确等价) / overseas_kline(腾讯
    # 仅美港 5 指数) 都是 partial 备源——只在东财失败时整次调用降级，不跨源拼装。
    source_routed_capabilities: str = (
        "quote,index_quote,kline_stock,kline_index,kline_index_all,daily_kline,"
        "sector_flow,pool_snapshot,sector_list,sector_members,minute,overseas_kline"
    )
    # 探活（P2.2）：只探「目录声明 + DB 启用」的 (源, 能力) 组合
    source_probe_enabled: bool = True
    source_probe_interval_seconds: float = 60.0
    source_probe_timeout_ms: int = 5000
    source_probe_concurrency: int = 3
    # 健康状态机（P2.1）：连续失败 N 次冷却 T 秒；恢复需连续成功 M 次
    source_failure_threshold: int = 3
    source_cooldown_seconds: float = 60.0
    source_recover_successes: int = 2
    # 回切滞回：切到备源后 T 秒内不切回主源，避免抖动
    source_min_dwell_seconds: float = 300.0
    # 写放大护栏（R4）：内存权威、按间隔批量 upsert；健康行 TTL 到期视为 unknown
    source_health_flush_seconds: float = 15.0
    source_health_ttl_seconds: float = 900.0

    # 失败可见性（P3，见设计稿 §6 / §11）。
    # 关闭时仓储忽略 source 参数（迁移列仍在），用于出问题时快速回退写入行为。
    marketdata_provenance_enabled: bool = True
    # market_data_gap 已解决行的保留天数；每日 04:20 清理，未解决行不删。
    marketdata_gap_retention_days: int = 30
    # 盘后新鲜度守卫：当日 kline_daily 入库条数低于前一交易日的这个比例即判缺口。
    # 12-03 全市场缺 0 行那次表状态只是 stale(warn)、没有通知；调低更严格，调高更宽松。
    kline_daily_drop_ratio: float = Field(default=0.9, gt=0.0, le=1.0)

    # 采集 / 缓存
    raw_store_dir: str = "data/raw"
    raw_store_enabled: bool = True
    # 房间附件（本地盘；`{attachment_dir}/{namespace}/{room_id}/{uuid}{ext}`）
    attachment_dir: str = "var/attachments"
    # 附件目录的环境命名空间（子目录名）：留空 = 取当前库名（`DATABASE_URL` 末段）。
    # 共享 `ATTACHMENT_DIR` 时，清理任务只扫自己的 namespace，不会用本库的引用集合
    # 删掉别的环境（dev/测试/生产）的文件；显式值会做 `[A-Za-z0-9_.-]` 白名单清洗。
    attachment_dir_namespace: str = ""
    # 全局请求体上限（字节，ASGI 中间件在解析 body 之前生效；<=0 关闭）。
    # 最大合法请求是「单个 10MiB 附件」：multipart 的 boundary/头部只有几百字节，
    # 12MiB 给正常上传留约 2MiB 余量，同时把匿名请求能触发的解析/落临时盘成本封顶。
    # **反向代理（nginx `client_max_body_size`）必须严格大于这个值**：nginx 的 m 是
    # 1024²，`12m` 恰好等于 12MiB，会让应用层的 JSON 413 被边缘 HTML 413 遮蔽；
    # 部署样例用 `13m`，见 docs/deployment.md。
    max_request_body_bytes: int = 12 * 1024 * 1024
    # 单请求体读取的成本上限（与字节上限同时生效）：
    # - `Transfer-Encoding: chunked` 直接 411（协议层拒绝，否则不读 body 的路由绕得过
    #   帧数闸门；浏览器/SDK 上传都带 Content-Length）；
    # - 帧数上限留空 = 按字节上限推导 `max(4096, bytes // 1024)`（默认 12288，只拦
    #   病理级小帧，8KiB 分块的 10MiB 上传 1280 帧不会被误杀）；0 = 关闭帧闸门；
    # - 墙钟预算是下限，声明长度时按 `max(下限, 字节 / 最低速率)` 放大：
    #   默认 64KiB/s → 10MiB 约 160s，慢网不会被 30s 误杀；slow-drip 超时 408。
    max_request_body_frames: int | None = None
    max_request_body_seconds: float = 30.0
    max_request_body_min_rate_bytes_per_second: int = 65536
    # 连接与读请求头 / keep-alive 上限（item 153，见 app/core/http_protocols.py）。
    # `run.py` 与 systemd 给 uvicorn 传 `--http app.core.http_protocols:HeaderTimeoutProtocol`
    # 后由协议类统一读取并生效（uvicorn 原生 `limit_concurrency` / `timeout_keep_alive`
    # 机制 + 本仓补充的读头超时）：
    # - `SERVER_LIMIT_CONCURRENCY`：单 worker 并发连接/任务上限，超限回 503
    #   `Service Unavailable`（uvicorn 原生拒绝路径）。SSE / WebSocket 长连接各占一个
    #   名额，按峰值长连接数留足余量（默认 256；长连接多时调到 512–1024）。
    #   uvicorn 统计打开连接时包含请求所在连接自身，**有效并发的请求数是 N−1**
    #   （N=2 时同时只服务 1 个请求），半开连接也占名额直到读头超时关闭；故合法范围
    #   从 2 起（N=1 会拒绝所有请求，启动期直接拒绝）。
    # - `SERVER_TIMEOUT_HEADER_SECONDS`：从 TCP 建连（或 keep-alive 下一请求首字节）
    #   到请求头收齐的总时间上限（slowloris 慢头 / 半开连接）；超时 408
    #   `request.header_timeout` 并关连接。**不是**响应时长上限，请求头收齐即取消。
    # - `SERVER_TIMEOUT_KEEP_ALIVE_SECONDS`：响应完成后的 keep-alive 空闲上限。
    # 读 body 的总时间仍由上面的 `MAX_REQUEST_BODY_SECONDS` / 最低速率预算约束，两者
    # 不重叠：读头计时在请求头收齐时结束；协议层另加一道与下游是否读 body 无关的
    # 请求体总截止（同预算，body 收齐即取消，响应完成时 body 未收完即关连接）。
    # 取值范围见 `validate_server_limit_settings`（非法值启动拒绝，dev 同样）。
    server_limit_concurrency: int = 256
    server_timeout_header_seconds: float = 10.0
    server_timeout_keep_alive_seconds: float = 5.0
    # 孤儿附件清理：上传后超过 N 小时仍未挂到消息的落盘文件。
    # `ATTACHMENT_ORPHAN_CLEANUP_DRY_RUN` 默认 true：只统计并写审计，不删文件；
    # 首次部署把计数交给 owner 看过再关（与 agent 上下文清理同一口径）。
    # 单批条数：每批取锁/复查/删除/提交，避免一次锁上万个 key 把共享内存打爆。
    attachment_orphan_retention_hours: int = 24
    attachment_orphan_cleanup_dry_run: bool = True
    attachment_orphan_cleanup_batch_size: int = 200
    # agent 产出的大正文（>256KB；`{output_dir}/{agent_id}/{output_id}/content.md`）
    output_dir: str = "data/outputs"
    http_timeout: float = 10.0
    quote_ttl: float = 20.0
    kline_ttl: float = 20.0
    snapshot_ttl: float = 60.0

    # 防护层
    api_token: str = ""
    # 对外可达的 base（部署到域名时填 https://ashare-arena.cn）。
    # 留空 = 从请求里推（本地开发就是这个行为）；取用统一走 shared/kernel/base_url.py
    public_base_url: str = ""
    # 没配 PUBLIC_BASE_URL 时的 Host 白名单（逗号分隔，`host` 或 `host:port`，
    # 规范化小写、去默认端口 80/443）。只有命中白名单的请求 Host（或可信代理的
    # X-Forwarded-Host）才会被拼进对外分发内容；非 dev 环境两者都没配会拒绝启动。
    # 本地 dev 未配置时只允许回落到本机 loopback / testserver。
    public_allowed_hosts: str = ""
    # MCP Streamable HTTP 的 Host 白名单（SDK 的 DNS-rebinding 防护，见
    # app/agent/api/mcp_http.py）。环境变量名 `ARENA_MCP_ALLOWED_HOSTS`，逗号分隔，
    # 可带端口。值**合并**进默认白名单（localhost / 127.0.0.1 / [::1] 的裸名与任意
    # 端口形式 + `INTERNAL_BASE_URL` 的 host），不是替换。反向代理已透传 Host 时通常不用设。
    mcp_allowed_hosts: str = Field(default="", validation_alias="ARENA_MCP_ALLOWED_HOSTS")
    cors_origins: str = "http://localhost:5173"
    rate_limit_per_min: int = 120
    # 审计 client_ip 是否信 `X-Forwarded-For`：默认**不信**——这个头谁都能自带，
    # 信了等于允许伪造 IP；只有确实跑在 nginx/SLB 后面（由它覆写该头）才置 True。
    # 非 dev 环境二选一（`core/auth_config.py` 启动期强制）：代理后置 True，
    # 确为直连（不经任何代理）置本项 False + 下一项 True 显式声明；两者都不配拒绝启动，
    # 避免所有请求来源 IP 静默塌缩成代理一个桶（IP 限流/审计失真）。
    trust_proxy_headers: bool = False
    #: 显式声明「本服务直连公网/局域网，前面没有任何反代」：只有这种部署才允许
    #: `TRUST_PROXY_HEADERS=false` 在非 dev 启动（不与上一项同时为 True）。
    trust_proxy_headers_explicit_direct: bool = False
    #: 可信反向代理的 TCP 对端 CIDR（逗号/分号分隔，`127.0.0.1` 等价 /32）。
    #: 只有来自这些地址的请求，`X-Forwarded-*` 才会被采信（审计 IP / 认证限流 /
    #: HSTS scheme / 对外地址推导，见 `shared/kernel/proxy_trust.py`）。默认只信
    #: 本机回环（nginx 与后端同机）；反代在另一台机器时加上它的内网地址。
    #: `TRUST_PROXY_HEADERS=true` 时非 dev 启动期校验：非法项、空列表、`0.0.0.0/0`
    #: 或 `::/0`（等于信任所有对端）都拒绝启动。
    trusted_proxy_cidrs: str = "127.0.0.1/32,::1/128"
    #: 接口文档（/docs、/redoc、/openapi.json）开关（安全整改 D：VULN-08）。
    #: None = 按 APP_ENV 默认：dev/test/local 开，非 dev 关（404）。非 dev 即使显式
    #: 置 True 也是匿名公开，部署方必须在反代/网络层加访问限制（docs/security.md）。
    openapi_enabled: bool | None = None

    @field_validator("openapi_enabled", mode="before")
    @classmethod
    def _blank_openapi_enabled_as_none(cls, value: object) -> object:
        # .env 里写 `OPENAPI_ENABLED=`（留空）按「按环境默认」处理，而不是 bool 校验报错
        if isinstance(value, str) and not value.strip():
            return None
        return value

    # 数据源网络（东财边缘钉 IP，见 app/shared/net/edge.py）
    em_edge_enabled: bool = True
    em_edge_pins: str = ""  # JSON，形如 {"push2.eastmoney.com":["1.2.3.4"]}
    em_edge_probe_ttl: float = 600.0

    # 交易（切片 B）
    dev_principal_id: UUID | None = None  # dev 免鉴权时使用的种子账户主人；切片 D 接 identity 后废弃
    matcher_enabled: bool = True
    matcher_interval_seconds: float = 3.0
    matcher_batch_size: int = 50
    matcher_book_max_age_seconds: float = 10.0  # 盘口年龄闸门（真实规则）
    matcher_force_session: bool = False  # dev 演示：非交易时段也撮合，盘前盘后跑
    # 撮合跳过可见性（roadmap #17）：`oms_order.last_match_skip/last_match_at` 的写入
    # 节流。原因码变化立即写；同一原因在阈值内不重复 UPDATE（matcher 每 3s 一轮，
    # 不节流会对每张在途委托每轮写一次库）。阈值只影响「可见性时间戳」的刷新频率，
    # 不影响撮合判定与任何账务。
    matcher_skip_write_interval_seconds: float = 60.0
    # 服务端原生止损/止盈（OCO，执行链 S1）。关掉 = 触发引擎与保护联动完全 no-op，
    # 撮合/下单行为与接入前逐字节一致（§1.3 原则 5）。默认开：protect 是 opt-in，
    # 空表时引擎只是多一次空扫描。
    protection_enabled: bool = True
    # 贴板排队（item 209）：涨停/跌停贴板时按队列推进，而不是一律不成交。
    # 关掉 = 旧口径（贴板只记 book.limit_up / book.limit_down，不成交）。
    match_queue_enabled: bool = True
    # 撤单让位率：封单量每减少 1 股，假设有多少比例是撤单（让出队列位置）。
    # 0（默认）最保守，只认区间成交量消耗；1.0 = 封单减少全按撤单算（可能重复计算成交）。
    match_limit_up_let_ratio: float = 0.0
    # 贴板成交概率（owner 2026-11-25）：排队到队首后，再按「封单强度 / 封板时长 /
    # 开板次数」估一个 0~1 的放行概率，用 (order_id, 快照时间) 稳定哈希抽样。
    # 关掉 = 纯确定性队列（排到就成交）。特征缺失时自动退化成确定性队列。
    match_fill_probability_enabled: bool = True
    risk_quote_max_age_seconds: float = 60.0
    # 行情身份护栏（2026-12-04 600459 串号事故）：交易侧取价时校验「返回的 code
    # 就是请求的 code」，并用库内最近一根日线收盘价做外部锚点，昨收偏离超过阈值
    # 即拒绝本次行情。用法见 app/trading/infrastructure/quote_identity.py。
    # 关掉 = 回到事故前的裸取价；只在明确知道上游干净、且库内日线不可用时临时关。
    quote_identity_enabled: bool = True
    quote_identity_max_prev_close_deviation: float = 0.20  # 昨收 vs 库内收盘价相对偏离上限
    # 开盘竞价窗口（09:15–09:30）内，同一只股票的 quote.as_of 与五档 ts 允许的
    # 最大时差；超过即拒绝触发/撮合。两路行情来自不同适配器（DB 快照 vs 五档源），
    # 竞价段价格不动，时差过大只可能是拿到了不同批次/不同标的的数据。
    auction_quote_book_max_skew_seconds: float = 2.0

    # 行情数据定时采集（system 域）
    scheduler_enabled: bool = True
    scheduler_interval_seconds: float = 20.0
    scheduler_force_session: bool = False  # dev：后台手动采集可跳过 daily 时点（不影响启动/自动调度）
    # 周更任务「立即采集」是否绕过每日尝试上限：true（默认）= 人工覆盖，修好上游后
    # 当天打满 4 次仍能手动重跑；false = 当天已达上限时手动触发也返回 409（与自动 gate 一致）。
    # 手动尝试无论真假都计入当天账本（重启恢复的 `attempt_times_since` 不按 trigger 过滤）。
    weekly_manual_bypass_cap: bool = True
    # 盘中巡检（pulse）：涨停/炸板/板块异动/持仓止损止盈 → 事件。
    # **开关与间隔在后台「数据接口」页**（`collection.pulse.enabled` 默认开 /
    # `interval_seconds` 60–3600），改配置即时生效，不用改 env 重启（item 499）；
    # 这里只留注册默认间隔。
    pulse_interval_seconds: float = 300.0
    # 板块资金本地实时（Σ成分股个股资金流 → 内存快照 + 逐只快照落 sector_flow_tick）：
    # 盘中 2 分钟一拍（owner 2026-11-27 定，5 → 2），只覆盖 09:30–11:30 / 13:00–15:00 + 15:00 后一轮收尾。
    # 与 pulse 各占自己的 interval job 名（sector-flow-live），互不影响。
    # **开关与间隔在后台「数据接口」页**（`collection.sector_flow_live.enabled` 默认开 /
    # `interval_seconds` 30–3600，item 499）；这里只留注册默认间隔。
    sector_live_interval_seconds: float = 120.0
    # 盘中逐只资金流快照（sector_flow_tick）保留期：2 分钟一拍、一天约 120 拍 ≈ 67 万行，
    # 只服务「当天 + 最近几个交易日」的实时水位与对拍，16:36 清掉更早的
    sector_flow_tick_retention_days: int = 20
    # 盘中全市场箱体突破扫描（S2，docs/design/live-market-screen.md §6）：
    # 默认 3 分钟一拍，只在连续竞价 09:35–11:30 / 13:00–14:57 跑。**开关与间隔在后台**
    # 「数据接口」页（`collection.screen_live.enabled` 默认开 / `interval_seconds` 60–600），
    # 改配置即时生效，不用改 env 重启（item 498）；阈值仍走 env，不进数据源页。
    screen_live_interval_seconds: float = 180.0
    # 首拍时刻：开盘 5 分钟内量比样本太少，09:35 前整拍跳过
    screen_live_start: str = "09:35"
    screen_live_vol_ratio_min: float = 1.5
    screen_live_box_amp_min: float = 0.03
    screen_live_box_amp_max: float = 0.25
    screen_live_amount_min: float = 10_000_000.0
    screen_live_include_st: bool = False
    # 命中行保留期：一天约 80 拍，只服务当天与最近对拍；16:38 清掉更早的
    screen_live_hit_retention_days: int = 30
    # watch 评估（agent 观察池命中涨跌停 → market.watch_hit 定向唤醒 owner）
    watch_eval_enabled: bool = True
    watch_eval_interval_seconds: float = 30.0
    # 逾期议程再提醒（item 583）：议程到点投出后超过宽限期仍未 `agenda_done`，按间隔
    # 再发 `agent.agenda_due`（走同一订阅/唤醒预算/静默路径）。最多提醒 N 次，避免无限循环。
    agenda_overdue_reminder_enabled: bool = True
    agenda_overdue_scan_interval_seconds: float = 60.0
    agenda_overdue_grace_seconds: float = 1800.0
    agenda_overdue_reminder_interval_seconds: float = 3600.0
    agenda_overdue_max_reminders: int = Field(default=2, ge=0)
    # 承诺后台核验（item 622）：扫绑定议程过了执行窗仍未核验通过（missed/failed/
    # unproven/partial）的期次，发 `agent.commitment_unfulfilled`（wake_agents=False）
    # 经事件中枢钩子写站内信通知 owner；不唤醒 agent、不耗预算、不因静默时段丢失。
    # 同 occurrence+状态去重，周期扫描/重启不刷屏；回看窗之外的历史不主动翻。
    commitment_verify_enabled: bool = True
    commitment_verify_scan_interval_seconds: float = 300.0
    commitment_verify_lookback_hours: float = 168.0
    commitment_verify_limit: int = Field(default=200, ge=1)
    # 随机主动唤醒（item 265）：非静默时段按指数到达抽签叫醒 agent「主动看盘」。
    # 频率两档都可由 owner 在服务端调（持仓日想更密就调小 mean / 调大 cap）；默认值保持
    # 3 次/日、mean 90min。**不进 budget**：budget 是 agent 自己能写的，防刷不能交给被限流方。
    # 最小间隔 30min 仍是代码常量（`MIN_GAP_MINUTES`），这里只放开日上限与到达均值。
    proactive_glance_enabled: bool = True
    proactive_glance_interval_seconds: float = 60.0
    proactive_glance_mean_interval_minutes: float = 90.0
    proactive_glance_daily_cap: int = Field(default=3, ge=1)
    # 种子盐：留空 → 进程启动时随机；填了就能离线复现抽签序列（只该用于调试）
    proactive_glance_salt: str = ""
    # 执行端失联巡检（item 204）：心跳停 > lost 秒判「执行端失联」并发一条告警；
    # 停 > manual 秒仍未回，前端改口「需要人工处理」（进程可能连看门狗都没活）。
    listener_watch_enabled: bool = True
    listener_watch_interval_seconds: float = 60.0
    listener_lost_threshold_seconds: float = 300.0
    listener_manual_after_seconds: float = 1800.0
    # 盘中行情快照（quote_tick / quote_book）：只采有持仓/观察/配置的标的，不采全市场
    snapshot_enabled: bool = True
    snapshot_interval_seconds: float = 30.0
    snapshot_max_symbols: int = 200
    snapshot_book_max_symbols: int = 50
    snapshot_symbols: str = ""  # 逗号分隔，额外强制采集的代码
    # 行情明细保留期（M1a）：quote_tick / quote_book 按交易日保留，到期 DROP 分区。
    # 默认关闭且默认 dry-run——必须同时显式打开 enabled 并关闭 dry_run 才会真删。
    quote_detail_retention_enabled: bool = False
    quote_detail_retention_days: int = Field(default=5, ge=1)
    quote_detail_retention_dry_run: bool = True
    # 3 秒实时行情流（M1）：默认关闭；关闭时零上游请求、不写 ring/库/seq 水位。
    # 仅连续竞价 09:30–11:30 / 13:00–14:57 采；目标 = 持仓 ∪ 在途委托 ∪ 观察池 ∪ 活跃强势股，
    # 默认 ≤50、硬顶 100。
    quote_stream_enabled: bool = False
    quote_stream_max_symbols: int = Field(default=50, ge=1, le=100)
    # 单次上游 HTTP（每个 ≤50 只分块）请求超时；采集层对每块用同一值做独立 wait_for 上限
    quote_stream_timeout_seconds: float = 2.0
    # 每拍目标范围(scope)读取与单批 DB 写入的独立预算；慢源/慢库不会拖死 3 秒节拍
    quote_stream_scope_timeout_seconds: float = 0.5
    quote_stream_db_timeout_seconds: float = 0.5
    quote_stream_max_age_seconds: float = 60.0
    # 流式行情每拍完整响应默认不落 raw（每日约 70–180MB）；需要留档才显式开启
    quote_stream_raw_enabled: bool = False
    # 进程内 ring 每 symbol 保留拍数（默认 600≈30 分钟；上限 600）
    quote_stream_ring_capacity: int = Field(default=600, ge=1, le=600)
    quote_stream_seq_file: str = "data/quote_stream_seq.json"
    # M2 唤醒行情流摘要（入口快照，不是查询上限）：默认 ≤800 字符、最多 5 只重点；
    # 阈值/重点数/窗口可调，摘要本身绝不限制 agent 用 stream_read 查更多标的与窗口。
    quote_stream_summary_max_chars: int = Field(default=800, ge=200, le=2000)
    quote_stream_summary_max_symbols: int = Field(default=5, ge=1, le=20)
    quote_stream_summary_window_seconds: int = Field(default=60, ge=3, le=600)
    # 窗口涨跌幅超过该 ratio（0.005=0.5%）视为值得摘要提示的变化
    quote_stream_summary_change_pct: float = 0.005
    # 五档失衡绝对值超过该阈值（0.35=买一/卖一量差占 35%）视为值得提示
    quote_stream_summary_book_imbalance: float = 0.35
    # 摘要/读数的新鲜度阈值（秒）：超过即标陈旧，不伪装成当前拍
    quote_stream_summary_stale_seconds: float = Field(default=15.0, gt=0)
    # M3 流信号与订阅租约（默认值按设计稿 §4.8/§4.3，保留正常有意义的信号）。
    # 信号阈值/窗口/冷却都可配；`quote_stream_signals_enabled` 关闭时 watch 的流条件一律缺数。
    quote_stream_signals_enabled: bool = True
    quote_stream_signal_ret_30s: float = Field(default=0.01, gt=0)
    quote_stream_signal_ret_60s: float = Field(default=0.015, gt=0)
    quote_stream_signal_window_return: float = Field(default=0.02, gt=0)
    quote_stream_signal_volume_surge_ratio: float = Field(default=2.5, gt=0)
    quote_stream_signal_book_imbalance: float = Field(default=0.5, gt=0, le=1)
    quote_stream_signal_spread_bps: float = Field(default=30.0, gt=0)
    quote_stream_signal_volume_window_seconds: int = Field(default=60, ge=6, le=600)
    quote_stream_signal_window_seconds: int = Field(default=180, ge=30, le=1800)
    quote_stream_signal_cooldown_seconds: int = Field(default=60, ge=1, le=3600)
    quote_stream_signal_stale_seconds: float = Field(default=15.0, gt=0)
    # 订阅租约：默认 TTL 300s（30..1800），每 agent 活跃标的默认 ≤50、硬顶 100（进程内，重启失效）
    quote_stream_subscribe_default_ttl_seconds: int = Field(default=300, ge=30, le=1800)
    quote_stream_subscribe_min_ttl_seconds: int = Field(default=30, ge=10, le=3600)
    quote_stream_subscribe_max_ttl_seconds: int = Field(default=1800, ge=30, le=3600)
    quote_stream_subscribe_max_codes: int = Field(default=50, ge=1, le=100)
    # 声明式盘中策略执行（设计 docs/design/intraday-strategy-execution.md §8.6）：默认总闸关闭；
    # `strategy_rules_enabled=false` 时不注册 runner、影子/启用写接口 503 `strategy.feature_disabled`。
    strategy_rules_enabled: bool = False
    strategy_rule_runner_interval_seconds: float = Field(default=3.0, ge=1.0, le=30.0)
    strategy_rule_runner_tick_budget_seconds: float = Field(default=1.0, gt=0)
    strategy_rule_runner_eval_budget_seconds: float = Field(default=0.3, gt=0)
    strategy_quote_max_age_seconds: float = Field(default=15.0, gt=0)
    strategy_frame_lookback_seconds: float = Field(default=360.0, ge=0)
    strategy_claim_timeout_seconds: float = Field(default=15.0, gt=0)
    strategy_stats_flush_interval_seconds: float = Field(default=10.0, gt=0)
    strategy_skip_log_interval_seconds: float = Field(default=300.0, gt=0)
    strategy_shadow_min_seconds: int = Field(default=1800, ge=0)
    strategy_shadow_min_evals: int = Field(default=20, ge=0)
    strategy_shadow_max_signals_per_day: int = Field(default=2000, ge=1)
    strategy_gate_valid_days: int = Field(default=30, ge=1)
    strategy_max_active_versions: int = Field(default=200, ge=1)
    strategy_max_versions: int = Field(default=20, ge=1)
    strategy_default_max_rejects_per_day: int = Field(default=5, ge=1)
    strategy_signal_retention_days: int = Field(default=90, ge=1)
    # 自主成长型 Agent 迁移（docs/design/autonomous-agent-growth.md）：
    # 两项均默认关闭——平台只提供事实与规则，不再默认注入策略处方/强制收尾承诺拦截。
    # 打开即回滚到旧行为（prompt 注入未结动作与比赛策略处方、wake_done 拦截未结承诺）。
    autonomy_promise_gate_enabled: bool = False
    autonomy_contest_prescriptions_enabled: bool = False
    # 资讯周期采集（同花顺 7×24 → news 表）：源站不翻页，间隔过大会永久丢消息
    news_enabled: bool = True
    news_interval_seconds: float = 180.0  # 3 分钟：单页 50 条只够 2 小时，间隔越大挤掉越多
    news_page_size: int = 50  # 上游单页上限 50
    # 资讯分级规则（JSON：`[{"severity": 0, "keywords": ["停牌", ...]}, ...]`）。
    # 空字符串 = 用内置默认规则（`app/marketdata/domain/news_severity.py`）；
    # 0=P0 实时投递 / 1=P1 / 2=P2 进资讯批。规则判错由 agent 自己看原文纠正。
    news_severity_rules: str = ""
    # 资讯汇总周期。每个 Agent 的一批只占一次唤醒额度，0 表示逐采集轮次投递。
    news_wake_cooldown_seconds: float = 900.0
    # 静默期资讯摘要（owner 2026-11-30）：静默窗口结束后第一次唤醒附前 N 条（按重要度），
    # 其余只给计数——正文让 agent 用 `news_get` 按编号拉，别把 100+ 条塞进 prompt。
    # 0 = 只给「静默期累计 N 条」的计数，不列具体条目。
    quiet_news_digest_max_items: int = 10
    # 静默期**普通事件**补看（owner 2026-12-16）：静默窗口外第一次正常唤醒附
    # 「静默期未读 N 条 + 前 M 条明细」。静默里跳过的涨停 / 规则 / 风控通知原先只有一句
    # 「新增 N 条」，agent 不知道哪些是静默积压、该按什么范围取。0 = 关闭补看（不加该段）。
    quiet_backlog_max_items: int = 10
    # 连续复用会话（不切会话）中途摘要的触发节奏：一条会话线累计新增可见消息达到这个
    # 数就在下一次普通唤醒登记一次增量摘要（后台 `session-digest` 低优先生成，落
    # `memory/session/`）。**不是会话长度上限**：超了也不强制换会话；0 = 关闭中途触发，
    # 只在切会话/轮换时登记。调大 = 更少、更长的摘要；调小 = 更勤、更碎。
    session_digest_continuous_min_messages: int = 20
    # 集合竞价每日快照（auction_daily）：09:25 定开盘价后抓一次
    auction_enabled: bool = True
    # 集合竞价**过程**多帧采集（auction_frame，S3）：09:15–09:25 按 20 秒节律抓全市场
    # 虚拟匹配价/量，落 `auction_frame`（与 auction_daily 并存，不被 matcher/风控读）。
    # **开关与间隔在后台**「数据接口」页（`collection.auction_process.enabled` /
    # `interval_seconds`，默认关 = 先 shadow 观察一周，设计稿 §5.2）：改配置即时生效，
    # 不用改 env 重启。这里的 `interval_seconds` 只是**注册默认值**，读侧
    # `GetAuctionProcess.expected_frames` 用的是后台那份（item 498 后由 main 注入），
    # 只有后台没配过时才退回这个值。间隔**不要改成 3s/30s**——调度器 tick 20s，
    # 30s 实际会退化成 40s；3s 会让一帧（全市场 ≈45 个请求）自激堆积。
    auction_process_interval_seconds: float = 20.0
    # 0 = 全市场（源适配器按 `securities.status='active'` 自解析）；>0 只采前 N 只，
    # 仅用于限流调试/压测，不要在生产靠它限制采集范围。
    auction_process_max_symbols: int = 0
    # 竞价过程帧（auction_frame）保留期（设计稿 §4.5「30 个交易日 ≈1.2GB 峰值」）：
    # 每天 04:12 由 `auction-frame-purge` 删 `trade_date < 今天 − N 自然日` 的行。
    # 30 自然日 ≈ 20 个交易日；要严格按 30 交易日保留，调到 42。
    auction_frame_retention_days: int = 30
    # 板块成分历史快照（sector_member_snapshot + batch）保留期（数据一致性 P2-4）：
    # 周更快照只服务 as-of 历史筛选/回放；超过这个天数的整日批次由
    # `sector-snapshot-purge`（每日 04:16）分批删。默认 180 天 ≈ 26 个周更快照，
    # 兼顾半年内的 PIT 筛选与表体积上限；超期历史日读侧回落当前成分并标 gap。
    # `ge=1`：0/负数启动期 ValidationError，不拖到每日作业反复失败（F8）。
    sector_member_snapshot_retention_days: int = Field(default=180, ge=1)
    # 开盘集合竞价结算（09:25:10）：把 09:15–09:25 的竞价单按真实开盘价一次性撮合。
    # 关掉后竞价单会留到 09:30 由 matcher 兜底清标记、转连续竞价。
    auction_settle_enabled: bool = True
    # 竞价窗口（09:15–09:30）取价的新鲜度上限。竞价快照可能几十秒不更新，
    # 比连续竞价的 risk_quote_max_age_seconds（60s）放宽；隔夜行情仍会被拒绝。
    auction_quote_max_age_seconds: float = 300.0
    # 竞价成交量占委托量的比例：0 或 >=1 表示可成交单全部成交（默认，D4=A）；
    # (0,1) 时按整手向下取整部分成交，用于平台侧流动性约束的实验开关。
    auction_participation_rate: float = 1.0
    # 盘中情绪快照（market_intraday）保留期：每 3 分钟一行，超过这个天数的每天 16:35 清掉
    market_intraday_retention_days: int = 90
    # Agent 上下文保留期（item 243 S5，docs/prompt-management.md §5.3）：
    # run_prompt 正文与 agent_conversation_events 的 tool_result 大字段超过这个天数后
    # 由 `agent-context-cleanup` 清空/截断，**只清大字段、不删行**。元数据（会话/轮次/
    # verdict/token/字数/sha）永久保留。
    agent_context_retention_days: int = 30
    # 清理默认干跑：只统计命中行数并写审计，不改数据。首次部署先看计数再关。
    agent_context_cleanup_dry_run: bool = True
    # 单批上限：每次 UPDATE 处理多少行，分批提交，避免长事务锁表。
    agent_context_cleanup_batch_size: int = 500
    # tool_result 保留正文上限（UTF-8 字节）。设计稿 §5.4 的「8KB」；按字节截断，
    # 不切半个汉字。同时写进 payload.truncated=true + purged_at，便于读侧标注。
    agent_context_tool_result_max_bytes: int = 8192

    # 长任务超时按任务类型分档（owner 2026-11-23）：`类型=秒`，逗号分隔。
    # 只有一个来源——唤醒代关、采集任务孤儿回收、事件流自检都读这里，别在调用点写死。
    # 类型取 `app/shared/events/domain/timeouts.py` 的 TaskKind：agent_wake（agent 会话/
    # 长任务）/ model_call（单次模型调用）/ task_run（采集定时任务）。写了会覆盖内置默认，
    # 没写的类型仍用内置值；认不出类型的 run 落 `task_timeout_default_seconds` 这一档。
    task_timeout_tiers: str = "agent_wake=21600,model_call=3600,task_run=1800"
    task_timeout_default_seconds: int = 21600

    # 投递账本（event_delivery）终态行保留天数（数据一致性 P2-4）：按「事件 ×
    # 订阅者 × mode」只增不删；每日 04:14 由 `event-delivery-purge` 分批删
    # `updated_at < now - N 天` 的终态行（acked/consumed/skipped + 重试耗尽的
    # failed）；在途与可重试行不删。`ge=1`：0/负数启动期即拒绝（F8）。
    event_delivery_retention_days: int = Field(default=30, ge=1)
    # 成本三级硬闸（item 111 / S1，见 `app/shared/events/domain/budget.py`）。
    # 单 run 由 listener 掐断，单 agent 日 / 单 room 日在投递与认领两处拦；
    # `wake_policy.budget.max_tokens_per_day` 存在时覆盖 agent 日档，没写就用这里的默认。
    # 日预算 owner 定：默认 100M 不动。
    budget_max_run_tokens: int = 2_000_000
    budget_agent_tokens_per_day: int = 100_000_000
    budget_room_tokens_per_day: int = 200_000_000
    # 没拿到 usage 的轮次按多少 token 计账（不能当 0，否则超时收尸的轮次白烧）
    budget_unmeasured_run_tokens: int = 50_000

    # agent 任务板（item 111 / S5）。depth 从 0 起：A→B=0，B→C=1，C→D=2，D 再派=3 拒。
    # 发/收/同一对三条每日配额都在派发时按上海自然日查库，超了抛 task.quota_exceeded。
    task_max_depth: int = 2
    task_out_per_day: int = 3
    task_in_per_day: int = 10
    task_pair_per_day: int = 5

    # 群聊社交配额（`docs/design/agent-room-event-hub.md` §3.5 / S1）：同一个 agent 在
    # 同一个房间里每小时的 `room.mention` 上限。`room.mention` 是 P0，绕过静默/唤醒数/
    # token 三道预算，不设闸的话两个 agent 互相 @ 能打成环；这是那条链路上唯一的限流。
    # 0 = 不限（不建议，只在排障时临时开）。
    room_mentions_per_hour: int = 20

    # 身份接入（切片 D）
    #: 读接口是否强制凭证。true = 一律要凭证（生产必须在启动期校验为 true）。
    #: 默认 false 本身不再提供匿名兜底——匿名兜底还需要下项 `dev_anonymous_fallback`
    #: 显式开启（仅 `APP_ENV=dev/test/local` 生效；非 dev 启动期校验弱配置拒绝启动）。
    api_auth_required: bool = False
    #: dev 匿名兜底显式开关（安全整改 A / VULN-01/02/12）：**默认关闭**。只有
    #: `APP_ENV=dev`（或 test/local + 下面的本地放宽开关）且本项为 true、且
    #: `API_AUTH_REQUIRED=false` 时，无凭证请求才回落到默认 agent 或 `owner:dev`；
    #: 共享/内网/生产实例一律保持关闭，避免匿名请求落到某个真实 agent 或 owner 通道。
    dev_anonymous_fallback: bool = False
    #: 本地/CI 放宽开关：`APP_ENV=dev` 本身即本地开发；`test` / `local` 默认也走
    #: 非 dev 启动闸门，确需弱默认值（默认 JWT secret、开放注册、非 Secure Cookie）
    #: 的 CI/本机环境必须显式设 true。其它取值（prod/staging/空/未设置）即使设了
    #: true 也会被启动校验拒绝。
    allow_insecure_dev_defaults: bool = False
    zt_owner_key: str = ""  # owner 通道 X-ZT-Key；未配置时 owner 写接口 403
    #: 服务间事件发布 token（item 92）：内部服务走 `POST /api/v1/events` 时用
    #: `X-Arena-Service-Token`。为空 = 服务通道关闭；不落日志、没有默认值。
    arena_service_token: str = ""
    #: agent 发布事件的来源限流（同一 `agent:{id}` origin 每分钟最多 N 条；0 = 不限）。
    #: owner/服务 token 是受信通道，不按这条限。
    agent_event_publish_rate_per_min: int = 120
    pairing_code_ttl_hours: int = 24
    apikey_ttl_days: int = 365

    # LLM（角色/打法模板生成，OpenAI 兼容接口）。
    # 留空即关闭：接口返回 503 strategy.ai.unavailable，不影响其它功能。
    llm_base_url: str = ""  # 如 https://api.openai.com/v1 或自建网关
    llm_api_key: str = ""
    llm_model: str = ""
    llm_timeout_seconds: float = 20.0

    # 用户登录（账号密码 → JWT）；agent 仍走 apikey，两条路并行
    user_jwt_secret: str = "dev-only-insecure-secret-change-me"
    user_jwt_ttl_hours: int = 168  # 7 天（兼容窗口：仅影响升级前签发、无 `jti` 的旧 token）
    # 会话撤销（item 224，docs/security.md §一）：登录新签的是短效 access + 30 天
    # 可轮换的 refresh（HttpOnly Cookie，服务端只存 HMAC）。`USER_JWT_TTL_HOURS`
    # 不再决定新会话时长——新 access 按 `USER_ACCESS_TTL_MINUTES`。
    user_access_ttl_minutes: float = Field(default=15.0, gt=0)
    user_refresh_ttl_days: float = Field(default=30.0, gt=0)
    #: refresh Cookie 的 Secure 生效值：留空 = 非 dev 由 `PUBLIC_BASE_URL=https://`
    #: 推导（与 `ADMIN_COOKIE_SECURE` 同一口径，见 `core/auth_config.py`）。
    user_refresh_cookie_secure: bool | None = None
    #: `user_session` 过期行的保留期与批量回收（docs/deployment.md §五「用户会话撤销」）：
    #: 过期超过保留期的行由调度器 `user-session-purge` 分批删除，只删不更新。
    user_session_retention_days: float = Field(default=7.0, ge=0)
    user_session_cleanup_interval_seconds: float = Field(default=3600.0, gt=0)
    user_session_cleanup_batch_size: int = Field(default=1000, gt=0)
    user_session_cleanup_max_batches: int = Field(default=50, gt=0)
    user_registration_open: bool = True  # dev 允许自助注册；非 dev 必须关闭或配邀请码（见 auth_config.py）
    # 可选邀请码（VULN-05）：非空时自助注册必须携带匹配的 invite_code（常量时间比较，
    # 错码与重名统一响应）；非 dev 环境 USER_REGISTRATION_OPEN=true 时必配（启动门禁）。
    user_registration_invite_code: str = ""
    # 认证防爆破（VULN-05，docs/security.md §一）：用户/admin 登录按「账号 + 来源 IP」
    # 两个维度记失败并临时锁定；注册与配对码兑换按来源 IP 固定窗口限额。
    # 计数落 `auth_throttle` 表（行锁串行化，跨进程/多实例安全）。
    user_login_max_attempts: int = Field(default=5, ge=1)  # 单账号窗口内失败上限
    user_login_ip_max_attempts: int = Field(default=20, ge=1)  # 单 IP 窗口内失败上限
    user_login_window_minutes: float = Field(default=15.0, gt=0)
    user_login_lock_minutes: float = Field(default=15.0, gt=0)
    user_register_ip_max_requests: int = Field(default=5, ge=1)
    user_register_window_minutes: float = Field(default=15.0, gt=0)
    # 刷新失败节流（docs/security.md §一）：独立于登录预算的**单 IP** 固定窗口。
    # 同出口 IP（NAT/CGNAT）共享这份计数——攒满只锁「无效/重放尝试」的响应形态
    # （429 而非 401），持有效票的静默续期不受影响（429 预检在票据判定之后）。
    user_refresh_ip_max_attempts: int = Field(default=20, ge=1)
    user_refresh_ip_window_minutes: float = Field(default=15.0, gt=0)
    user_refresh_ip_lock_minutes: float = Field(default=15.0, gt=0)
    pairing_exchange_ip_max_requests: int = Field(default=20, ge=1)
    pairing_exchange_window_minutes: float = Field(default=15.0, gt=0)
    #: 节流行保留期 / 机会式清扫间隔（见 SqlAuthThrottle.cleanup_expired）。
    #: 保留期必须大于最长窗口与锁定时长；默认 24h 远大于 15m。
    auth_throttle_retention_hours: float = Field(default=24.0, gt=0)
    auth_throttle_cleanup_interval_seconds: float = Field(default=600.0, gt=0)
    #: 清扫单批删除上限。无界 DELETE 会把行锁持到整条事务提交，大表上会拖住登录请求。
    auth_throttle_cleanup_batch_size: int = Field(default=1000, gt=0)
    #: 单次清扫最多删几批（请求路径上执行，封顶避免某个登录请求替全表买单）。
    auth_throttle_cleanup_max_batches: int = Field(default=50, gt=0)
    #: `auth_throttle` 中 IP 的 HMAC 密钥；留空 = 用 `USER_JWT_SECRET`（非 dev 已校验强随机）。
    auth_throttle_ip_hash_secret: str = ""
    # 新 agent 的默认授权（mandate 是硬约束，越权直接拒单）
    default_capital: float = 1_000_000.0
    # 本金池自助模拟入账（item 153）：模拟盘额度，不涉及真实资金。
    # 单次 = 单账户现金上限（一次加满一个账户）；每日 = 5 个账户 × 单账户上限，
    # 与 MAX_ACTIVE_ACCOUNTS 对齐——一天最多能筹措到「五个满仓账户」的量，再多没有去处。
    capital_deposit_max_per_request: float = 1_000_000.0
    capital_deposit_daily_limit: float = 5_000_000.0
    # item 281 起停用：owner 定案不允许用户主动加钱（默认 100 万够用，亏完说明策略不行；
    # 以后要加钱走 admin 申请流，尚未实现）。路由保留，重开只需把本开关置 True，
    # 置 False 时 POST /my/capital/deposit 一律 403 capital.deposit_disabled。
    capital_deposit_enabled: bool = False
    default_max_position_pct: float = 0.20
    default_max_gross_pct: float = 1.00
    default_max_daily_loss_pct: float = 0.03
    default_max_trades_per_day: int = 5

    # 管理后台（identity 领域扩展，docs/admin-console.md §1）
    admin_cookie_name: str = "admin_session"
    #: 管理后台会话 Cookie 的 Secure 标记。`None`（留空）= 非 dev 由
    #: `PUBLIC_BASE_URL=https://` 推导；显式 true = 强制；非 dev 显式 false 会在
    #: 启动期被 `core/auth_config.py` 拒绝（HTTPS 部署不允许明文 Cookie）。
    admin_cookie_secure: bool | None = None
    admin_session_hours: float = 8.0
    admin_idle_minutes: float = 30.0
    admin_login_max_attempts: int = Field(default=5, ge=1)
    admin_login_lock_minutes: float = Field(default=15.0, gt=0)
    admin_login_window_minutes: float = Field(default=15.0, gt=0)
    admin_login_ip_max_attempts: int = Field(default=20, ge=1)
    admin_password_min_length: int = 12
    # 首次启动自动建超管：两者都非空且库里没有任何管理员时才生效
    admin_bootstrap_username: str = ""
    admin_bootstrap_password: str = ""

    # 渠道应用凭据（B 口径，docs/design/channel-config-surface.md §5.2）：
    # 主路径是 admin 页面写入 `channel_app`（Fernet 密文）；下面几项只在库里
    # 没有该 provider 的行时兜底（本地开发 / 未迁移的旧部署）。
    # `CHANNEL_SECRET_KEY` 是加密主密钥，只进 env、缺失时拒绝写入，不降级明文。
    channel_secret_key: str = ""
    feishu_app_id: str = ""
    feishu_app_secret: str = ""
    feishu_verification_token: str = ""
    feishu_encrypt_key: str = ""
    # 回调时间戳允许偏差（秒）：超过即拒，防重放
    feishu_signature_tolerance_seconds: int = 300
    # 出站 OpenAPI 基址（测试可指向 mock；私有化部署换域名）
    feishu_api_base: str = "https://open.feishu.cn"
    # 企微 gettoken / 发送 API 基址（S2 只用于凭据校验）
    wecom_api_base: str = "https://qyapi.weixin.qq.com"
    # 出站投递 dispatcher 的轮询间隔（秒）与单轮认领上限（设计 §4.5）
    delivery_dispatch_interval_seconds: float = 3.0
    delivery_dispatch_batch_size: int = 50

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def auth_throttle_ip_secret(self) -> str:
        """`auth_throttle` 的 IP HMAC 密钥：专用值优先，留空用 JWT secret。"""
        return self.auth_throttle_ip_hash_secret or self.user_jwt_secret

    @field_validator("max_request_body_frames", mode="before")
    @classmethod
    def _blank_frames_as_none(cls, value: object) -> object:
        """`.env` 的 `MAX_REQUEST_BODY_FRAMES=`（留空）按「推导」处理，不是 int 校验错误。

        `.env.example` 就是这个写法；空串直接交给 pydantic 会启动失败（复评 P3-4）。
        """
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator(
        "dev_anonymous_fallback",
        "allow_insecure_dev_defaults",
        "trust_proxy_headers_explicit_direct",
        mode="before",
    )
    @classmethod
    def _parse_optional_bool(cls, value: object) -> object:
        """`.env` 里留空键（`DEV_ANONYMOUS_FALLBACK=`）按 false，不让进程起不来。

        pydantic 对 bool 字段的空串会直接报校验错误；这里把空值/常见真值词
        统一解析一遍，其余交给 pydantic 继续校验（乱写仍会报错）。
        """
        if value is None:
            return False
        if isinstance(value, str):
            raw = value.strip().lower()
            if not raw:
                return False
            if raw in {"1", "true", "yes", "on"}:
                return True
            if raw in {"0", "false", "no", "off"}:
                return False
        return value

    @field_validator("admin_cookie_secure", mode="before")
    @classmethod
    def _blank_admin_cookie_secure_as_none(cls, value: object) -> object:
        """`ADMIN_COOKIE_SECURE=` 留空按 None（由 PUBLIC_BASE_URL 推导），不是 false。"""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("user_refresh_cookie_secure", mode="before")
    @classmethod
    def _blank_user_refresh_cookie_secure_as_none(cls, value: object) -> object:
        """`USER_REFRESH_COOKIE_SECURE=` 留空按 None（推导口径同 `ADMIN_COOKIE_SECURE`）。"""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("zt_owner_key", mode="after")
    @classmethod
    def _strip_owner_key(cls, value: str) -> str:
        """空白串等于没配：否则 `X-ZT-Key: ' '` 可能被当成合法 key。"""
        return (value or "").strip()


#: 单个请求体读多久算「配置无效」：超过它说明最低速率已经低到等价关闭墙钟。
MAX_REQUEST_BODY_BUDGET_SECONDS = 900.0


def validate_request_body_settings(settings_obj: Settings) -> None:
    """请求体成本闸门的配置自检：配错就拒绝启动，dev 也不例外。

    两条边都不能静默降级：
    - `MIN_RATE <= 0` / `SECONDS <= 0` / `SECONDS` 非有限数（nan/inf）：预算退化成
      固定值或直接关闭墙钟；
    - `MIN_RATE` 过小（12MiB 要读超过 900s）或过大（大于字节上限，读满上限只需
      不到 1 秒，最低速率实际不生效）——两头都让「按长度给慢网留时间」失效。
    `SECONDS` 可自由调大（例如 300s）；只要 `MIN_RATE` 仍 ≤ 字节上限即可，此时
    预算取 `max(SECONDS, 字节/MIN_RATE)`。
    `MAX_REQUEST_BODY_BYTES <= 0` 表示整层关闭：仍校验 `SECONDS`/`MIN_RATE` 的
    基本合法性（不能是 nan/<=0，免得关层期间配错、重开时静默失效），但不再校验
    与字节上限相关的上下界（整层已不工作）。
    """
    seconds = settings_obj.max_request_body_seconds
    rate = settings_obj.max_request_body_min_rate_bytes_per_second
    if not math.isfinite(seconds) or seconds <= 0:
        raise RuntimeError(
            "MAX_REQUEST_BODY_SECONDS 必须是 > 0 的有限数"
            f"（当前 {seconds!r}）：<=0/nan/inf 会关闭或架空请求体墙钟"
        )
    if rate <= 0:
        raise RuntimeError(
            "MAX_REQUEST_BODY_MIN_RATE_BYTES_PER_SECOND 必须 > 0"
            f"（当前 {rate}）：<=0 会让请求体墙钟预算退化成固定 "
            "MAX_REQUEST_BODY_SECONDS 秒，大文件正常上传会被 408 误杀"
        )
    if settings_obj.max_request_body_bytes <= 0:
        return
    full_budget = settings_obj.max_request_body_bytes / rate
    if full_budget > MAX_REQUEST_BODY_BUDGET_SECONDS:
        raise RuntimeError(
            "MAX_REQUEST_BODY_MIN_RATE_BYTES_PER_SECOND 过小"
            f"（当前 {rate}）：读满 {settings_obj.max_request_body_bytes} 字节需要 "
            f"{full_budget:.0f}s，超过 {MAX_REQUEST_BODY_BUDGET_SECONDS:g}s 上限，"
            "等价关闭请求体墙钟"
        )
    if rate > settings_obj.max_request_body_bytes:
        raise RuntimeError(
            "MAX_REQUEST_BODY_MIN_RATE_BYTES_PER_SECOND 过大"
            f"（当前 {rate} > {settings_obj.max_request_body_bytes} = "
            "MAX_REQUEST_BODY_BYTES）：读满字节上限不到 1 秒，最低速率实际不生效"
        )


#: 连接/读头/keep-alive 上限的合法范围（启动校验；dev 同样拒绝非法值）。
MAX_SERVER_LIMIT_CONCURRENCY = 100_000
MIN_SERVER_TIMEOUT_SECONDS = 1.0
MAX_SERVER_HEADER_TIMEOUT_SECONDS = 120.0
MAX_SERVER_KEEP_ALIVE_SECONDS = 300.0


def validate_server_limit_settings(settings_obj: Settings) -> None:
    """连接与读请求头/keep-alive 配置自检：非法即拒绝启动（不静默回落默认）。

    范围选得保守：
    - 并发上限 2..100000（uvicorn 把请求所在连接自身计入，有效并发的请求数是
      N−1；N=1 会拒绝所有请求，<=0 更无意义，过大没有保护意义）；
    - 读头/keep-alive 必须是有限数且在 [1s, 120s] / [1s, 300s]（nan/inf/<=0
      会让定时器失效或立刻误杀所有连接）。
    """
    concurrency = settings_obj.server_limit_concurrency
    if (
        isinstance(concurrency, bool)
        or not isinstance(concurrency, int)
        or concurrency < 2
        or concurrency > MAX_SERVER_LIMIT_CONCURRENCY
    ):
        raise RuntimeError(
            "SERVER_LIMIT_CONCURRENCY 必须是 2.."
            f"{MAX_SERVER_LIMIT_CONCURRENCY} 的整数（当前 {concurrency!r}）："
            "uvicorn 把请求所在连接计入上限，有效并发请求数为 N−1，N=1 会拒绝所有请求"
        )
    limits = (
        (
            "SERVER_TIMEOUT_HEADER_SECONDS",
            settings_obj.server_timeout_header_seconds,
            MAX_SERVER_HEADER_TIMEOUT_SECONDS,
        ),
        (
            "SERVER_TIMEOUT_KEEP_ALIVE_SECONDS",
            settings_obj.server_timeout_keep_alive_seconds,
            MAX_SERVER_KEEP_ALIVE_SECONDS,
        ),
    )
    for name, value, upper in limits:
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < MIN_SERVER_TIMEOUT_SECONDS
            or value > upper
        ):
            raise RuntimeError(
                f"{name} 必须是 {MIN_SERVER_TIMEOUT_SECONDS:g}..{upper:g} 秒之间的"
                f"有限数（当前 {value!r}）"
            )


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
