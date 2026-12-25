---
title: 部署运维
aliases: [Deployment, 部署]
status: stable
updated: 2026-12-16
tags: [doc/guide, domain/ops]
code_anchor: [backend/alembic/env.py, backend/app/identity/infrastructure/throttle.py, backend/app/core/config.py, backend/scripts/check_alembic_at_head.py]
---

# 部署 / 运维

> 对齐真实量化系统的部署实践：**环境隔离 + 容器化 + CI/CD + 密钥管理 + 数据备份 + 监控告警**。实盘系统「挂了能不能快速发现、数据能不能恢复」和「功能对不对」同等重要。

## 一、环境划分

| 环境 | 用途 | 数据 | 自动交易 |
|---|---|---|---|
| dev | 本地开发 | 假数据 / 小样本 | 关（autoexec_enabled=false） |
| staging | 联调 / 验收 | 脱敏真实数据 | 关，仅回放/纸面 |
| prod | 实盘 | 真实数据 | 按角色授权开 |

> 铁律：**autoexec_enabled 只在 prod 且角色授权后才开**，dev/staging 一律关。这是最后一道「不会误实盘」的保险。
>
> **已落地（item 136，2026-11-24）**：这不是环境变量，而是 `agent.autoexec_enabled` 列（建表默认 `false`）。
> 关着时**平台唤醒（`access=held`）的下单一律拒** `risk.autoexec_disabled`；owner 直接指令（`access=full`）
> 仍可执行，**撤单永远放行**。闸门顺序 `kill_switch → autoexec_enabled → 交易时段 → mandate`；
> `auto_level` 档位已退役（item 480），不再参与下单裁决。
> 改开关走 `PATCH /api/v1/admin/agents/{id}/mandate`（管理员）或 `PATCH /api/v1/my/agents/{id}`（owner 改自己名下），
> 两处都写 `audit_log`（detail 带 old/new）。dev/staging 的全平台默认关，由 owner 按 agent 决定是否打开。

## 二、服务拓扑

```
nginx（静态 frontend + 反代 /api）
  ├─ backend（FastAPI :8700，API + MCP Server）
  ├─ collector（独立进程，3s 采集五档，单实例）
  ├─ matcher（独立进程，3s 撮合，单实例）
  ├─ sched（独立进程，30s 调度，单实例 pg advisory lock）
  ├─ evaluator（独立进程，watch 条件评估）
  └─ watchdog（独立进程，30s 风控监控）
postgres:16（数据，含 audit_log / oms_* / event / quote_*）
redis:7（队列 wake_queue / 缓存 / 租约）
```

> 各常驻进程职责见 `collection-schedule.md` §一。单实例进程靠 `pg_try_advisory_lock` 保证（拿不到锁就退出，等下一轮拉起）。

> **本地开发不走容器**：WSL（Ubuntu-24.04）里已有 PostgreSQL 16（127.0.0.1:5432，库 `ashare_arena` / 角色 `ashare_arena_app`）+ Redis 7（127.0.0.1:6379，带 requirepass），两者靠 `/etc/rc2.d` 随发行版启动，连接串只写 `backend/.env`。`docker/docker-compose.yml` 的宿主机端口已改为 15432 / 16379（`POSTGRES_PORT` / `REDIS_PORT` 可覆盖），两套可并存但凭据不通用。
>
> **迁移**：`cd backend && alembic upgrade head`。迁移集中在 `backend/alembic`，URL 由 `alembic/env.py` 从 `settings.database_url` 读（只装 asyncpg，走异步引擎），迁移文件里不出现凭据。两处坑：`alembic.ini` 必须保持纯 ASCII（Windows 中文 locale 是 GBK，非 ASCII 注释会让它 `UnicodeDecodeError`）；新增领域模型后要登记进 `app/shared/infra/db.py` 的 `import_all_models()`，否则 autogenerate 会漏表。

### 迁移升级与回滚顺序（expand-only）

已上线的迁移一律**只加不改**，新列 `NULL` 或带 `server_default`（如 `20261293_user_token_version` 的 `token_version`、`20261295_cred_version_split` 的 `credential_version`，都是 `NOT NULL DEFAULT 0`；`20261295` 另把 `apikey/pairing_code.user_token_version` 改名为 `user_credential_version`，属兼容的列改名）。因此：

1. **升级**：先 `alembic upgrade head`，再滚动发新代码。旧代码只 select 自己认识的列，在新 schema 上照常跑；反过来「先发依赖新列的代码」会全站 500（`column ... does not exist`），禁止。
2. **回滚**：先回滚代码到上一版，再 `alembic downgrade <上一版 revision>`。顺序反过来会让旧 schema 上的新代码查不到新列。
3. **降库的已知边界**：`downgrade` 到 `20261293_identity_purge_indexes`（#343 的索引迁移，也是本条链的公共祖先）会先经过 `20261295_cred_version_split` 与 `20261294_credential_token_ver` 的降级——删掉 `user_account.token_version` / `credential_version`、并把 `apikey/pairing_code.user_credential_version` 改回 `user_token_version`；再 `upgrade` 时两个 `user_account` 水位回到默认 0——**口令重置留下的撤销状态会丢失**，重置前签发、版本为 0 的旧 JWT / apikey / 配对码可能重新可用。另有一个偏保守的副作用：`20261295` 升级会把 `credential_version` 对齐到当时的 `token_version`，若之后用过「保留 agent 凭据」的重置（两个水位已分叉），降库再升级会把凭据水位拉回会话水位，**该用户被保留的 apikey / 配对码会被撤销**（fail-closed，方向安全但会误伤）。因此**只有在确认没有依赖撤销数据（或刚上线还没发生过口令重置）时才降库**；否则不要降库。若确实降过又升回来，恢复步骤是立即再重置一次该用户的口令（`POST /api/v1/admin/users/{id}/password`），把版本推到 1，重新作废所有 `ver=0` 的旧凭据。

> **从本分支旧链升级的库要补 #343 索引**：本分支中途把 `20261293_user_token_version` 从 `20261292_order_replaced_by` 改挂到 `20261293_identity_purge_indexes` 之后（两个迁移原本都从 `20261292` 分出会形成双头）。已经按旧链升到 `20261293_user_token_version` / `20261294` / `20261295` 的开发或测试库，`alembic_version` 已是新 head，`alembic upgrade head` 会认为 #343 的索引迁移在祖先链上而**跳过它**，`ix_oms_order_agent_id` / `ix_risk_breaker_agent_id` 实际不存在（`alembic check` 会报漂移）。处理：对该库手工执行 `20261293_identity_purge_indexes` 里的两条 `CREATE INDEX IF NOT EXISTS`，或重建库后重新 `alembic upgrade head`。生产尚未发布过本分支的迁移，不存在这个升级路径。

> **历史数据回填**：仓库不附带历史数据，由本项目自己的采集器从东财回补——`cd backend && python -m scripts.bootstrap_history`（用法与耗时见 `docs/data-bootstrap.md`）。5900 只、3 年约 1–2 小时，可中断可重跑（默认只补 `amount` 的空洞、不覆盖已有 OHLC，见 `docs/data-model.md` 的 `kline_daily.amount`）；日常增量靠每日 15:10 的 `kline-daily` 定时任务。历史导入口径四条要点：主价格存源侧 `raw_*` **不复权原价**、源侧前复权落 `adj_*`（算成 0/负数的行留 NULL，如 600000 2000-01-04 原价 25.57 → 前复权 -2.08）、`volume` 由「手」×100 转「股」、`change_pct` 由百分数 ÷100 转小数。源侧 `hfq_*`（后复权）与 `raw_*` 的日收益对不上，不可信，不用。**已回填结果（2026-11-19 历史快照；当前开发库的数据版本见 [backtest-baseline](backtest-baseline.md) §零「数据版本」）**：`kline_daily` **18,376,756 行 / 一行不丢**（1990-12-19..2026-11-19，5,926 只，与源库全量一致）、`index_kline` 29,572、`securities` 5,927、`zt_pool` 1,425、`zb_pool` 708、`dt_pool` 592、`sector_daily` 159,541、`auction_daily` 43,671、`news` 15,909（`news` 比勘察时多 32 行是源库仍在实时采集）。已知 gap 保持原样不编数：`adj_*` 为 NULL 共 859,308 行 = 源侧前复权退化成 0/负数 809,153 行 + 最近 9 个交易日（2026-11-09..11-19）源侧没算前复权 50,155 行；`change_pct` 为 NULL 340 行（源侧缺值且原价序列前后差 >50% 疑似除权跳空，或源侧报 >2000% 却与原价序列自相矛盾，共 279 行被判为废数）；另有 45 行保留 >2000% 的极值，是 90 年代无涨跌幅限制的新股上市首日真值；`auction_daily.match_ratio` 少数 >1 是停牌股竞价量超前一交易日全天成交额所致。

## 二·补、公网域名与反向代理

对外地址**不写死在代码里**（`backend/app/shared/kernel/base_url.py`）：install 文档、MCP 模板、
`connect` 返回的地址、技能包里的脚本地址、listener 安装脚本/运行包全部走这一处，换域名只改环境变量。
优先级与安全边界（防 Host 头注入）：

1. **`PUBLIC_BASE_URL`（生产必配）**：配了就无条件用它，请求 `Host` / `X-Forwarded-*` 一律忽略；
2. 没配时，`TRUST_PROXY_HEADERS=true` **且 TCP 对端在 `TRUSTED_PROXY_CIDRS` 内**才读
   `X-Forwarded-Proto` / `X-Forwarded-Host`，且 Host 必须命中
   `PUBLIC_ALLOWED_HOSTS` 白名单才采信；多段 `X-Forwarded-Host`（`a, b`）**取最右一段**（最近一层可信代理追加/覆写的值，
   与 `X-Forwarded-Proto` 同源；最左可被客户端自带伪造），最右不命中白名单就整段不采信、回落到请求 `Host`——所以白名单里只能放你自己控制的域名，不要放第三方；
3. 请求 `Host` 同样必须命中 `PUBLIC_ALLOWED_HOSTS` 白名单才会被采用（逗号分隔，`host` 或 `host:port`，
   规范化小写、默认端口 80/443 剥离；白名单只写 `host` 时只放行无端口/默认端口，写了 `host:port` 就只放行该端口）；
   **白名单里只要有一项非法（含通配符 `*`、空白主机名、`http://` 前缀等），非 dev 环境启动期就拒绝启动**，
   而不是静默忽略后让服务起来、所有分发端点却 400。解析与校验在 `shared/kernel/public_url.py`，启动期与请求期共用。
4. 只有 `APP_ENV=dev`（`test`/`local` 需再显式设 `ALLOW_INSECURE_DEV_DEFAULTS=true`） 且 `PUBLIC_BASE_URL` 与白名单都为空时，才允许回落到本机 loopback / 局域网私网 IP
   （`192.168.*` / `10.*` / `172.16-31.*`）/ `testserver` / `test`（测试客户端）的 `request.base_url` 以便本地开发；
   **链路本地 `169.254.169.254` 等云元数据地址在任何环境都不放行**（局域网 IP / 自定义主机名访问本地后端请配白名单）。
5. 其余情况**不许把请求 Host 反射进对外分发内容**：请求直接 `400`（`public_base.host_not_allowed` /
   `public_base.unconfigured`）；**非 dev 环境两者都没配（或白名单没有合法项）会启动期拒绝**（`auth_config.py`）。
   `PUBLIC_BASE_URL` 本身也会校验：必须 http(s)、有主机名、无 userinfo/查询串/片段、无空白/控制字符/引号/反斜杠/
   shell 元字符（`$`、反引号、`;` 等）与 `..`；非法值在非 dev 启动期拒绝，dev 请求期返回 `400`
   （`public_base.invalid_config`），scheme 统一小写后再使用。

最小可用的 TLS 反代示例在仓库里：`deploy/nginx.conf`（复制到 `/etc/nginx/sites-enabled/`，
证书路径按 certbot 实际修改）。口径：

- **只对公网开 443**；80 只做 `return 301 https://$host$request_uri`，不承载 API/安装脚本；
- `proxy_pass http://127.0.0.1:8700;`，后端只监听回环（见 §二·补·4 systemd 单元）；
- Host 原样透传（协议/主机相关说明见下）；`X-Forwarded-Proto $scheme` +
  `X-Forwarded-For` 由本层**覆写**为真实对端 `$remote_addr`（单层反代最稳，客户端自带值不会进链；
  多层反代在更前一层覆写后再由本层用 `$proxy_add_x_forwarded_for` 追加，后端按「右→左跳过可信代理」取客户端，不会取到前层代理地址）；
- SSE（agent 事件流 / 对话流）不能被缓冲：`proxy_buffering off` + `proxy_read_timeout 3600s`；
- `server_tokens off`；API 响应的安全头由应用层下发，反代不要再重复 `add_header`；
- 静态前端若由 nginx 托管，其安全头与 CSP 见 §二·补·3，放在静态 `location /` 里，
  不要放到 server 级（避免与后端响应头重复）。

> **`.env` 格式（systemd `EnvironmentFile` 会原样带入值）**：`KEY=value` 后面的行内
> `# 注释` **不是注释**，会变成值的一部分（例如 `ADMIN_COOKIE_SECURE=  # xx` 会按非法
> bool 校验失败）。注释一律另起一行；值两侧不要留空格。`docker compose` 的 `.env`
> 在 compose 2.40.x 实测会剥掉行内 `# 注释`，但各版本行为不完全一致——为了两种
> 加载方式共用一份 `.env`，仍建议注释另起一行。

生产后端 `.env`（缺一项就拒绝启动或拼出错误地址，逐项说明见 §九）：

```bash
APP_ENV=prod
PUBLIC_BASE_URL=https://ashare-arena.cn
TRUST_PROXY_HEADERS=true
# nginx 与后端同机（systemd 单元绑 127.0.0.1）时默认即可；反代在另一台机器时加其内网 CIDR
TRUSTED_PROXY_CIDRS=127.0.0.1/32,::1/128
CORS_ORIGINS=https://ashare-arena.cn
# 留空 = 由 PUBLIC_BASE_URL=https:// 推导为 Secure；值后面不要跟行内注释
ADMIN_COOKIE_SECURE=
# 用户 refresh Cookie 同口径（item 224）：留空推导，非 dev 显式 false 拒绝启动
USER_REFRESH_COOKIE_SECURE=
# 可选：不用 PUBLIC_BASE_URL、只按 Host 白名单推导对外地址时配置（逗号分隔 host 或 host:port）
# PUBLIC_ALLOWED_HOSTS=ashare-arena.cn,172.16.84.137
```

- `PUBLIC_BASE_URL` 一改，`install.md`、`connect` 里的 MCP 配置、`skill.zip` 里的安装脚本全部跟着变，不需要改文档。
- `TRUST_PROXY_HEADERS=true` 才认 `X-Forwarded-*`，且**只有 TCP 对端命中 `TRUSTED_PROXY_CIDRS`** 的请求才采信（默认只信本机回环；反代在别的机器时把它的内网 CIDR 加上，见 `shared/kernel/proxy_trust.py`）。直连后端（不经代理）时保持 `false` 并显式声明 `TRUST_PROXY_HEADERS_EXPLICIT_DIRECT=true`——否则任意客户端都能自带转发头伪造来源 IP/协议。即便信任开启，`X-Forwarded-Host` 也必须在 `PUBLIC_ALLOWED_HOSTS` 白名单里，否则不采信（多段取最右值，与 XFP 同源）。启动期只挡前缀 0（`0.0.0.0/0` / `::/0`）；`0.0.0.0/1` 这类过宽网段仍会信任半个 IPv4，属显式配置的脚枪，不要用。HTTPS 下 HSTS 的发送也依赖它 + `X-Forwarded-Proto $scheme`（见 二·补·3）。
- agent 的 MCP 端点是 `https://ashare-arena.cn/mcp`（Streamable HTTP），`/api` 只是给人看的前端接口。
- 内部进程（`collector` / `matcher`）调后端仍走 `ARENA_INTERNAL_BASE_URL`（默认 `127.0.0.1:8700`），不走公网域名。


- **请求体上限的两层关系**：应用层 `MAX_REQUEST_BODY_BYTES`（默认 12MiB）在请求体解析前封顶，**chunked 请求体直接 411**（要求 Content-Length），另有帧数（按字节推导 12288）与最低速率预算（64KiB/s，10MiB 约 160s；CL>0 从首次 receive 计时、应用响应开始即解除，SSE/长下载不受影响）；超限回 JSON 413/408（`request.body_too_large` / `request.body_too_many_frames` / `request.body_timeout`）。**受保护路由先走 item 153 的鉴权预检（在请求体上限外层）：匿名/无效凭证超限请求先得到 401/403 而不是 413/422**（见 `security.md` §六/§十）；另外协议层有与下游是否读 body 无关的请求体总截止（见 §二·补·5）：不读 body 的响应带慢滴 body 会在响应完成时关连接。nginx `client_max_body_size` 必须 **严格大于** 它（`deploy/nginx.conf` 样例 `13m`）——nginx 的 `m` 是 1024²，`12m` 恰等于 12MiB 会把应用层 JSON 413 遮蔽成边缘 HTML 413。但 nginx 只逐请求缓解、并发无上限，**直连 8700 时只有应用层这道**；连接/读头/keep-alive 上限见 §二·补·5。直接调 `uvicorn`（绕过 `run.py`）时必须加 `--no-proxy-headers`（或在反代后统一按 `TRUST_PROXY_HEADERS` 打开），否则 uvicorn 默认信任 loopback 的代理头，会把 `X-Forwarded-For` 写进 `scope["client"]`，日志 client 与审计 `client_ip` 都会被伪造。
- 反代到后端的 `/api`、`/mcp` 响应不要再用 nginx `add_header` 重复加安全头——应用层已经下发（见 二·补·3）；重复的非幂等头（如两个 `X-Frame-Options`）可能被浏览器按更严/更松的意外规则处理。唯一例外是同名同值的 `Strict-Transport-Security`（幂等，`deploy/nginx.conf` 在 server 级保留它，覆盖 nginx 自己生成的响应）。

**直连部署（不经任何反代）的正确配置**——`TRUST_PROXY_HEADERS=false` 必须配 `..._EXPLICIT_DIRECT=true`，
对外地址必须显式 `PUBLIC_BASE_URL=https://…`（allowlist-only 模式在直连下会被启动期拒绝：反代终止 TLS 时
请求 scheme 是 http，会把安装链接/回跳发成明文）：

```bash
APP_ENV=prod
PUBLIC_BASE_URL=https://arena.example.com
TRUST_PROXY_HEADERS=false
TRUST_PROXY_HEADERS_EXPLICIT_DIRECT=true
ADMIN_COOKIE_SECURE=true
USER_REFRESH_COOKIE_SECURE=true
CORS_ORIGINS=https://arena.example.com
```

### 二·补·1、MCP 的 Host 白名单（`421 Invalid Host header`）

MCP SDK 对 Streamable HTTP 自带 DNS-rebinding 防护：Host 头不在白名单里直接
`421 Invalid Host header`。**SDK 默认白名单只有 `127.0.0.1:*` / `localhost:*` / `[::1]:*`
（通配也要求 `host:` 前缀），而 nginx `proxy_set_header Host $host` 传的是不带端口的
主机名**，所以任何远端入口都匹配不上；白名单里必须同时有裸主机名与带端口两种形式。
白名单由 `backend/app/agent/api/mcp_http.py` 构造，三处**合并**（不是替换）：

1. SDK 原有回环默认：`localhost` / `127.0.0.1` / `[::1]`，裸名与任意端口（`:80`、`:8000`、`:*`）都在；
2. `INTERNAL_BASE_URL` 的 host（`ARENA_INTERNAL_BASE_URL` → `PUBLIC_BASE_URL` → `127.0.0.1:8700`）：
   带端口就精确匹配，不带端口则裸名 + `host:*` 都放行；
3. `ARENA_MCP_ALLOWED_HOSTS`：逗号分隔、可带端口，例如
   `ARENA_MCP_ALLOWED_HOSTS=172.16.84.137,arena.example.com:8443`。

所以 **`INTERNAL_BASE_URL` / `PUBLIC_BASE_URL` 已指向用户实际访问的域名或 IP 时，升级后
不用额外设变量**；两处都留空（默认拼出 `http://127.0.0.1:8700`）而入口是远端地址时，
在 `.env` 或 systemd drop-in 里加一行 `ARENA_MCP_ALLOWED_HOSTS=<部署 host>`。
裸 IP 部署（如 `172.16.84.137`）建议显式写上，避免以后改内部地址时又 421。

> ⚠️ `421` 是**鉴权之后**传输层的拒绝（无 token 会先 401），不要误判为 apikey 问题。
> 反向代理必须原样透传 Host（`proxy_set_header Host $host;` 只带主机名、**会剥掉端口**，
> 要用 `$http_host` 才保留端口；白名单已覆盖不带端口形式，所以 `$host` 即可）；
> 不要把 Host 改写成 `127.0.0.1:8700`，否则后端看到的 Host 既不是用户域名，
> 反向代理日志里也看不出真实入口。不要为绕过检查关掉 DNS-rebinding 防护或把白名单设成全放行。

### 二·补·2、安装链路完整性（HTTPS 与运行包校验）

- **生产应启用 HTTPS**：官方安装方式是 `curl -fsSL <base>/api/v1/listener/install.sh | sh -s -- ...`，
  脚本再下载运行包；明文 `http://` 可被同网段中间人篡改脚本或运行包。部署侧按上面的 nginx TLS 示例启用
  443 并把 `PUBLIC_BASE_URL` 设为 `https://...`。安装脚本遇到 `http://` 会打印风险警告；加
  `--require-https`（sh）或 `-RequireHttps`（PowerShell）可强制拒绝明文地址。scheme 判断前统一小写，
  `HTTP://` / `HTTPS://` 等大写写法不会绕过强制 HTTPS。
- **运行包校验**：`GET /api/v1/listener/package` 响应头带 `x-package-sha256` / `x-package-size` /
  `x-listener-version`；`GET /api/v1/listener/package/manifest` 返回同源构建的 `{version, sha256, size}`
  （zip 条目时间戳固定，同样输入字节级可复现）。`install.sh` / `install.ps1` 下载运行包后、解压前必须
  比对版本、大小与 sha256（sh 用 `sha256sum` / `shasum -a 256` / Python 兜底；ps1 用 `Get-FileHash`），
  不匹配或拿不到清单就报「校验和不匹配」并退出，不执行任何包内代码。**listener 自更新走同一条校验**：
  `daemon._maybe_auto_update` 通过 `client.download_package(expected_version=...)` 先取清单、再下载，
  版本 / 大小 / sha256（含响应头交叉核对）任一不符就保持当前版本继续跑，下次心跳重试。
- **脚本入参校验**：`--base-url` / `-BaseUrl` 只接受 `http://` / `https://` 合法主机（可带端口与安全路径），
  拒绝 userinfo（`@`）、空白/控制字符、引号/反斜杠、查询串/片段与路径穿越。**运行包版本号只接受
  `x.y.z` 三段数字**（≤24 字符），校验发生在任何 `rm -rf` / `Join-Path` / `mkdir` 之前；版本还要求与
  manifest 的 `version` 一致，服务端返回恶意/空/超长版本号不会进入安装路径。
- **分发端点缓存**：对外分发端点（`install.md` / `install/{slug}.md` / `skill.zip` / `skill/manifest` /
  listener `version` / `package` / `package/manifest` / `install.sh` / `install.ps1`）返回
  `Cache-Control: no-store` 与 `Vary: Host, X-Forwarded-Host, X-Forwarded-Proto`，
  避免白名单模式下代理跨 Host 复用同一份渲染结果或缓存成旧版。
- **技能包**：`/api/v1/skill/manifest` 的 `zip_sha256` / `size` 与 `/api/v1/skill.zip` 字节一致；
  listener 侧技能同步（`skill_sync.py`）下载后已按 `zip_sha256` 与逐文件 sha256 校验。

### 二·补·3、安全响应头与接口文档暴露（安全整改 D：VULN-09 / VULN-08）

**应用层已下发**（`backend/app/core/middleware.py::SecurityHeadersMiddleware`，纯 ASGI 最外层，覆盖所有经 ASGI 的响应：2xx / 4xx / 500 / SSE 流式；协议层直接拒绝的 400 不走中间件；详细取值与理由见 `security.md` §十一）：

- `X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`、`Referrer-Policy: no-referrer`、
  `Permissions-Policy: geolocation=(), microphone=(), camera=()`、`X-XSS-Protection: 0`；
- `Content-Security-Policy`：JSON API 为 `default-src 'none'; frame-ancestors 'none'`；仅
  `/docs`、`/redoc`、`/docs/oauth2-redirect`（dev 或显式开启文档时）用允许内联脚本与 jsdelivr 的文档 CSP
  （文档关闭时 404 也按 API 严格 CSP）；
- `Strict-Transport-Security: max-age=31536000; includeSubDomains`：**只在 HTTPS 请求发送**——
  `scope["scheme"]=="https"`，或 `TRUST_PROXY_HEADERS=true` + TCP 对端在 `TRUSTED_PROXY_CIDRS` 内 + `X-Forwarded-Proto` 按
  「与 XFF 同一右→左跳过可信代理」规则解析为 `https`（应用层把 XFF 与 XFP 按下标对齐到客户端那一跳；链里没有
  可信 hop 时退回最右值。重复同名头取最后一个，与 uvicorn `ProxyHeadersMiddleware` 一致；uvicorn 对不精确等于
  `http/https/ws/wss` 的整值直接忽略，这一条是应用层自有规则）。反代必须传
  `proxy_set_header X-Forwarded-Proto $scheme;` 且后端 `.env` 设 `TRUST_PROXY_HEADERS=true`，否则 HTTPS 终止在
  nginx 时后端看到的仍是 http，不会发 HSTS（直连 TLS 的部署后端自身 scheme=https 也会发）。不要在 HTTP（80 端口）
  响应上发 HSTS；`includeSubDomains` 覆盖所有子域，上线前确认所有子域支持 HTTPS；
- **uvicorn 代理头层（评审 P2-1 实测 + 生产硬化）**：uvicorn 默认 `proxy_headers=True`、`forwarded_allow_ips=127.0.0.1,::1`，
  会把来自本机反代的 `X-Forwarded-Proto` 直接改写成 `scope["scheme"]="https"`，并把
  `scope["client"]` 改写成 `X-Forwarded-For`——既让明文 HTTP 误发 HSTS，也让应用层拿不到真实 TCP 对端。
  因此 `backend/run.py` 与 `deploy/systemd/ashare-arena.service` 都**无条件**传 `--no-proxy-headers`：
  转发头是否可采信只由应用层 `shared/kernel/proxy_trust.py` 按 `TRUSTED_PROXY_CIDRS` 判定
  （审计 IP / 认证限流 / HSTS scheme / 对外地址推导共用这一处）。**直接手敲 uvicorn 命令部署时也必须带
  `--no-proxy-headers`**，不要再开 uvicorn 的 `--proxy-headers`；
- **客户端 IP 维度（评审复评 P3）**：反代之后 `request.client` 是代理地址；审计、管理员登录 IP 锁定与
  登录/注册限流都读 `X-Forwarded-For`，但**仅在 `TRUST_PROXY_HEADERS=true` 且 TCP 对端命中
  `TRUSTED_PROXY_CIDRS` 时**（`shared/kernel/proxy_trust.py`），取值是**从右往左跳过可信代理后的第一个
  非可信地址**（审计与限流共用同一函数；整链可信或无 XFF 时回退 TCP 对端），否则退回真实对端。反代部署**必须**设
  `TRUST_PROXY_HEADERS=true` 并把反代地址写进 CIDR 列表，否则所有按 IP 的维度塌缩成代理一个 IP
  （限流变成全平台共享一个桶、审计 IP 失去追责价值）；启动日志会打印生效的代理信任配置（见 §九），对外地址由运行期 `public_base` 兜底；直连部署保持 `false` 并显式设
  `TRUST_PROXY_HEADERS_EXPLICIT_DIRECT=true`（不声明会在非 dev 启动期拒绝）；
- **前置 CDN / WAF / SLB**：nginx 前面还有一层时，nginx 看到的对端是 CDN 出口，`$remote_addr` 与
  传给后端的 `X-Forwarded-For` 都会塌缩成少数节点 IP（全站共用一个限流桶）。必须在该 nginx 上配
  `set_real_ip_from <CDN 回源网段>; real_ip_header X-Forwarded-For; real_ip_recursive on;`（见
  `deploy/nginx.conf` 的注释块），让 `$remote_addr` 还原成真实客户端；后端 `TRUSTED_PROXY_CIDRS`
  仍只写最后一跳（本机 nginx）。
- `Server`：应用响应里的 `Server` 头会被中间件删除；`backend/run.py` 已加 `--no-server-header`
  （uvicorn 的 `server: uvicorn` 在 ASGI 之外拼接，只能靠启动参数去掉）。**直接手敲 uvicorn 命令部署时也要带
  `--no-server-header`**。nginx 侧 `server_tokens off;` 去掉版本串；若前置 Caddy / Traefik / 云 WAF，也确认
  其版本回显/`Server` 头配置已关闭（等价于 nginx 的 `server_tokens off` + 清理 `Server` 头）。

**接口文档暴露**：非 dev 环境（`APP_ENV` 不是 `dev`，且 `test`/`local` 未显式打开
`ALLOW_INSECURE_DEV_DEFAULTS=true`）默认**不注册** `/docs`、`/redoc`、
`/openapi.json`（均 404）；部署方确实需要公开时显式 `OPENAPI_ENABLED=true`（匿名可读，必须放在内网 / VPN /
反代鉴权之后）；dev 也可用 `OPENAPI_ENABLED=false` 关闭。生产 `.env` 通常无需写该项（默认关）。

**静态前端（若由 nginx 直接托管 `frontend/dist`）**：静态页面不在 FastAPI 中间件覆盖范围内，安全头在 nginx 配。
CSP 按当前前端实际资源（Vite 自托管 bundle、React 内联 `style` 属性、图表 SVG、`data:`/`blob:` 图片、同源 `/api` +
SSE）给的可用基线；**上线前在浏览器控制台过一遍所有页面确认无 CSP 报错**，以后新增外部资源（CDN / 字体 / 埋点）
再按报错追加对应来源：

```nginx
server {
    listen 443 ssl http2;
    server_name ashare-arena.cn;
    server_tokens off;
    # ssl_certificate / ssl_certificate_key 由 certbot 写入；80 端口 301 跳转到 https

    root /srv/ashare-arena/frontend/dist;
    index index.html;

    location / {
        # 静态文件的安全头写在 location / 内（server/location 层级会互相继承：
        # 若放 server 级，/api/ 与 /mcp/ 也会继承并和后端下发的头重复）
        add_header X-Content-Type-Options "nosniff" always;
        add_header X-Frame-Options "DENY" always;
        add_header Referrer-Policy "no-referrer" always;
        add_header Permissions-Policy "geolocation=(), microphone=(), camera=()" always;
        add_header X-XSS-Protection "0" always;
        add_header Content-Security-Policy "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'" always;
        add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;
        try_files $uri $uri/ /index.html;
    }

    # /api、/mcp 反代到后端；安全头由应用层中间件下发（上方 add_header 只在本 location）
    location /api/ {
        proxy_pass http://127.0.0.1:8700;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        # 覆写为真实对端（单层反代）；多层反代在更前一层覆写后再追加
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_buffering off;
        proxy_read_timeout 3600s;
    }

    location /mcp {
        proxy_pass http://127.0.0.1:8700;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        # 覆写为真实对端（单层反代）；多层反代在更前一层覆写后再追加
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_buffering off;
        proxy_read_timeout 3600s;
    }
}
```

> 上面静态 `location /` 的 `add_header` 只作用在 nginx 直接返回的静态文件（`/api/`、`/mcp/` 为独立 location
> 且未写 `add_header`，不会继承 location / 里的头；若把它挪到 server 级则会被 `/api/` 继承并与后端的头重复）。
> HTTPS/TLS 终止、证书续期与 HSTS 预加载清单的部署要求与安全整改 B 的 TLS
> 章节保持一致；若 B 的 TLS 配置已包含 `ssl_protocols`/`ssl_ciphers` 等指令，以那份为准，这里只保留安全响应头。

### 二·补·4、进程托管（systemd，非容器）

最小可用单元在 `deploy/systemd/ashare-arena.service`：

- 监听 **`127.0.0.1:8700`**（`--host 127.0.0.1`），对外只经 nginx 的 443；
- 生产**不要**跑 `backend/run.py`（它是带 watchfiles 的开发热重启器）；`run.py` 已支持
  `HOST` / `PORT` 环境变量（默认 `0.0.0.0:8700`），只用于本机开发/局域网调试；
- 直接手敲 uvicorn 也必须带 `--no-server-header` 与 **`--no-proxy-headers`**（无条件关闭 uvicorn
  代理层：转发头信任只由应用层按 `TRUSTED_PROXY_CIDRS` 决定，uvicorn 改写 `scope["client"]`
  会让 CIDR 校验失效）；
- **`--http app.core.http_protocols:HeaderTimeoutProtocol` 必带**（item 153）：读头超时 408、
  `SERVER_LIMIT_CONCURRENCY` 超限 503、`SERVER_TIMEOUT_KEEP_ALIVE_SECONDS` 都由该协议类从 `.env`
  读取生效；本单元已带，手敲 uvicorn 漏掉则三项全部不生效（uvicorn 默认无读头超时、
  `limit_concurrency=None`、keep-alive 5s），详见 §二·补·5；
- `TimeoutStopSec` 要大于 uvicorn 的 `--timeout-graceful-shutdown`（SSE 长连接收尾）；
- `.env` 用 `EnvironmentFile` 注入，凭据走 secrets，单元文件里不写明文。

> 目标态是把 collector / matcher / sched / evaluator / watchdog 拆成独立进程（故障隔离，
> 见 §二/§三）；当前代码把它们跑在 backend 进程内，本单元只托管 backend 单进程，拆分未实现。

### 二·补·5、连接与慢请求上限（item 153：并发 / 慢头 / 慢 body / keep-alive）

两层各自独立，**不要只配一层**。

**应用层（uvicorn 协议类 `--http` + 请求体中间件）**：`backend/app/core/http_protocols.py` 从 `Settings`
（`.env` / `.env.example`）读取下面三项，`backend/run.py`（dev）与 `deploy/systemd/ashare-arena.service`
已带 `--http app.core.http_protocols:HeaderTimeoutProtocol`；绕过它们手敲 uvicorn 也必须加这个参数：

| 配置项 | dev 默认 | prod 建议 | 合法范围 | 行为 |
|---|---|---|---|---|
| `SERVER_LIMIT_CONCURRENCY` | 256 | 256；SSE/WebSocket 长连接多时 512–1024（按峰值长连接数留余量；每 worker 一份，多 worker 各自独立） | **2..100000** 整数（N=1 拒绝启动） | 单 worker 并发连接/任务上限，超限走 uvicorn 原生 503 `Service Unavailable`（纯文本）；uvicorn 把请求所在连接自身计入，**有效并发的请求数是 N−1**（N=2 同时只服务 1 条请求）；空闲 keep-alive、SSE/WebSocket 长连接、**半开连接（到读头超时关闭前）**都占名额 |
| `SERVER_TIMEOUT_HEADER_SECONDS` | 10 | 10（与 nginx `client_header_timeout` 取更严者） | 1..120 有限数 | 从 TCP 建连（或 keep-alive 下一请求首字节）到请求头收齐的**总时长**上限；慢头/半开连接在协议层直接 408 JSON（`request.header_timeout`）并断连；请求头收齐即取消，**不是**响应时长上限；响应在途时到达的 pipelined 半截下一请求不武装（响应完成后才计时，h11 PAUSED 缓冲同理），超时触发时若有在途响应只关连接不写裸 408 |
| `SERVER_TIMEOUT_KEEP_ALIVE_SECONDS` | 5 | 5–30（与 nginx `keepalive_timeout` 对齐即可） | 1..300 有限数 | 响应完成后的 keep-alive 空闲上限，到点关闭连接；`Config(timeout_keep_alive=...)` 显式非默认值（5）优先，否则读本项 |

- 非法值（越界、`nan`/`inf`、并发非整数/布尔或 `<2`）在 lifespan 最前面由 `validate_server_limit_settings`
  拒绝启动（dev 同样），不静默回落默认。
- **请求体总截止（协议层，与下游是否读 body 无关）**：头收齐时若声明了 body
  （`Content-Length > 0` 或 chunked）且尚未收完，按 `max(MAX_REQUEST_BODY_SECONDS, 声明长度 / 最低速率)`
  武装计时（chunked 用下限），body 收齐即取消（慢滴不重置）。到点：响应尚未开始 → 写 408
  `request.body_timeout` 并关连接；响应已在途/存在其它在途响应 → 只关连接（绝不把裸 408 写进在途流）。
  应用已回应完但 body 仍未收完（不读 body 的 `GET /health`、404/401/OPTIONS、`/docs` 带慢滴 body）→
  **响应完成即关连接**，不允许复用或继续占并发名额。正常预算内慢上传、无 body 的 GET/SSE/WebSocket、
  body 读完后的 keep-alive 复用、合法 `Expect: 100-continue` 不受影响；公开路由慢 body 仍由
  `RequestBodyLimitMiddleware` 用同一预算负责（两者都回 `request.body_timeout`）。
- **请求头大小上限**：`MAX_REQUEST_HEADER_BYTES = 16KiB` 固定常量；httptools 与 h11 共用同一个
  有界块扫描器（item 161 R4），超限统一由本层写 431 `request.headers_too_large` 并关连接
  （h11 内置的 16KiB 不完整事件上限不再是主判据）。裸 CR/LF / 折行续行由本层 400
  `request.invalid_header_syntax` 拒绝；缓冲有硬上限（≤ 16KiB + 4），任何路径都不得无界增长。
- 协议层拒绝（慢头/请求体截止 408、请求头过大 431、头语法 400、chunked 411、并发超限 uvicorn 503）
  不经过应用中间件，**不带安全响应头与 `X-Trace-Id`**（与 uvicorn 协议层 400 同口径），分别记
  `request_header.rejected` / `request_body.rejected` warning；nginx 边缘自己生成的 503 是 HTML 错误页。
  若命令行显式传 `--limit-concurrency` / 非默认 `--timeout-keep-alive`，以命令行为准（协议类只在
  Config 未传/为默认时读 Settings）。**chunked 匿名打受保护路由**现在在协议层就 411（早于鉴权预检），
  不是 401/403，也不带应用安全头。
- SSE / 慢下载 / WebSocket 升级后没有读头或空闲计时器（keep-alive 只在响应完成后武装），不会被误杀。
- 开发直连（不走 nginx）只有应用层这道；`backend/run.py` 已在开发热重启器里传 `--http`，本机同端口同样生效。

**边缘层（nginx，`deploy/nginx.conf` 样例）**：

```nginx
# http{} 上下文
limit_conn_zone $binary_remote_addr zone=arena_conn_per_ip:10m;

server {
    limit_conn arena_conn_per_ip 64;   # 单 IP 并发连接（含 SSE/WS 长连接），超限 503
    limit_conn_status 503;
    client_header_timeout 10s;         # 慢头/半开连接，边缘先断（与应用层 408 取更严者）
    client_body_timeout 30s;           # 两次读 body 之间的停顿上限（不是总时长）
    send_timeout 60s;                  # 相邻两次写客户端之间的停顿上限（不是响应总时长）
    keepalive_timeout 30s;             # 客户端空闲连接回收
    client_max_body_size 13m;          # 必须严格大于 MAX_REQUEST_BODY_BYTES=12MiB
}
```

- `client_body_timeout` 不会拦 1 字节/秒的慢速灌体（每次读都有进展），慢 body 由应用层最低速率/墙钟在
  408 收口；`send_timeout` 不是响应总时长，SSE 心跳间隔 7.5–15s 远小于 60s，不会误杀长流；SSE location
  仍需 `proxy_buffering off` + `proxy_read_timeout 3600s`（样例已带）。
- `limit_conn` 的 64 是**单 IP** 连接上限：NAT / 公司出口多用户共用出口 IP 时按并发用户数调大，或改在
  边缘 WAF / 会话层限流；nginx 自己生成的 503 是 HTML 错误页，应用层 503 来自 uvicorn 原生
  `service_unavailable`。
- 多 worker 目标态下 `SERVER_LIMIT_CONCURRENCY` 是每 worker 限额，总并发 = worker 数 × 该值；当前
  `run.py` / systemd 均为单进程 uvicorn。
- 修改 nginx 配置后必须 `nginx -t && systemctl reload nginx`；仓库环境没有 nginx 二进制，样例只由
  `backend/tests/test_server_limits.py::test_runner_systemd_env_and_nginx_declare_protocol_and_limits`
  做静态契约守卫，上线前按实际 nginx 版本校验。

## 三、容器化（docker-compose 扩展）

> **`docker/docker-compose.yml` 只是本机开发中间件，不可当生产部署**：端口只绑 `127.0.0.1`，
> `POSTGRES_PASSWORD` / `REDIS_PASSWORD` 必须由环境变量提供（无默认值，缺失即启动失败），
> 并带日志轮转与开发机资源上限。生产用独立数据库/Redis + secrets，后端走 §二·补·4 的
> systemd + `deploy/nginx.conf`。

- `postgres:16` + `redis:7`（已有），加上 `backend` / `collector` / `matcher` / `sched` / `evaluator` / `watchdog` 各一个容器，`frontend` 构建后挂 nginx（目标态）。
- 进程独立成容器的好处：采集挂了不影响撮合，撮合挂了不影响调度——**故障隔离**。
- 健康检查：backend `/health`、各 worker 心跳（租约表心跳时间戳）。

## 四、CI/CD

| 阶段 | 内容 |
|---|---|
| lint | ruff + mypy |
| test | pytest（unit + integration），回测对拍单独 job（目标态，尚未接线） |
| build | docker build 各服务镜像 |
| deploy | staging 自动、prod 手动审批（双人复核） |

- 回测对拍 job 是**发布闸门**（目标态，当前 CI 尚未接线，见 [backtest-engine](backtest-engine.md) §九）：对拍不过 = 撮合/账务逻辑有回归，禁止部署。

### 四·补、迁移与回滚 runbook

> 代码实现：`backend/alembic/env.py` 的 `MigrationLock`（锁与超时）、
> `scripts.check_*` 门禁、`backend/app/identity/infrastructure/throttle.py::cleanup_expired`（分批清扫）。
> 本节是**操作步骤**，按顺序照做即可；每一步的命令都在真实链上跑过。

#### 1. 升级顺序：先 schema（expand）再代码

本仓库的兼容窗口是**一个发布**：第 N 版代码必须能与 N-1 版 schema 共存，反之亦然。
所以一次发布拆成两段、**先迁移后代码**：

1. 先跑迁移（`alembic upgrade head`，或 `start-dev` 自动跑）——只做 expand：
   新增表、新增可空列/带默认值的列、新增索引。**不在同一次发布里删列、改类型、
   加 NOT NULL 约束**（那属于下一次发布的 contract 段）。
2. 再滚动更新应用进程。旧进程此时见不到新列（不查就不用），新进程见到的列已有默认值。

反例（会炸）：一次发布里同时「加列 + 代码写该列 + 删旧列」，旧进程在滚动窗口里会
读到已删的列。删列/改类型必须拆到**下一次发布**，且删之前先确认没有代码引用。

#### 2. 并发迁移：单点 advisory lock + 按事务的 `lock_timeout`

`backend/alembic/env.py` 在每次 online 迁移（`upgrade` / `downgrade` / `current` /
`check` / `revision --autogenerate`）前，先在一条**独立连接**上取会话级 advisory lock：

- **互斥范围 = 同一张库**。advisory lock 在 PostgreSQL 里**按数据库隔离**
  （`pg_locks.database` 有值；同一把键在两张库上各自都能拿到），跨库天然无关。
  键 `hashtextextended('ashare-arena:alembic:' || current_database(), 0)` 里的库名
  只为让 `pg_locks` 诊断查询与日志只命中本库，**不是**跨库隔离的来源
  （评审 P2 实测修正了此前「集群级、必须按库分域」的错误说法）。同库不同 schema
  共用一把锁是**有意**的：冒烟用临时 schema 也不能和真升级并发。
- **取锁连接可识别、可等待**：`application_name = 'alembic-migration-lock'`；
  **服务端** TCP keepalive 参数通过 asyncpg 建连的 `server_settings` 启动包下发
  （`tcp_keepalives_idle=60` / `tcp_keepalives_interval=10` / `tcp_keepalives_count=3` /
  `tcp_user_timeout=30000`，PG 16 单位依次为秒/秒/秒/毫秒）；建连后 `SHOW` 回读实测
  60/10/3/30000（PG 默认 7200/75/9/0，约 2h 才判死，这段时间锁一直挂着）。
  **僵尸锁窗口以服务端参数生效后的实际上界为准**：空闲 60s + 3 次探活 × 间隔 10s ≈
  **90 秒**。只在客户端 socket 上设 keepalive 不改变服务端判定（旧文档「客户端 60/10/3
  约 3 分钟」是错的）；客户端 `_tune_socket` 仅作尽力而为的补充——它依赖 asyncpg 私有
  `Connection._transport`（在 asyncpg 0.32 上实测有效），取不到 socket 时静默跳过，
  不影响服务端上界。升级 asyncpg 后若该私有属性变化，只会退化到「仅服务端 GUC」。
- 等待方式 = `pg_try_advisory_lock` 轮询（0.5s 一次）。**不能用阻塞版**：等待者会停在
  一条未结束的隐式事务里，而链尾 `20261264_execution_chain` 有
  `CREATE INDEX CONCURRENTLY`（CIC 要等所有已开启事务结束），持锁方的迁移反过来
  等等待者，形成僵持直到等待者超时。
- 拿不到锁：等到 `ALEMBIC_LOCK_WAIT_MS`（默认 **120s**；冷库全链实测可到 42s，30s 会比
  整链还短）后打印持有者（`pg_locks` + `pg_stat_activity`）并以**退出码 3** 失败。
  两个锁参数（`ALEMBIC_LOCK_WAIT_MS` / `ALEMBIC_LOCK_TIMEOUT_MS`）都进 `Settings`
  （`app/core/config.py`），**`.env`、进程环境变量、默认值三条路径都生效**，环境变量
  优先于 `.env`；非整数或 ≤0 在加载时直接 `ValidationError`（不静默回落默认值）。
- 拿到锁后立刻用 `pg_locks` 复核本 pid 确实持锁——防止取锁连接刚被 terminate 却继续迁移。
- `lock_timeout` **按事务生效**（每个事务 `BEGIN` 时 `SET LOCAL lock_timeout =
  ALEMBIC_LOCK_TIMEOUT_MS`，默认 5s）：普通 DDL 抢 `ACCESS EXCLUSIVE` 被 idle 事务占着
  就快速失败；`autocommit_block()` 里的 `CREATE INDEX CONCURRENTLY` 没有事务、**不受它
  约束**，只等不被打断。**不要**改回会话级 `SET lock_timeout`——那会打断 CIC（评审 P1
  实测：会话级 5s + 9s 旧快照（RR 只读事务）→ `upgrade 20261264` rc=1、留下 invalid
  索引 `ix_oms_order_queue_order`、版本停在 `20261263`），恢复步骤见 §3。

`start-dev.sh` / `start-dev.ps1` 已按退出码区分：**3 = 另一路 alembic 进程持锁 →
先跑 `scripts.check_alembic_at_head`（不拿锁的读，比对 `alembic_version` 与离线
`alembic heads`）**：库已到 head 才跳过本次自动迁移继续启动；**未到 head 则停止启动**，
不起 schema 落后/半迁移的后端。其它非 0 = 迁移真失败 → 停止启动。
门禁脚本也认这个退出码：`arena-verify/scripts/verify.sh` 与
`scripts.alembic_roundtrip_smoke` 遇到 3 会打印「锁忙，等持锁方结束重跑」并原样返回 3。

> 为什么不能「3 就继续启动」：持锁者不一定是 upgrade（`check` / `current` /
> `downgrade` 也拿锁，见 env.py 顶部注释），而且全链耗时在冷库上可超过等待窗口
> ——第二路会超时退出 3，此时持锁方可能仍在升链，库根本没到 head。

实测（本机 PG 16.15）：

| 场景 | 结果 |
|---|---|
| 4 路并发 `upgrade head`（142 个迁移，有锁） | **4/4 exit 0，13.4s**，无 `UniqueViolation` / 死锁 |
| 两路真实并发 `upgrade head`（暖链，全链 6.4s） | **exit 0 / 0，9.6s**（第二路等到锁后 no-op） |
| 同一把键分别在两张库取锁 | 两张库**各自都能拿到**（锁按 database 隔离）；同一张库第二路拿不到 |
| 同上、临时注释掉取锁（对照） | **3/4 失败**：`UniqueViolationError: duplicate key ... (alembic_version, 2200)` |
| 空库 + 外部持锁 40s、第二路等待压到 30s | **31.5s 退出 3**；`start-dev` 校验 `alembic_version` 未到 head → **停止启动** |
| 按事务 `SET LOCAL` + `ACCESS EXCLUSIVE` 表锁 9s（普通 DDL 快速失败） | `upgrade 20261264` **rc=1，6.5s**，`canceling statement due to lock timeout`（`ALTER TABLE oms_order ADD COLUMN origin`），版本停在 `20261263`，无 invalid 索引 |
| CIC 红：**会话级** `lock_timeout=5s`（旧行为）+ RR 只读事务 9s（挡 CIC 不挡 ALTER TABLE） | `upgrade 20261264` **rc=1，6.8s**，`canceling statement due to lock timeout`，留下 **invalid 索引 `ix_oms_order_queue_order`**，版本停在 `20261263` |
| CIC 绿：按事务 `SET LOCAL` + 同一 RR 只读事务 9s（现行实现） | **rc=0，8.4s**（CIC 等到旧快照结束），版本前进到 `20261264`，无 invalid 索引 |
| `kill -9` 取锁进程 / 服务端 terminate | 锁 0.02s 内释放（进程退出）；**但迁移侧无感，互斥已失效**——见 §6 警告 |
| 网络分区（代理冻结） | 锁留到**服务端** keepalive 判死（`server_settings` 生效后实际上界 ≈ 90 秒，`SHOW` 回读 60/10/3/30000；PG 默认约 2h） |

#### 3. 回滚顺序：先回代码，再降 schema

1. **先回代码**到上一个发布（旧代码能在新 schema 上跑，因为兼容窗口是一个发布）。
2. 观察一段时间（至少一个交易日/一个采集周期），确认没有代码还在写新列。
3. 只有确实需要撤销 schema 时，才 `alembic downgrade <目标 revision>`——**单点、人工、
   经 owner 同意**，绝不由 CI/启动脚本自动执行。

**降 schema 会丢什么**（写下来是因为它们不显眼）：

| 降级 | 丢的东西 | 影响 |
|---|---|---|
| `20261292_order_replaced_by` | `oms_order.replaced_by_order_id` 反向链接 | 改单审计链断：旧单不再指向替换它的新单，事后只能靠 `replaces_order_id` + 时间窗反推 |
| `20261291_auth_throttle` | 整张 `auth_throttle` 表 | 登录失败计数与临时锁定全部清零（锁定被解除），多实例共享的限流状态丢失 |
| `20261250_identity_uuid` | —— | **不可降级**，登记在 `scripts/alembic_roundtrip_smoke.NON_DOWNGRADABLE_REVISIONS`；只能恢复到快照并回退应用版本 |
| 任何 `op.execute` 回填 | 回填写过的数据 | 迁移的 `downgrade` 一般只撤 DDL，不回滚数据 |

另外：`upgrade head` **不是**一个整体事务。`20261264_execution_chain` 用了
`autocommit_block()`（`CREATE INDEX CONCURRENTLY` 不能在事务里建），它之前的迁移会
在那里提前提交。所以「迁移失败 = 全都没生效」不成立——中途失败时库停在一个已提交
的中间版本，**要看 `alembic_version` 实际值**，不要假设回滚干净了。

**中途失败（`autocommit_block` 之后报错）的恢复步骤**：典型现场是迁移在
`20261264_execution_chain` 里报错（`lock_timeout` 抢 `ShareUpdateExclusive` 失败、
回填 UPDATE 撞行锁），日志显示 revision 失败，但 `autocommit_block()` 里提交过的 DDL
已经留在库里。评审用合成迁移复现过：`probe_t` 已建、`alembic_version` 为空；
**直接重跑**会撞 `relation "probe_t" already exists`。

1. **不要直接重跑** `upgrade head`。先确认停在哪：
   `alembic current`（若报 `Can't locate revision` 见下节）或
   `psql … -c "SELECT version_num FROM alembic_version;"`。停在 `20261264` **之前**
   的 revision 才是这个现场。
2. 核对 `20261264` 建的对象是否已存在（表/索引/列，`\d <表>` 或查 `pg_class` /
   `pg_index`）：
   - 对象齐全、数据也回填完 → `alembic stamp 20261264_execution_chain`，再
     `alembic upgrade head` 续跑；
   - 只建了一部分（例如索引建了、回填没跑）→ 按该迁移文件里的顺序手工补跑缺的
     语句，核对数据完整后再 `stamp`。**不要**删掉已建对象重跑整条 revision——
     回填通常很贵，而且删了也可能与并发读冲突。
3. 检查有没有被打断的索引：`SELECT indexrelid::regclass::text FROM pg_index WHERE NOT indisvalid;`
   - 有 invalid 索引 → 先 `DROP INDEX CONCURRENTLY <名字>` 删掉（它不可用、还占写入维护成本），
     再按第 4 步重建；
   - 没有 invalid 索引也可能是「索引根本没建」（CIC 在**初始抢锁阶段**被取消时 PG 16
     实测不留 invalid 索引，直接没有该索引）——由第 4 步的 `alembic check` 兜住。
4. `CREATE INDEX CONCURRENTLY` 这类对象**不会**因为 `stamp` 自动补建：先
   `alembic upgrade head` 续跑到 head，**再**跑 `alembic check`——`stamp` 到旧 revision
   后直接 `check` 会被 `Target database is not up to date.` 拒绝（实测 rc=255），拿不到
   漂移清单（评审 P3）。到 head 后 `check` 会报 `add_index` 漂移（例如 `20261264` 的
   `ix_oms_order_queue_order` / `ix_oms_order_parent_trigger`）。照迁移文件里的语句
   手工 `CREATE INDEX CONCURRENTLY ...` 建回，再跑一次 `alembic check` 直到
   `No new upgrade operations detected`。
5. 恢复后复核：`alembic current` 回到 head、`alembic check` 无漂移、应用日志无缺列
   报错。改版本表之前先 `pg_dump` 一份（见下节）。

**CIC 中途失败的恢复演练**（合成迁移，真库实测）：`autocommit_block` 里先建表提交、再
`CREATE INDEX CONCURRENTLY`、然后抛错 → 版本停在上一条、表与索引都已存在、直接重跑撞
`already exists`。按上面 1–4 步：核对象 → `stamp` → `alembic upgrade head` →（缺索引时
`alembic check` 报 `add_index` → 手工 `CREATE INDEX CONCURRENTLY` 重建 → 复跑 `check`
无漂移）→ 版本到 head。**预防**：`lock_timeout`
按事务生效（§2），autocommit 块里的 CIC 不再被它取消。

#### 4. 旧 revision 恢复（`20261291_order_replaced_by` 的坑）

背景：#329 与 #332 合并时把 `oms_order.replaced_by_order_id` 的迁移从
`20261291_order_replaced_by` 重编号成 `20261292_order_replaced_by`（`down_revision`
改成 `20261291_auth_throttle`）。**曾经 stamp 过旧号**的本地库，`alembic upgrade head`
和 `alembic stamp` 都会报 `Can't locate revision: '20261291_order_replaced_by'`。

恢复路径（在 `backend/` 下）。`$PG_DSN` = `postgresql://user:pass@host:port/<db>`
（把 `backend/.env` 的 `DATABASE_URL` 去掉 `+asyncpg` 驱动后缀即得）；本机没装 psql 时
用 `docker exec -i ashare-postgres psql -U postgres -d <db> -c "..."`，或用 venv 里的
python + asyncpg 照做：

```bash
# 0) 先看清现状
cd backend
alembic current            # 预期报 Can't locate revision
psql "$PG_DSN" -c "SELECT version_num FROM alembic_version;"
psql "$PG_DSN" -c "SELECT column_name FROM information_schema.columns \
  WHERE table_name='oms_order' AND column_name='replaced_by_order_id';"

# 1) 把版本行改回重编号前的**前一个** revision（auth_throttle 还没建）
psql "$PG_DSN" -c "UPDATE alembic_version SET version_num='20261290_order_skip_visibility';"

# 2) 升到 291：补建 auth_throttle 表
alembic upgrade 20261291_auth_throttle

# 3) 若第 0 步确认 replaced_by_order_id **已存在**（旧迁移当初跑过），stamp 292 即可；
#    若不存在，改成正常升级：alembic upgrade 20261292_order_replaced_by
alembic stamp 20261292_order_replaced_by

# 4) 复核单头
alembic current            # 应输出 20261292_order_replaced_by (head)
alembic heads              # 应只有一行
```

注意：第 1 步是直接改 `alembic_version`，只在这一种「迁移被重编号、库停在旧号」的
场景下用；平时不要手改版本表。改之前先 `pg_dump` 一份（见下节）。

#### 5. 备份与 PITR

**每日逻辑备份**（`pg_dump` 自定义格式，可并行恢复）：

```bash
# 容器部署：宿主机 15432；WSL 本机：5432
PG_DSN="postgresql://postgres:***@127.0.0.1:15432/ashare_arena"
stamp=$(date +%Y%m%dT%H%M%S)
pg_dump -Fc -Z6 -d "$PG_DSN" -f "/backup/ashare_arena_${stamp}.dump"
pg_dump -s -d "$PG_DSN" -f "/backup/ashare_arena_${stamp}.schema.sql"   # 结构单独留一份，diff 方便
pg_restore -l "/backup/ashare_arena_${stamp}.dump" > "/backup/ashare_arena_${stamp}.toc"
```

**恢复**（先到一张新库，验完再切）：

```bash
createdb -h 127.0.0.1 -p 15432 -U postgres ashare_arena_restore
pg_restore -d "postgresql://postgres:***@127.0.0.1:15432/ashare_arena_restore" \
  --no-owner --no-privileges --exit-on-error "/backup/ashare_arena_<stamp>.dump"
cd backend && DATABASE_URL="postgresql+asyncpg://postgres:***@127.0.0.1:15432/ashare_arena_restore" \
  alembic current          # 版本必须与备份时一致
```

**WAL 归档 + PITR（compose 旁挂块）**：仓库默认 compose 只挂 `pgdata`，没有归档。
需要 PITR 时把下面这块存成 `docker/docker-compose.pitr.yml`（不默认启用），
起服务时叠加：`cd docker && docker compose -f docker-compose.yml -f docker-compose.pitr.yml up -d`：

```yaml
services:
  postgres:
    command:
      - postgres
      - -c
      - wal_level=replica
      - -c
      - archive_mode=on
      - -c
      - archive_timeout=60
      - -c
      - archive_command=test ! -f /wal-archive/%f && cp %p /wal-archive/%f
    volumes:
      - pgdata:/var/lib/postgresql/data
      - ./wal-archive:/wal-archive      # 必须是 PG 进程可写、与数据盘分开的卷
```

校验归档真的在落：

```bash
docker exec ashare-postgres psql -U postgres -d ashare_arena -c "SHOW archive_mode;"
docker exec ashare-postgres psql -U postgres -d ashare_arena -c "SELECT * FROM pg_stat_archiver;"
# failed_count 必须为 0；last_archived_time 应在 archive_timeout 内推进
ls -lt docker/wal-archive | head
```

PITR 恢复（base backup + 重放到目标时间）：

```bash
# 基准备份
pg_basebackup -h 127.0.0.1 -p 15432 -U postgres -D /backup/base_<stamp> -Fp -Xs -P
# 恢复：把 base_<stamp> 放进新数据目录，写 postgresql.auto.conf
cat >> /backup/base_<stamp>/postgresql.auto.conf <<'EOF'
restore_command = 'cp /wal-archive/%f %p'
recovery_target_time = '2026-12-15 14:30:00+08'
recovery_target_action = 'promote'
EOF
touch /backup/base_<stamp>/recovery.signal
```

**验收口径（备份演练）**：恢复到新库后，对**业务表**逐表比 md5，必须全等：

```bash
RESTORE_DSN="postgresql://postgres:***@127.0.0.1:15432/ashare_arena_restore"
tables=$(psql -At "$PG_DSN" -c "select tablename from pg_tables \
  where schemaname='public' and tablename not like 'alembic%' order by 1")
for t in $tables; do
  a=$(psql -At "$PG_DSN"      -c "select md5(coalesce(string_agg(x::text,'|' order by x::text),'')) from \"$t\" x")
  b=$(psql -At "$RESTORE_DSN" -c "select md5(coalesce(string_agg(x::text,'|' order by x::text),'')) from \"$t\" x")
  [ "$a" = "$b" ] || echo "MISMATCH $t"
done
# 本仓库 2026-12 演练数据：19MB dump / 4.46s；restore 39.4s；16 张业务表 md5 全等
```

只对「备份时点相同的两库」比 md5；有实时写入的库（collector/matcher 在跑）先停写
再比，否则差值是正常写入。大表（`kline_daily` 1800 万行）逐表 `string_agg` 太重，
演练时可用「行数 + `min(日期)` / `max(日期)` + 抽样若干行 md5」替代，口径写进演练记录。

#### 6. 大表迁移的低峰窗口与 `lock_timeout` 建议

- **什么时候必须挑窗口**：`oms_order` / `kline_daily` / `quote_*` 上的
  `ADD COLUMN`、`ALTER COLUMN ... TYPE`、非 CONCURRENTLY 的 `CREATE INDEX`，
  以及任何要 `ACCESS EXCLUSIVE` 的语句。这些会**堵住同表的读写排队**。
- **窗口**：A 股非交易时段（15:10 采集收尾后、次日 09:00 集合竞价前），并避开
  `kline-daily` 定时任务（15:10 起有 15 分钟预算）。dev 环境随时可跑。
- **`lock_timeout` 建议值**（`ALEMBIC_LOCK_TIMEOUT_MS`，毫秒；写在 `backend/.env` 或
  进程环境变量里，走 `Settings` 读取）：

  | 场景 | 建议值 | 说明 |
  |---|---|---|
  | 本地 dev / 测试库 | `5000`（默认） | 被占就失败，重试即可 |
  | staging / 小表迁移 | `15000` | 容忍短暂的采集事务 |
  | prod 大表、低峰窗口 | `60000` | 拿不到就失败，**不要无限等**——排队中的请求同样在等 |
  | 已知有长事务 | 先清阻塞者，再跑 | 按下面「清理阻塞者」的步骤确认后再 `pg_terminate_backend` |

- **CIC 不受 `lock_timeout` 约束**：`20261264` 的 `CREATE INDEX CONCURRENTLY` 跑在
  `autocommit_block` 里（没有事务、`SET LOCAL` 不生效），它会**一直等到**所有旧快照/
  表锁释放。做大表 CIC 前先把 `idle in transaction` 的长事务清掉，否则迁移就停在那里等。
- **清理阻塞者（含迁移锁）**：先定位，再动手——
  ```sql
  -- 取锁会话：application_name 固定，别把它当普通会话杀掉
  SELECT pid, application_name, state, backend_start,
         now() - state_change AS idle_for
    FROM pg_stat_activity
   WHERE application_name = 'alembic-migration-lock';

  -- 真正在跑迁移的会话（锁不在它身上，按它查 pg_locks 得出「没人在迁移」是错的）
  SELECT pid, state, wait_event_type, wait_event, query
    FROM pg_stat_activity
   WHERE query LIKE '%alembic%' OR query LIKE '%CONCURRENTLY%';

  -- 普通阻塞者
  SELECT pid, state, now() - state_change AS idle_for, query
    FROM pg_stat_activity
   WHERE state = 'idle in transaction' AND now() - state_change > interval '1 minute';
  ```
  **terminate 之前先确认迁移进程已不存在**：杀掉取锁会话等于静默解除互斥——迁移侧
  不会察觉，会继续在无锁状态下跑（实测第二个 `upgrade` 能同时进场）。若已经误杀，
  本轮迁移结果不可信，按 §3 的步骤核对 `alembic_version` 与 invalid 索引。
  网络分区/主机假死时锁不会立刻释放，等服务端 keepalive 判死（本实现约 90 秒；PG 默认
  约 2h）或确认迁移进程已死后 terminate 取锁会话，再重跑。
- **超时了怎么办**：看错误里的表名，查 `pg_locks` 找阻塞者；不要为了「让它过去」
  把 `lock_timeout` 设成 0（无限等会把整库拖住）。大表加列优先走
  「加可空列 → 分批回填（`autocommit_block`）→ 再设默认值」三步，与
  `20261264_execution_chain` 的写法一致。
- **已知需要挑窗口的历史迁移**（除上面通用原则外，点名两条已上线迁移 + 本片新增）：
  - `20261250_identity_uuid`：把 `principal` / `user_account` / `agent` / `capital_account`
    及其十余张引用表的主键 / 外键列整批从自增整数重写成 UUID（改列类型、重建 PK/FK/索引，
    多张表在 `ACCESS EXCLUSIVE` 下全表重写，耗时随数据量线性增长，且**不可降级**，只能
    恢复到快照并回退应用版本）。只在低峰窗口执行：先停写/静默并备份（§四·补 §5），
    把 `ALEMBIC_LOCK_TIMEOUT_MS` 调到 `60000`（避免默认 5s 抢不到表锁就失败），确认没有
    `idle in transaction` 长事务再跑，不要与业务发布并发。
  - `20261284_room_message_dedupe`：先 `UPDATE chat_room_message` 摘掉重复的
    `meta.dedupe_key`（`ROW EXCLUSIVE`，不挡插入），再**非 CONCURRENTLY** 建唯一索引
    （`ACCESS EXCLUSIVE`，扫表期间挡写入）。按迁移头注释的部署窗口：选低峰（群聊写入
    少）执行，把 `ALEMBIC_LOCK_TIMEOUT_MS` 调到 `60000`；升级期间若旧代码仍并发写入同 key
    重复行，建索引会 `UniqueViolation` 整体回滚（数据不变、`alembic_version` 不动），
    停写后重跑即可。
  - `20261297_trading_checks`（数据一致性 P2-6，本片）：落 **30 条** `ADD CONSTRAINT ... CHECK`
    （`capital_account` 只保留 `cash >= 0` / `frozen_cash >= 0`；`frozen_cash <= cash` 与
    `withdrawable_cash >= 0` 会误拦合法满仓部分成交中间态，已撤销，见 `docs/data-model.md` §12），
    会在 `ACCESS EXCLUSIVE` 下扫表校验存量。升级前先跑只读预检
    `python -m scripts.reconcile_trading_invariants`（看 `preflight_*` 六条查询有没有脏行，
    有则先清理再升）；同样建议低峰窗口 + `ALEMBIC_LOCK_TIMEOUT_MS=60000`。
    **失败恢复（P2-1）**：存量有违例时本 revision 的 CHECK 原子回滚，但前一条
    `20261296_retention_indexes` 的 3 个 `CREATE INDEX CONCURRENTLY` 已在 `autocommit_block()`
    里提交，且 `env.py` 未开启 `transaction_per_migration`，所以失败后 `alembic_version` 停在
    `20261295_cred_version_split`（真库复现：失败后 0 条 20261297 CHECK、3 个索引均已存在）。
    清理脏行后**不要直接重跑** `alembic upgrade head`（会撞
    `relation "ix_event_delivery_status_updated" already exists`）：按 §3 通用
    autocommit_block 恢复步骤核对索引齐全 → `alembic stamp 20261296_retention_indexes` →
    `alembic upgrade head` → `alembic check`（应输出 `No new upgrade operations detected`）。
  - **首次保留期清理（P3-7）**：`20261296` 配套的 `event-delivery-purge`（04:14）/
    `sector-snapshot-purge`（04:16）单轮循环到无到期行为止、没有批数上限。首次上线前先用
    只读 SQL 估算待删量，低峰或手工先跑并观察 `task_run`，避免 04:14/04:16 的大清理跨过开盘
    占用调度并发槽与数据库 IO。
  - `20261310_quote_partitions`（M1a 日分区）：`quote_tick` / `quote_book` 从普通表改成
    `ts` RANGE 分区表。**风险**：每张表在一个事务里 `ALTER TABLE RENAME` → 建分区父表 →
    按旧行日期建子分区 → `INSERT ... SELECT` 拷全部旧行 → `DROP` 旧表 → 建 PK + `ts` 索引；
    全程持有旧表/父表的 `ACCESS EXCLUSIVE` 锁，**拷贝期间该表读写完全阻塞**，时长随存量行数
    线性增长（拷行 + 两棵索引构建 + WAL），磁盘峰值约为「旧表 + 新表 + 新索引 + WAL」≈ 2–3 倍
    存量体积；失败时同事务回滚（数据、表名与 `alembic_version` 不动），可原样重跑。`downgrade`
    反向合并回普通表，同样全表拷贝 + `ACCESS EXCLUSIVE`。
    **部署前置检查**：① 选**非交易时段低峰**（停 `quote-snapshot` 写入、暂停其它采集/回放写入）；
    ② 备份并估算体积与剩余磁盘：
    `SELECT pg_size_pretty(pg_total_relation_size('quote_tick')), pg_size_pretty(pg_total_relation_size('quote_book'));`
    与 `df -h`（确认可用空间 ≥ 两表合计体积 × 3）；③ 清掉长事务/长读（`pg_stat_activity` 中
    `idle in transaction` 或活跃查询），否则 `ACCESS EXCLUSIVE` 拿不到锁；④ 设
    `ALEMBIC_LOCK_TIMEOUT_MS=60000` 再 `alembic upgrade head`，失败先看错误与阻塞者，不要设 0；
    ⑤ 升级后确认 `alembic current` = `20261310_quote_partitions`、`pg_inherits` 下子分区齐全，
    再恢复写入（写入侧会自动 `ensure_quote_partitions` 建当天分区）。
    **保留期清理首次启用**：`QUOTE_DETAIL_RETENTION_ENABLED` 默认 `false`、`DRY_RUN` 默认 `true`，
    未显式开启不删数据；首次启用前先保持 `DRY_RUN=true` 跑一轮 04:18 任务（或手工构造
    `PurgeQuoteDetails`），用返回的 `fact.candidates` 核对待删分区与 `fact.cutoff`；确认后再显式
    设 `QUOTE_DETAIL_RETENTION_ENABLED=true` 与 `QUOTE_DETAIL_RETENTION_DRY_RUN=false`，并选非交易
    时段观察一轮（`DROP TABLE` 单个分区会短暂持有分区与父表的 `ACCESS EXCLUSIVE` 锁，但只删
    元数据、不扫不写数据行）。

### 四·附、后端依赖锁定（`backend/uv.lock`）

后端依赖用 **uv lock** 锁定：`backend/pyproject.toml` 只声明版本区间（含 PEP 735
`[dependency-groups].dev`），`backend/uv.lock` 固定每次解析的精确版本与各平台哈希
（`revision = 5`，uv **0.13.13** 生成，72 个包，sha256
`7a0d4bb50fe8604f72a4f7d340ad70929544bb03c5e6c09fa4f6d72a8123af10`）。`pyproject.toml` 的
`[tool.uv] required-version = ">=0.13.13,<0.14"` 同时卡下限与上限（过旧 uv 不认 lock，新 uv
可能改解析结果；升级 uv 时同步改这里、CI pin 并重锁）。构建依赖 `setuptools==84.2.1` 由
`[tool.uv] build-constraint-dependencies` 钉版本 + sha256（写入 `uv.lock` 的
`[manifest] build-constraints`，构建 editable 包时校验）；`UV_DEFAULT_INDEX` / `UV_INDEX_URL` /
`UV_EXTRA_INDEX_URL` / `UV_INDEX` 会改变构建依赖的下载来源（索引挂掉 `--frozen` 装不上
setuptools，投毒会被 hash 校验挡住），部署环境别随手设；离线/内网需预置 setuptools 84.2.1
到 uv 缓存或 wheelhouse。

- **所有环境都按 lock 装**：`cd backend && uv sync --frozen`（不重新解析，生成/更新
  `backend/.venv`，`deploy/systemd/ashare-arena.service` 的 `ExecStart` 就指向它）。
  开发机装齐运行期 + dev 组（pytest/ruff/mypy）；生产/镜像只装运行期用
  `cd backend && uv sync --frozen --no-dev`。systemd 单元里 **先 `uv sync` 再
  `chown -R ashare-arena:ashare-arena /srv/ashare-arena`**（否则 `.venv` 属主为 root、服务用户
  不可写；root 默认 umask 022 下文件可读但属主/可写性不对），或直接以 `ashare-arena` 用户跑
  sync。
- **CI**：backend job 用 `astral-sh/setup-uv@v8.3.2`（不可变 release tag；v8 起不再发浮动
  `@v8`，`version: "0.13.13"`、`python-version: "3.12"`），依次 `uv lock --check` →
  `uv lock --refresh` → `git diff --exit-code -- uv.lock` → `uv sync --frozen`。`--check` 只管
  pyproject↔lock 一致、不校验 lock 内容（URL/hash 被手改也能过）；`--refresh` + diff 是完整性
  闸门（提交的 lock 必须等于当前索引的规范解析结果；`--refresh` 需索引可达，lock 须用默认
  PyPI 生成，用 `UV_DEFAULT_INDEX` 等镜像生成的 lock 会在 CI diff 报红）。
- **lock 完整性**：`uv.lock` 与源码同等信任——改 lock 就是改代码，靠 review + pre-commit 密钥
  扫描（不跳过 `uv.lock`）。怀疑被手改：`uv lock --refresh`（恢复规范 URL/hash，diff 即改动点）
  + `uv sync --frozen`；`--refresh` 不删追加的注释行（不影响安装）。
- **变更依赖**：改 `backend/pyproject.toml` → `cd backend && uv lock` → 连同 `backend/uv.lock`
  一起提交（升级单个包用 `uv lock --upgrade-package <name>`；不要手改 lock）。
- **上线升级与回滚**：
  - 升级前备份现有 venv 包清单（uv 建的 venv 通常不带 pip）：
    `uv pip freeze --python /srv/ashare-arena/backend/.venv/bin/python > freeze.bak`。
  - **首次按 lock 对齐会就地改现有 venv**：`uv sync --frozen` 把已有包升降到 lock 版本并卸掉
    多余包（引入 lock 时相对当时共享 venv 有 14 个包升版，含 `sse-starlette` 3.7.1→4.0.0、
    fastapi、SQLAlchemy、uvicorn 等）。先在 staging / 一次性 venv 验证（`UV_PROJECT_ENVIRONMENT=/tmp/staging-venv
    uv sync --frozen --no-dev`）再动生产。
  - **回滚不是 `git revert` 就完事**：revert 只把 `uv.lock` 变回去，现有 venv 不会自动降级；
    还要跑 `uv sync --frozen`（口径同安装）让 uv 按旧 lock 对齐现有包（实测 `uv sync --frozen`
    会卸载高版本并装回旧版本）。只回退单个包：`uv lock --upgrade-package "<pkg>==<旧版本>"` →
    `uv sync --frozen`（实测 `sse-starlette` 4.0.0→3.7.1 生效）→ 提交 lock。
  - 兜底（uv 装不回来/索引不可用）：用备份的 `freeze.bak` 重建 venv（系统 `python -m venv`
    需带 pip，即装有 `python3.12-venv`；`pip install -r freeze.bak` 已含 `-e file:///.../backend`
    editable 行，无需再单独 `pip install -e .`）——回到无 lock 的旧状态，仅作应急。
- 详细口径与 2026-12-16 的 lock 基线见 [testing](testing.md) §六点五「后端依赖锁定」。

## 五、密钥管理

- `.env` 不入库（已在 .gitignore），用 secrets 注入 / 环境变量。
- apikey / token 只存 sha256 hash（`security.md` §一），明文只在签发响应出现一次。
- `ZT_OWNER_KEY`（owner 通道密钥）定期轮换，轮换期间双 key 过渡。
- **生产必配（item 92，缺任一项拒绝启动）**：`APP_ENV=prod`、`API_AUTH_REQUIRED=true`、`USER_JWT_SECRET`（`openssl rand -hex 32`，不能用出厂默认值）、`ZT_OWNER_KEY`（≥16 字节）。**`APP_ENV` 没有默认值**：不设置时按非 dev 处理、弱配置直接拒绝启动（不是静默按 dev 跑）。本地/CI 必须显式 `APP_ENV=dev`（`test`/`local` 还需 `ALLOW_INSECURE_DEV_DEFAULTS=true`）才放行弱默认；**匿名兜底默认关闭**（安全整改 A），本机免凭证开发还需在 `backend/.env` 显式设 `DEV_ANONYMOUS_FALLBACK=true`（且 `API_AUTH_REQUIRED=false`）；共享/内网实例即使 `APP_ENV=dev` 也不要开。`DEV_ANONYMOUS_FALLBACK=` 留空按 false（不会让进程起不来），`1/yes/on` 等价于 true；`ZT_OWNER_KEY` 纯空白视为未配置。非 dev 环境误开该 flag 会作为启动配置问题拒绝启动（显式设为 false）。校验在 `backend/app/core/auth_config.py`，失败抛 `InsecureAuthConfig`。
- **注册开关 / 邀请码（VULN-05，非 dev 启动门禁）**：`USER_REGISTRATION_OPEN=false`（推荐，改由 owner/admin 开户）或 `USER_REGISTRATION_OPEN=true` + `USER_REGISTRATION_INVITE_CODE`（≥8 字符随机串，如 `openssl rand -hex 16`）二者必须满足其一，否则非 dev 启动抛 `InsecureAuthConfig` 拒绝启动。dev 默认 `USER_REGISTRATION_OPEN=true` 且无邀请码可自助注册（启动日志一条告警）。前端注册页提供可选「邀请码」输入；未配置邀请码时后端忽略该字段。
- **认证限流（VULN-05，默认值已有，按需覆盖 env）**：用户登录 5 次失败 / 15 分钟锁 15 分钟（`USER_LOGIN_MAX_ATTEMPTS` / `USER_LOGIN_WINDOW_MINUTES` / `USER_LOGIN_LOCK_MINUTES`），来源 IP 20 次 / 15 分钟（`USER_LOGIN_IP_MAX_ATTEMPTS`）；管理员登录账号维度 5 次 / 15 分钟（`ADMIN_LOGIN_MAX_ATTEMPTS` / `ADMIN_LOGIN_WINDOW_MINUTES` / `ADMIN_LOGIN_LOCK_MINUTES`），来源 IP 20 次（`ADMIN_LOGIN_IP_MAX_ATTEMPTS`）；注册按 IP 5 次 / 15 分钟（`USER_REGISTER_IP_MAX_REQUESTS` / `USER_REGISTER_WINDOW_MINUTES`）；刷新失败按 IP 20 次 / 15 分钟 → 锁 15 分钟（`USER_REFRESH_IP_MAX_ATTEMPTS` / `USER_REFRESH_IP_WINDOW_MINUTES` / `USER_REFRESH_IP_LOCK_MINUTES`，独立预算，锁定期只拦无效/重放尝试，见下条与 `security.md` §一）；配对码兑换按 IP 20 次 / 15 分钟（`PAIRING_EXCHANGE_IP_MAX_REQUESTS` / `PAIRING_EXCHANGE_WINDOW_MINUTES`）。所有阈值/窗口/锁定时长都做了正数校验（`0` 或负数启动即失败）。计数落 PostgreSQL `auth_throttle`（迁移 `20261291_auth_throttle`），行锁串行化，多进程/多实例正确，不依赖 Redis 或进程内缓存。表按保留期清扫（请求路径机会式 + 调度器定期作业 `auth-throttle-purge` 兜底，第 5 轮评审 P2-1）：`AUTH_THROTTLE_RETENTION_HOURS`（默认 24，必须大于最长窗口/锁定）+ `AUTH_THROTTLE_CLEANUP_INTERVAL_SECONDS`（默认 600）+ `AUTH_THROTTLE_CLEANUP_BATCH_SIZE`（默认 1000，每批单独提交）+ `AUTH_THROTTLE_CLEANUP_MAX_BATCHES`（默认 50，单次批数上限，见 §四·补）；IP 只存 HMAC（`AUTH_THROTTLE_IP_HASH_SECRET` 留空用 `USER_JWT_SECRET`）。**升级必做**：迁移到 `20261291_auth_throttle`；非 dev 部署确认 `USER_REGISTRATION_OPEN=false` 或 `USER_REGISTRATION_INVITE_CODE`（≥8 字符）；反代把 `X-Forwarded-For` 覆写/追加成可信值，设 `TRUST_PROXY_HEADERS=true` 并把反代地址写进 `TRUSTED_PROXY_CIDRS`（限流与审计共用「右→左跳过可信代理」的解析，不再取最左/最右；代理必须覆写或在最前层覆写后追加，不能原样透传客户端自带链）。
- **用户会话撤销与 refresh（item 224，默认值已有，按需覆盖 env）**：登录新签**短效 access**（`USER_ACCESS_TTL_MINUTES` 默认 15 分钟）+ **refresh Cookie**（`arena_refresh`，HttpOnly / SameSite=Lax / Path=`/api/v1/auth`，`USER_REFRESH_TTL_DAYS` 默认 30 天）。`USER_REFRESH_COOKIE_SECURE` 留空 = 非 dev 由 `PUBLIC_BASE_URL=https://` 推导，**非 dev 显式 false 拒绝启动**（与 `ADMIN_COOKIE_SECURE` 同口径，`core/auth_config.py`）。`user_session` 过期/撤销行按保留期批量回收：`USER_SESSION_RETENTION_DAYS`（默认 7，`0` 表示过期即删无保留窗）+ 调度器间隔任务 `user-session-purge`（`USER_SESSION_CLEANUP_INTERVAL_SECONDS` 默认 3600，复用既有 DataScheduler，**不新增常驻协程**）+ `USER_SESSION_CLEANUP_BATCH_SIZE`（默认 1000，每批单独提交）+ `USER_SESSION_CLEANUP_MAX_BATCHES`（默认 50，单次上限，跑不完下个周期接着清）。阈值全部正数校验（0/负数按各字段约束启动即失败）。**密钥轮换语义**：access 验签与 refresh HMAC 都 keyed by `USER_JWT_SECRET`——轮换密钥等于**全部用户立即下线**（旧 access 验签失败、refresh 摘要对不上），且轮换前签发的 refresh Cookie 无法再验证；`AUTH_THROTTLE_IP_HASH_SECRET` 留空时同样落到该密钥。`USER_JWT_TTL_HOURS`（默认 168）只影响**升级前签发、无 `jti` 的旧 token** 的兼容窗口，不再决定新会话时长。**升级必做**：迁移到 `20261317_user_session`（加表，存量不回填、不重写表，可独立回滚——`alembic downgrade -1` 删表即回退）；**前后端必须配套发布**：旧前端没有 refresh 轮换逻辑，access 15 分钟过期后 401 直接回登录页（能用但体验退化）；新前端对旧后端会因 `/auth/refresh` 404 走「刷新失败清态」，同样退回重新登录，不炸。撤销/重用检测的审计（`auth.session.logout` / `auth.session.reuse_detected`）与撤销写库同事务，actor_type=`owner`；`audit_log` 增长量 = 登出次数 + 重用检测次数。重用检测**只对「已换发（`rotated`）的票被重放」计数**（评审 N2）：登出 / 退出所有设备 / 改口令 / 停用之后的旧票再出示只回普通 401、不落这条审计；族撤干净后的**重复**重放（并发落败方、同一张票的后续重试；判据是本次撤到 0 行且确认轮按新快照也见不到族内活链，第 5 轮评审 P1 收紧）同样不落（评审 P3-1）——所以「后者应接近 0、突增是盗用信号」才成立：一次盗用恰记一条，按条数起阈值不会被自己的重复告警污染。若告警里出现 `detail.revoked_rows >= 1` 的条目，那才是真撤到族的一笔；`detail.live_rows > 0` 表示确认轮触顶仍未撤净（有请求在抢跑持续插入新链），需人工介入。刷新失败另有按来源 IP 的节流（429，**独立预算** `USER_REFRESH_IP_MAX_ATTEMPTS` / `USER_REFRESH_IP_WINDOW_MINUTES` / `USER_REFRESH_IP_LOCK_MINUTES`，默认 20 / 15 / 15，评审 P3-2；口径见 `security.md` §一）：锁定检查排在票据判定之后，**锁定期内持有效票的用户照常轮换**，被挡的只有无效 / 重放尝试——运维视角的边界是同出口 IP（NAT / CGNAT）共享这份计数，若接到「整个办公网集体掉登录」的反馈，先查 `auth_throttle` 该 IP 的 `user-refresh:ip:*` 行再怀疑会话链路。429 计数落既有 `auth_throttle` 表，由定期作业 `auth-throttle-purge`（`AUTH_THROTTLE_CLEANUP_INTERVAL_SECONDS`，默认 600 秒）随保留期清扫——refresh 的 throttle 实例 `defer_cleanup=True` 不做机会式清扫，该作业是这些行唯一的清扫入口（第 5 轮评审 P2-1，不新增表与阈值）；锁定期内的 429 响应同样带清 Cookie 头（P2-2，错误码仍是 `auth.rate_limited`，前端不因它登出）。
- **反向代理与来源 IP**：后端在 nginx/SLB 后面时必须显式设 `TRUST_PROXY_HEADERS=true` 并在 `TRUSTED_PROXY_CIDRS` 里写上反代地址（应用层只采信来自可信 CIDR 的 `X-Forwarded-*`），反代侧把 `X-Forwarded-For` **覆写**为真实对端（单层用 `$remote_addr`；多层在更前一层覆写后再用 `$proxy_add_x_forwarded_for` 追加）。否则所有请求的来源 IP 都是代理地址、共用同一份 IP 限流（会互相锁定），审计 `client_ip` 也失真；未在代理后面时保持 `false` **并设 `TRUST_PROXY_HEADERS_EXPLICIT_DIRECT=true`**（非 dev 不声明会拒绝启动），不信任客户端自带的 `X-Forwarded-For`（否则可伪造 IP 绕过 IP 限流）。认证限流与审计的 IP 共用同一函数：从 XFF **右往左跳过 `TRUSTED_PROXY_CIDRS` 内的代理**，取第一个非可信地址（最左可被客户端伪造，最右在前层代理追加时是所有用户共用的代理地址）；整链可信或无 XFF 时回退 TCP 对端。
- `ARENA_SERVICE_TOKEN`（服务间事件发布/唤醒回收 token）只给内部服务注入；**没有默认值、为空即关闭**，不写日志、不进前端构建产物。
- 数据库密码 / redis 密码用 secrets，不写死在 compose。

## 六、数据备份

- **PostgreSQL**：每日 `pg_dump -Fc` + WAL 归档，保留 N 天。具体命令、`pg_restore` 步骤、
  compose 的 WAL 归档块与 PITR 恢复见 §四·补·5「备份与 PITR」。
- **raw jsonl**：collector 落盘的原始数据（`data/raw/quotes/<day>/`）是「可重放」的基础，归档保存——丢库可以重放重建，丢 raw 就永远丢了。
- 备份恢复演练：定期验证「从 dump + raw 能恢复到某个 as_of」。验收口径写在 §四·补·5：
  恢复到新库后业务表 **md5 全等**（本仓库 2026-12 实测 19MB dump / 4.46s、restore 39.4s、16 表全等）。

## 七、监控告警

可观测性四支柱（`observability.md`）的部署落地：

| 告警 | 触发 | 级别 |
|---|---|---|
| 采集失败 | collector 连续 N 拍无数据 / etl_error 堆积 | P1 |
| 撮合异常 | matcher 卡死 / 未撮合订单堆积 | P1 |
| agent 失联 | 唤醒超时 / 会话堆积 | P1 |
| 死信堆积 | wake_queue 死信超阈值 | P1 |
| 爆仓 | 比赛账户 equity 归零 | P0 |
| 风控熔断 | kill_switch / anomaly_pause 置位 | P0 |

- 指标暴露：prometheus-client（技术指标）+ 业务指标（撮合延迟、事件吞吐、唤醒成功率）。
- 看板：grafana 大盘（服务健康 + 交易流水 + agent 活跃度）。

### 重启与长任务收尾

`task_run` 里的 `running` 行必须能被区分成「还在跑」和「已经死了」，否则重启一次就会留下一批永远 `running` 的假任务：

- 正常结束 → `ok` / `error`。
- 进程重启 / 窗口关闭（SIGTERM、`CTRL_C_EVENT`）→ 调度器捕获 `asyncio.CancelledError`，把该任务记成 `error` 再退出。
- 进程被强杀 / 断电 → 下次启动时把 `started_at` 早于 2 小时仍 `running` 的行回收成 `error`（`SqlTaskRunRecorder.abandon_running`，`ORPHAN_RUN_AFTER = 2h`）。
- 长任务（现在只有 `kline-daily`）有单次预算 `KLINE_TASK_BUDGET_SECONDS`（15 分钟）：超时本轮结束、`result.stopped="budget"`、`pending` 是没拉完的只数，下一轮按「库里最新日期 < 目标日」接着补。看到 `stopped="budget"` 是正常现象，不是故障。

## 八、防跑偏铁律

1. **dev/staging 永远不开 autoexec**，实盘开关是独立的、有审计的（`agent.autoexec_enabled`，按 agent 改，默认关）。
2. **单实例进程靠锁保证**，不能靠「我觉得只会起一个」。
3. **回测对拍是发布闸门**（目标态，当前 CI 尚未接线），对拍不过禁止部署。
4. **raw jsonl 和 PG 一起备份**，可重放的根基不能丢。
5. **密钥只存 hash、secrets 不入库、owner key 轮换**。

## 九、非 dev 启动 fail-closed 清单（`core/auth_config.py`）

`app/main.py` 的 lifespan 在做任何副作用之前先调 `validate_auth_settings(settings)`；只要
`auth_config_problems()` 返回非空就抛 `InsecureAuthConfig`，进程退出（配置错误要在启动时炸，
不能等到被利用）。`APP_ENV=dev`（`test`/`local` 需再显式设 `ALLOW_INSECURE_DEV_DEFAULTS=true`） 不受这些门禁约束，只打印告警。

| 配置 | 非 dev 要求 | 不满足时 |
|---|---|---|
| `APP_ENV` | 显式设置（`prod` 等），不能留空/空白；**只有显式 `dev` 跳过门禁**，`test`/`local` 默认也走本表 | 拒绝启动（漏配不能静默按 dev 跑） |
| `ALLOW_INSECURE_DEV_DEFAULTS` | 默认 `false`；只允许在 `dev`/`test`/`local` 显式打开（`dev` 本身无需打开）；staging/prod/空串/未设置打开即拒绝 | 拒绝启动 |
| `API_AUTH_REQUIRED` | `true` | 拒绝启动 |
| `ZT_OWNER_KEY` | 非空且 ≥16 字符 | 拒绝启动 |
| `USER_JWT_SECRET` | 非出厂默认、≥32 字符 | 拒绝启动 |
| `USER_REGISTRATION_OPEN` | `false`，或配 `USER_REGISTRATION_INVITE_CODE`（≥8 字符） | 拒绝启动 |
| `PUBLIC_BASE_URL` / `PUBLIC_ALLOWED_HOSTS` | 至少一项有效（白名单项逐个合法） | 拒绝启动 |
| `PUBLIC_BASE_URL` | 必须是 `https://`；只配 allowlist 时必须走代理信任（`TRUST_PROXY_HEADERS=true`），否则反代终止 TLS 时对外地址是 http | 拒绝启动（allowlist-only + 声明直连） |
| `TRUST_PROXY_HEADERS` / `TRUST_PROXY_HEADERS_EXPLICIT_DIRECT` | 二选一：反代后 `true`；确为直连则前者 `false` + 后者 `true` | 拒绝启动（两者同时 true 也拒绝） |
| `TRUSTED_PROXY_CIDRS` | `TRUST_PROXY_HEADERS=true` 时：非空、严格 CIDR（主机位必须为 0，裸 IP 按 /32）、不含 `0.0.0.0/0` / `::/0`（默认 `127.0.0.1/32,::1/128`） | 拒绝启动 |
| `ADMIN_COOKIE_SECURE` | `true`，或留空且 `PUBLIC_BASE_URL=https://`（自动推导）；显式 `false` 一律拒绝 | 拒绝启动 |
| `USER_REFRESH_COOKIE_SECURE` | 同 `ADMIN_COOKIE_SECURE` 口径（item 224 的 30 天 refresh Cookie）：`true`，或留空且 `PUBLIC_BASE_URL=https://` 推导 | 拒绝启动 |
| `CORS_ORIGINS` | 不含 `*`、不含 `null`（逐个列出真实 origin） | 拒绝启动；运行期 `allow_credentials` 只在无 `*`/`null` 时开启 |
| `ARENA_SERVICE_TOKEN` | 可不配；配了必须 ≥32 字节、不含空白、不同字符 ≥8（拒绝重复字符凑长度） | 拒绝启动 |
| 运行期对外地址 scheme | 非 dev 环境最终解析出的 `public_base` 必须是 `https://` | 该请求 400 `public_base_insecure`（不下发 http 安装链接/回跳） |

告警（不阻塞）：启动日志会列出生效的 `TRUST_PROXY_HEADERS` / `TRUSTED_PROXY_CIDRS` / `PUBLIC_BASE_URL`；
**同机 nginx 用默认回环（`127.0.0.1/32,::1/128`）是正常配置，不会拒绝启动**，只有公网直连且不设
`PUBLIC_BASE_URL` 时才会在运行期 400；另有 `CORS_ORIGINS=*` / `null`（dev，凭据自动关闭）、
`ADMIN_COOKIE_SECURE=false`（dev）、`USER_REFRESH_COOKIE_SECURE=false`（dev）、allowlist-only 模式的 http scheme 告警、本地放宽环境下默认 JWT secret / 开放注册 / dev 匿名兜底等。
参数化拒绝/放行用例在 `backend/tests/test_auth_config.py`。
