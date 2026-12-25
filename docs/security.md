---
title: 安全细则
aliases: [Security, 安全]
status: stable
updated: 2026-12-25
tags: [doc/reference, domain/shared, domain/security]
code_anchor: [backend/app/shared/security, backend/app/core/auth_config.py, backend/app/core/route_auth_precheck.py, backend/app/core/http_protocols.py]
---

# 安全细则

用户 JWT 的 sub 对应 principal UUID，uid 对应用户 UUID。切换后需重新登录。后端按用户 UUID 校验 agent 归属，再按绑定校验资金账户。管理员使用独立 Cookie 与权限点。

> 对齐真实券商 / 交易所的安全模型：**身份认证（谁在操作）→ 授权（能做什么）→ 风控（能做多大）→ 审计（做了什么）→ 隔离（账户隔离）**。任何一层缺失，agent 都可能越界操作。

## 一、身份认证（谁在操作）

- **配对码（pairing code）**：一次性、24h 过期，仅用于「首次接入换 apikey」（见 `agent-bridge.md` §1.1）。配对码不是长效凭证。
- **apikey**：长效日常调用凭证。签发时生成 `apikey` 明文只出现一次，库存 sha256 hash，明文丢了只能重签。
- **session 绑定**：每次唤醒开一次性 session（`principal_session`），跑完 revoke。**身份只来自 session 绑定，不来自请求体**——工具永远不看请求里的 `agent_id` 参数，只认 `session_id → principal`。
- **owner 通道**：owner 用 `X-ZT-Key` 头。`ZT_OWNER_KEY` 未配置时，所有 owner 写接口返回 403 `auth.owner_key_unconfigured`（不降级成无鉴权）；**唯一例外是本地开发显式 opt-in**：`APP_ENV=dev`（`test`/`local` 需再显式设 `ALLOW_INSECURE_DEV_DEFAULTS=true`）、`DEV_ANONYMOUS_FALLBACK=true`、`API_AUTH_REQUIRED=false` 三者同时满足时才启用 `owner:dev` 兜底（默认关闭；每次进程首次使用会打 warning，写操作照常以 `owner:dev` 落审计，item 92 + 安全整改 A）。
- **dev 匿名兜底（显式 opt-in，默认关闭；安全整改 A / VULN-01/02/12）**：`require_agent` / `require_owner` / `require_owner_or_service` / `require_wakes_reader` / `require_agent_scope` / `strategy` 的 `current_actor` 共用唯一开关 `dev_anonymous_fallback_enabled(settings)`（`app/core/auth_config.py`）：只有 `APP_ENV=dev`（`test`/`local` 需再显式设 `ALLOW_INSECURE_DEV_DEFAULTS=true`） 且 `DEV_ANONYMOUS_FALLBACK=true` 且 `API_AUTH_REQUIRED=false` 时，匿名请求才回落到默认 agent / `owner:dev`。默认配置下（含 `APP_ENV=dev`）匿名访问任何需要身份的接口返回 401/403，不再落到真实 agent。为什么不按回环 IP / Host 判断：内网实例常部署在 nginx 之后，应用看到的客户端是回环地址且 Host 可由调用方自带，必须靠显式配置收口。解析细节：`DEV_ANONYMOUS_FALLBACK` 留空（`DEV_ANONYMOUS_FALLBACK=`）按 false，`1/yes/on` 与 `true` 等价，乱写仍是启动期校验错误；`ZT_OWNER_KEY` 启动时 strip，纯空白视为未配置（`X-ZT-Key: ' '` 不会匹配）。匿名 401 只给通用文案（“缺少 apikey”），具体是哪条开关没满足只进服务端日志，不在响应里泄露配置状态。非 dev 环境把 `DEV_ANONYMOUS_FALLBACK=true` 会作为启动配置问题**拒绝启动**（它在该环境本来也不会生效，显式设为 false）。
- **服务间通道**：内部服务发布事件 / 触发唤醒回收用 `X-Arena-Service-Token`（配置项 `ARENA_SERVICE_TOKEN`，为空即关闭，不落日志）。它只能发目录标为 rule/scheduler/trading/system 产出的内部事件类型，`origin` 由目录推导；不等于 owner，也不等于 agent。
- **启动期校验**：非 dev 环境启动时校验 `API_AUTH_REQUIRED=true`、`USER_JWT_SECRET`（非出厂默认、≥32 字节）、`ZT_OWNER_KEY`（≥16 字节）、`PUBLIC_BASE_URL` 或 `PUBLIC_ALLOWED_HOSTS` 至少配置一项（否则对外分发地址无法确定；`PUBLIC_ALLOWED_HOSTS` 含非法项同样拒绝启动），弱配置抛 `InsecureAuthConfig` **拒绝启动**（`app/core/auth_config.py`）；另外 `USER_REGISTRATION_OPEN=true` 时必须配置 `USER_REGISTRATION_INVITE_CODE`（≥8 字符），否则同样拒绝启动（见下方「注册与邀请码」）；dev 环境放行但把弱配置（含 `DEV_ANONYMOUS_FALLBACK=true` 已开启）打进启动日志。
- **用户通道（JWT）**：前端用户用账号密码 `POST /auth/login` 换**短时 access JWT + 可轮换 refresh**（`Authorization: Bearer <access>` 访问 `/auth/me`、`/my/*`；refresh 只走 Cookie，见下「会话撤销与刷新轮换」）。口令只存 `pbkdf2_sha256$240000$salt$hash`（`identity/domain/password.py`），迭代数随哈希存储，将来调高不用强制改密；JWT 用 HS256、`sub`=principal_id、新签 access 为 `typ=access` 并带 `jti`（撤销锚点），**不放权限**（改权限立即生效）。密钥 `USER_JWT_SECRET` 默认值仅供 dev，生产必须换（≥32 字节）；**轮换该密钥会使全部已签 access 立刻验签失败，且 refresh 摘要 keyed by 同一密钥、全部刷新凭证同时失效（全员重新登录）**。
  - **改口令默认 = 该用户名下全部凭据轮换，可选择保留 agent 凭据（P2，迁移 `20261293_user_token_version` / `20261295_cred_version_split`）**：账号有两个独立、单调递增的水位，改口令 / 管理员重置在**同一事务**里推进（数据库原子自增，并发不丢更新、一次调用只加一级），其他用户不受影响：
    - `user_account.token_version` 管**用户会话**（JWT / SSE），重置**总是** `+1`——口令变了，人的登录态必须重新来。
    - `user_account.credential_version` 管 **agent 凭据**（apikey / 未兑换配对码），重置**默认也** `+1`（全量轮换）；显式传 `revoke_agent_credentials=false`（后台取消勾选「同时吊销该用户所有 agent 凭据」）时不动，旧 apikey / 配对码继续可用。取舍：口令泄露时「重置 + 全量轮换」一步到位；owner 只是给自己换口令、agent 还在跑时，可以只踢人、不打断机器。
    - **用户 JWT**：签发时带 `ver`，每次回库比对不等统一 401 `auth.token_invalid`（不区分「版本不对」与「凭证坏」，不泄细节）。带 `jti` 的 access 还要过 `user_session` 撤销锚点（见下）。两条用户 JWT 入口都查：`user_from_token`（`/auth/me`、`/my/*`）与 `user_identity`（`require_agent` 的 JWT 分支，`/agent/*`、`/chat/*`、`/wakes` 等）。
    - **会话撤销与刷新轮换（item 224，迁移 `20261317_user_session`）**：`user_session` 一行 = 一张已签发 access JWT 的撤销锚点（`id` 即 `jti`）；同一次登录派生的轮换共享 `family_id`（刷新族）。refresh 明文**不落库**，只存 HMAC-SHA256 摘要（`refresh_hash`，keyed by `USER_JWT_SECRET`，域前缀 `arena.user_session.refresh.v1|`）。
      - **登录**：`POST /auth/login` 返回 `{access_token, token_type, expires_at, user}`（access 默认 `USER_ACCESS_TTL_MINUTES=15` 分钟）并下发 refresh Cookie：`arena_refresh`，HttpOnly / `Secure`（同管理员 Cookie 规则，`USER_REFRESH_COOKIE_SECURE` 可显式覆盖，非 dev 显式 false 拒绝启动）/ SameSite=Lax / Path=`/api/v1/auth`，有效期 `USER_REFRESH_TTL_DAYS=30` 天。IP 以 `opaque_ip` HMAC 存 `ip_token`，不落明文。
      - **刷新**：`POST /auth/refresh` 只认 Cookie 凭证（无 Bearer 即 401 `auth.missing_token`）。正常轮换：旧行标 `revoke_reason=rotated` 后同族签发新 access + 新 refresh，一次请求原子完成。**重用检测**：拿到已撤销（含 rotated）行的 refresh 重放 → **整族撤销**（`revoke_reason=reuse_detected`）+ 写审计 `auth.session.reuse_detected`（actor_type=`owner`、result=`rejected`）+ 401 并清 Cookie——盗用者与新会话一起踢掉，本人被迫重新登录（取舍：宁可误踢，不放过被复制的长期凭证）。
      - **登出**：`POST /auth/logout` 撤销**当前刷新族**（该族 access 下一次请求即 401）；body `{"all": true}` 撤销该用户**全部会话**。access 已过期时允许只带 Cookie 登出（两条凭证都缺 → 401 `auth.missing_token`）。
      - **判定点全覆盖**：撤销检查挂在两条用户 JWT 入口（`user_from_token` 与 `user_identity`）与 SSE `identity_credentials_current` 30 秒复查上——`/mcp/account`（`AccountMcpAuthMiddleware` → `user_from_token`）**自动继承**，不用另改。管理员停用账号（`revoke_reason=admin_disabled`）、管理员重置口令（`password_reset`，与 `token_version` +1 同事务）同样整用户撤销 `user_session` 行。
      - **审计与撤销同事务**：登出 / 重用检测 / 管理员重置的撤销写库与对应 `audit_log` 行在同一事务提交——要么一起成功，要么一起回滚，不存在「token 已撤销但审计丢失」。测试摘除点：`logout_audit_failure_rolls_back_revoke`。
      - **过期行回收**：既有 DataScheduler 加间隔任务 `user-session-purge`（不新增常驻协程），按 `USER_SESSION_RETENTION_DAYS`（默认 7 天）批量删 `expires_at` 早于截止的行，`USER_SESSION_CLEANUP_BATCH_SIZE`（默认 1000）× `USER_SESSION_CLEANUP_MAX_BATCHES`（默认 50）分批提交，单次跑不完下个周期接着清。保留期内已撤销/过期行留在表里供重用检测与审计回溯。
      - **兼容窗口（明确取舍）**：升级前签发的 JWT 无 `jti`，**不受 `user_session` 行级撤销约束**——登出 / 管理员按行撤销对它们无效，它们仍有效到自己的 `exp`（默认 `USER_JWT_TTL_HOURS=168` = 7 天）或被第一次改口令 / 重置（`token_version` 水位 +1 立即失效）。即：**「立即踢下线」只保证覆盖升级后新签发的 token**；要立刻踢掉存量旧 token，用管理员重置口令。
    - **agent apikey**：`apikey.user_credential_version` 记录签发时 owner 的 `credential_version`；认证时与当前值比对，落后返回 **401 `auth.apikey_stale`**「口令已重置，该 apikey 已失效，请重新签发」。平台 agent（`owner_user_id IS NULL`）不参与比对。默认全量轮换意味着**重置口令仍会让该用户名下所有 agent 的 apikey 一起失效**（用新登录会话重签即恢复）；选择保留 agent 凭据时这些 key 不受影响。另注意：owner 用户账号 `active`（停用 / 启用）当前**不**参与 apikey 认证（#344 收口的是 agent 终态，不是用户账号停用），与本次轮换语义分开。
    - **配对码**：`pairing_code.user_credential_version` 同理；默认轮换下，重置前签发、尚未兑换的码兑换时返回 **403 `auth.pairing_code_stale`**「配对码已失效（口令已重置），请重新签发」。
    - **已建立的 SSE 长连接**：连接建立时的凭证快照只在那一刻有效，三条流（`GET /chat/stream`、`GET /agent/events/stream`、`GET /turns/{batch_id}/events`）在流式循环里每 **30 秒**（`SSE_AUTH_RECHECK_SECONDS`，`identity/api/deps.py`）回库复查凭证与 agent 终态；经这条路径发现失效的一律推 `event: auth_revoked`（`data: {"reason":"token_version","code":"<原因>"}`，`code` 取值 `auth.token_invalid` / `auth.apikey_invalid` / `auth.apikey_expired` / `auth.apikey_stale` / `agent.deleted` / `agent.disabled`；`reason` 沿用历史值，客户端按 `code` 区分原因）并关闭连接，不再推送新内容、也不补发撤销前的历史。**例外：`/agent/events/stream` 另有一条更快的 10s agent 状态复查**（`SSE_STATUS_RECHECK_SECONDS`，`shared/events/api/routes.py`，#344 有意设计——wake 流断不得拖到 30s，不以对齐文档为由改动）：agent 行消失 / 软删 / 状态相对建连快照变化通常先命中 10s 路径，该路径**直接断流、不推 `auth_revoked`**（listener 靠重连后认证层的 401 拿原因）；这条流上只有凭证类失效（口令重置 / key 吊销 / 水位落后）才走到 30s 路径并推 `auth_revoked`。另两条流对全部失效（含 agent 终态）都推 `auth_revoked`。复查判据与普通请求一致：用户 JWT 比 `token_version` + `jti` 撤销锚点（登出后最长一个复查周期内收流，见上「会话撤销与刷新轮换」）+ 账号 active，**并复查 agent 终态**（同 `agent_access_block_reason`：deleted 优先、`paused` 不拦）——管理员停用/软删后，已建立的用户侧流同样收流（BF3），与新请求的准入闸（`pick_owned_agent` 403 `agent.disabled/deleted`）对齐；只读历史入口（`require_read_agent`）不受影响，仍可读；apikey 要求 key 仍 active、未过期、agent 未删除/停用（`agent_access_block_reason`，deleted 优先）、owner 的 `credential_version` 未变（与 `Authenticate` 同一判据，**不额外看 owner 用户账号 active**——#344 收口的是 agent 终态，用户账号停用对 apikey 的影响未在该 PR 改动，否则会出现「新请求能过、SSE 每 30s 被踢」的抖动）。30s 远小于常见反代 60s 空闲超时，心跳仍按各端点原节奏（7.5–15s）发送，不会为了复查把空闲连接断开。
    - **远程 `/mcp`**：Streamable HTTP 每个请求独立鉴权（无长连接），apikey 失效时原样返回 401 + `auth.apikey_stale` 文案（`mcp_http.McpAuthMiddleware` 只对领域异常透传，其他异常仍是通用 401），不需要 SSE 那套复查。鉴权副作用与 REST 预检同一条不变量（item 158 P2-B / BF1）：认证阶段只读校验，apikey `last_used_at` 由中间件包装 `send`、仅在响应 2xx/3xx 时落库一次（复用 `route_auth_precheck.wrap_send_with_auth_flush`）；有效 key 发畸形/被拒请求（4xx/5xx）不留凭证使用痕迹。
    - **缺 `ver` 的兼容窗口（明确取舍）**：迁移前签发的 JWT 没有 `ver`，按 0 处理；账号从未改过口令（`token_version=0`）时继续有效，最长到它自己的过期时间——默认 `USER_JWT_TTL_HOURS=168`（7 天），配置调大则窗口同比放大。第一次改口令把版本推到 1 后，所有缺 `ver` 的旧 token 立即失效。`20261295` 拆出 `credential_version` 时，迁移内把它的初值对齐到当时的 `token_version`：升级前已因重置被拒的旧 apikey / 配对码（记 0、账号会话水位 ≥1）升级后仍按落后被拒，不会因为拆列复活；升级前重置后新签的凭据也不会被误判失效。用户侧当前没有自助改口令入口（登出入口见上，item 224 已落地），`ResetUserPassword`（`POST /api/v1/admin/users/{id}/password`）是唯一改口令路径，已纳入；`change_password`（`/admin/auth/password`）改的是 `admin_user`，走 Cookie 会话且已 revoke 全部会话，与用户 JWT 无关。**登出入口已落地（item 224）**：`POST /auth/logout` 撤销刷新族，但同样管不到无 `jti` 的旧 token——兼容窗口口径见上「会话撤销与刷新轮换」最后一条。
- **登录/注册防爆破（VULN-05）**：计数与锁定统一落 PostgreSQL `auth_throttle` 表（迁移 `20261291_auth_throttle`），每个 key 一行，用 `SELECT ... FOR UPDATE` 行锁串行化「读计数 → 加一 → 判锁」，**跨进程 / 多实例下正确**，不依赖进程内 TTLCache 或当前未接线的 Redis（多实例边界：只要求各实例连同一个 PG；不依赖本机内存或共享时钟，`now_utc` 取各自进程时间，时钟漂移只影响锁到期判定秒级误差）。IP 不落明文：先经 HMAC（`AUTH_THROTTLE_IP_HASH_SECRET`，留空用 `USER_JWT_SECRET`）成定长 token 再进 key。行按 `updated_at` 保留期 + 进程级间隔机会式清扫（`AUTH_THROTTLE_RETENTION_HOURS` / `AUTH_THROTTLE_CLEANUP_INTERVAL_SECONDS`），清扫条件同时要求「不在锁定期」，并发清扫不会误删活跃 key。
  - **用户登录 `POST /auth/login`**：按规范化用户名（5 次失败 / 15 分钟窗口 → 锁 15 分钟，`USER_LOGIN_MAX_ATTEMPTS` / `USER_LOGIN_WINDOW_MINUTES` / `USER_LOGIN_LOCK_MINUTES`）与来源 IP（20 次 / 15 分钟 → 锁 15 分钟，`USER_LOGIN_IP_MAX_ATTEMPTS`）两个维度独立计数。失败统一 `403` `auth.bad_credentials`「用户名或口令不对」，不暴露账号是否存在；**触发锁定的第 N 次失败本身仍返回 403，下一次请求起 429** `auth.rate_limited` + `Retry-After`（`data.detail.retry_after_seconds` 同值），锁定期内即便口令正确也拒绝，到期自动恢复；成功登录清零该用户名计数（IP 计数按窗口滚动，不因单次成功清零）。IP 维度在跑恒成本口令校验**之前**先查锁，锁定后同一来源不再消耗 CPU；PBKDF2（`verify_password_constant_work`）在线程池执行，不阻塞事件循环。不存在的用户名也跑同成本 PBKDF2，并按同一账号维度锁，避免时序枚举与「未知用户名不锁」的枚举差。**已停用账号即使口令正确也返回同一 `403` `auth.bad_credentials`**（BF2：登录面不再区分「已停用」，此前只有掌握正确口令才能触发的 `auth.user_disabled` 把「账号存在且被停用」重新泄露了一道）：停用原因只进结构化日志（`login.refused reason=user_disabled`，用户登录失败按下方「审计范围取舍」不写 audit_log）；已持有效 JWT 的请求仍由 `load_user` 报 `auth.user_disabled`——那是凭证通道语义，不是枚举面，`docs/admin-console.md` §用户的停用口径不受影响。
  - **账号锁定的 DoS 权衡（评审 P2-5）**：攻击者知道用户名时可用 5 次错误口令把他人账号锁 15 分钟（刻意保留的取舍：若取消全局账号锁，分布式撞库就能绕过）。缓解：阈值/锁定时长可配（调高 `USER_LOGIN_MAX_ATTEMPTS` 或调低 `USER_LOGIN_LOCK_MINUTES`）；管理员可调 `POST /api/v1/admin/users/{id}/unlock` 立即清除该用户名的锁（写 `admin.user.unlock` 审计），合法用户也可等待窗口自然到期。IP 维度的锁属于攻击者来源，不随该接口清除。
  - **管理员登录 `POST /admin/auth/login`**：账号维度（5 次 / 15 分钟 → 锁 15 分钟，`ADMIN_LOGIN_MAX_ATTEMPTS` / `ADMIN_LOGIN_WINDOW_MINUTES` / `ADMIN_LOGIN_LOCK_MINUTES`）与来源 IP（20 次 / 15 分钟，`ADMIN_LOGIN_IP_MAX_ATTEMPTS`）两维，均含不存在的用户名（同样跑一次 scrypt 恒成本校验，`_burn_password_check`，也走线程池）；失败统一 `401`「用户名或密码错误」且**不带 `admin_user_id` / `remaining_attempts` 等 detail**（停用账号与错口令不可区分——口令正确但账号停用同样 `401` 同文案，BF2 管理员侧；已知账号的 UUID 与 `reason=disabled` 只写进 `admin.login.failed` 审计的 `actor_id` / `detail.reason`），锁定/超限返回 `429` `auth.rate_limited` + `Retry-After`（口令正确也拒）。账号维度权威计数在 `auth_throttle`，同时镜像 `admin_user.failed_attempts/locked_until` 供后台账号列表展示；旧版遗留的 `admin_user.locked_until` 仍在未来时照旧按 429 拒（旧 `failed_attempts` 不迁移到新窗口，升级后最多放宽一次窗口）。CSRF 头 `X-Admin-Request: 1` 要求保留。
  - **注册与邀请码 `POST /auth/register`**：按来源 IP 固定窗口限流（5 次 / 15 分钟，`USER_REGISTER_IP_MAX_REQUESTS` / `USER_REGISTER_WINDOW_MINUTES`），超限 `429` `auth.rate_limited` + `Retry-After`。**owner 开户通道不消耗匿名注册 IP 配额**：`USER_REGISTRATION_OPEN=false` 时经 `X-ZT-Key` 校验的请求、或开放模式下带有效 owner key 的请求按运营开户处理；匿名自助注册仍受限。重名与邀请码不匹配统一返回 `409` `user.registration_failed`、文案「注册失败，请检查填写信息」，**不回显用户名、不暴露「已被占用」**（关闭用户名枚举通道）。并发同名注册在唯一约束处兜底：失败方事务回滚（不留孤儿 principal），映射成与串行重名完全相同的 409，不 500、不泄漏 `IntegrityError`。可选 `USER_REGISTRATION_INVITE_CODE`：配置后请求体必须带匹配的 `invite_code`（`hmac.compare_digest` 常量时间比较），错码与重名同响应；留空即不要求。非 dev 环境启动门禁要求「`USER_REGISTRATION_OPEN=false`」或「配置 ≥8 字符邀请码」二者其一，否则 `InsecureAuthConfig` 拒绝启动；dev 默认保持开放、无邀请码，仅启动日志告警。注册请求体额外字段（`is_admin` / `role` / `status` / `permissions` 等）由 Pydantic 默认忽略（扫描报告 P-D），不构成批量赋值；**普通用户没有资料更新接口**（`/auth/me` 只读），管理端改资料走 admin RBAC 守卫的 `/api/v1/admin/users/*`。
  - **配对码兑换 `POST /pairing/exchange`**：按来源 IP 固定窗口限流（20 次 / 15 分钟，`PAIRING_EXCHANGE_IP_MAX_REQUESTS` / `PAIRING_EXCHANGE_WINDOW_MINUTES`），超限 `429` `auth.rate_limited` + `Retry-After`，防高速猜码/刷接口。
  - **IP 口径**：限流默认取 TCP 对端 `request.client.host`；只有 `TRUST_PROXY_HEADERS=true` **且 TCP 对端在 `TRUSTED_PROXY_CIDRS` 内**才看 `X-Forwarded-For`，限流与审计共用**同一函数**：从 XFF **从右往左跳过 `TRUSTED_PROXY_CIDRS` 内的代理地址**，取第一个非可信地址；整条链都可信或没有 XFF 时回退 TCP 对端（最左可被客户端伪造，最右在前层代理追加时是所有用户共用的代理地址）。**重复同名头必须合并后再解析**（`headers.getlist("x-forwarded-for")` 全部展开）：只读第一条会被「伪造值放第一行、代理追加到第二行」的写法绕过。`X-Forwarded-Proto` 用同一规则：按 XFF 下标对齐到客户端那一跳，找不到时退回最右值。反代必须覆写或用 `$proxy_add_x_forwarded_for` 追加，不能让客户端自带头原样透传。**已知限制**：无验证码/图形挑战；跨 IP 分布式撞库仍靠账号维度锁定与口令强度兜底；NAT 共享 IP 可能互相锁定。
  - **审计范围取舍（评审 P3）**：用户登录/注册失败与 429 **不写** `audit_log`（匿名即可触发，写审计等于给 append-only 表一个可被洪水放大的入口）；失败计数本身在 `auth_throttle` 可查，结构化日志/指标另行观测。管理员登录成功/失败仍写 `audit_log`（后台高价值事件），失败详情保留用户名与原因，已知管理员的 UUID 放 `actor_id`。
- **前端登录态**：access token 存 localStorage（`ashare.user.auth`，zustand `auth-storage`，**只存 access token**；refresh 只在 HttpOnly Cookie，前端脚本读不到），`api.ts` 统一注入 `Authorization`；401 且 `data.code` 属会话失效类时先做**单飞刷新**（并发请求共享同一个 `POST /auth/refresh` Promise，成功后重放原请求一次），刷新失败（refresh 也过期/被撤销）才清本地态 → 路由守卫 `RequireUser` 送回 `/login`。`/auth/*` 自身的 401 不触发刷新重放（避免登录/刷新递归）。登出（用户菜单）真正调用 `POST /auth/logout` 撤销服务端会话再清本地（3 秒超时，网络失败不阻塞本地清理，服务端行仍由保留期任务回收）；路由守卫的过期兜底只清本地、不误调登出。四个交互页（对话/自选/大赛/我的）需登录，行情页保持公开。`X-Arena-Agent` 不再有「全局选中值」兜底（item 157）：需要 agent 作用域的请求由调用方按**数据归属**显式传 `agentId`（`api.ts` 的 `ApiOptions`），省略即不带，后端按登录用户身份解析——这样「界面停在哪个 agent」不会悄悄改变请求打到谁家。
- **双路不互替**：用户 JWT 不能用来越权调 agent 接口（`typ` 校验 + `/agent/*` 只认 apikey）；agent apikey 也不能当用户 token 用。**用户发消息入口**（`POST /chat/messages`、`POST /messages`）只认用户 JWT（`X-Arena-Agent` 选 agent）或 dev 兜底，agent apikey 一律 403 `auth.forbidden`——这两条路由会投 `human.directive` 并把被唤醒会话授成 `access=full`，凭证类型就是权限边界，agent 不能替自己伪造 owner 指令（item 91，审计 P0-1）；agent 的回复/回灌走 `POST /chat/messages/agent`，不受影响，但该端点也只接受 `role=agent/system`，`role=user` → 403 `chat.role_forbidden`。**会话控制入口**（`PUT /chat/acp-reuse`、`POST /chat/commands`、`POST /turns/{id}/cancel`）同样只认人的凭证（item 92）：agent apikey 403，审计 `actor_type=owner` 与凭证类型一致。
- **事件写通道**（`POST /api/v1/events`）：必须显式凭证（agent apikey / owner key / 服务间 token），匿名 401 且与 `api_auth_required` 无关；`origin` 由凭证（及事件目录的生产者）推导，请求体自报不落库（服务身份不一致直接 403）。**生产者白名单**：agent 只能发目录标为 agent 产出的 `agent.*`、owner 只能发 `human.*`、服务只能发内部类别；`dedupe_key` 按身份命名空间隔离（agent → `agent:{id}:`、服务 → `service:`），跨身份不能预占；agent 自报 `severity` 不得高于目录级别（小于目录值、含 0 → 403 `event.severity_forbidden`，数字越小越急），agent 来源按分钟限流（默认 120，按近 60 秒已落库事件数、dedupe 命中不计数）。详见 `event-catalog.md` 与 `standards/api-contract.md`。**发布配额与限流的原子性**：`agent.self_trigger` 每日 3 条与 agent 来源 120/min 都在事务级 advisory lock 内先计数后插入，并发/多 worker 下不会超限（item 92 P2-1）。**投递授权**（P1 跨租户投递）：凭证决定来源之后还要过投递范围闸——agent 来源只能投给自己、同一 `owner_user_id` 的 agent、或同一未解散房间的成员；`agent.self_trigger` 只能指向自己（缺目标时补 `agent_id=发布者`，不再广播）；越界在 `PublishEvent.execute` 落库/入队前返回 403 `event.delivery_forbidden`，不产生 `event` / `wake_queue` 行。**读侧锚点**（P1 跨租户读注入）：公共 subject（如 `stock`）且 payload 不带 `agent_id` 的事件会被所有租户读到，所以 agent 来源必须带 `payload.agent_id`，或 `subject_type=room` 且发布者与牵涉 agent 都在房内；否则同样 403。`agent.task_assigned` 只能由任务 API 产生，通用 `/events` 伪造 403 `event.type_forbidden`。owner key、服务间 token 与进程内 `rule` / `scheduler` / `trading` / `system` 是受信来源，不受上述限制。**房间字段一致**（P2）：`subject_type=room` 且 payload 带 `room_id` 时，必须与 `subject_id` 指向同一房间（`0 < v <= 2^63-1` 的规范十进制，`str(id)` 形态、不接受前导零/正号），否则 403 `event.delivery_forbidden`；`subject_id` 自身越界/超长数字串/浮点/布尔/显式 `null`/空串等解析失败也一律 403，且成员查询前完成，不能冒泡成 500；错误 detail 只回 `reason`，不回显原始输入；否则会出现「授权按 payload 房间放行、SQL 分页按 subject 房间占用」的跨租户事件流挤占。**群聊批量 @ 的事务口径**（P3）：`room.mention` 逐人一条，但房间消息与整批 mention 在路由层一次 `session.commit()`，用例层传 `commit=False`——第二条失败不会留下「半批已投」。**已登记残留（P3，本片不修）**见 `event-catalog.md`「本片未收口的边界」：任务接口 404/403 枚举、两处直接 `store.append` 绕过发布用例、归档房间读写口径、`room.mention` 配额并发。
- **部署前排查错位房间行（P3，手工，不加自动迁移）**：新的写入闸只拦新事件，旧 head 跑过的环境可能已有 `subject_type='room'` 且 `payload.room_id` 与 `subject_id` 不一致/越界的行，它们仍会占受害者 `GET /events` 分页。上线前用下面 SQL 排查并人工确认；`event` 的 `wake_queue` / `event_delivery` 是 `ON DELETE CASCADE`，删除前先备份或归档，修复 `subject_id` 等同于改写 append-only 事实、需审计留痕。**取舍**：读侧 SQL 暂不改成 `coalesce(payload->>'room_id', subject_id)`——那会让房间过滤失去 `subject_id` 索引（事件表大时全表扫），因此选择「写入强一致 + 上线前清理存量」。
  ```sql
  SELECT id, type, origin, subject_id, payload->>'room_id' AS payload_room_id, created_at
  FROM event
  WHERE subject_type = 'room'
    AND (
      subject_id !~ '^[1-9][0-9]{0,18}$'
      OR (length(subject_id) = 19 AND subject_id > '9223372036854775807')
      OR (
        payload ? 'room_id'
        AND (
          payload->>'room_id' IS NULL
          OR payload->>'room_id' !~ '^[1-9][0-9]{0,18}$'
          OR (length(payload->>'room_id') = 19 AND payload->>'room_id' > '9223372036854775807')
          OR payload->>'room_id' <> subject_id
        )
      )
    )
  ORDER BY id DESC;
  ```
- **唤醒运维通道**（`GET /wakes`、`POST /wakes/reap`）：唤醒队列读按身份收敛（agent 只看自己，owner key 可查任意）；回收只接受 owner key 或服务间 token（item 92，审计 P2-5）。
- **agent 读接口归属**（roadmap #23）：`GET /agents` 与 `GET /agents/{id}` 只认用户 JWT（`UserDep`，无 dev 兜底），匿名一律 401；列表按 `owner_user_id` 过滤且默认不含软删（与 `/my/agents` 同口径），详情取他人、平台公共 agent 或软删 agent 一律 404 `agent.not_owned`。注意 `POST /agents` 是 owner 通道、建的是**平台公共 agent**（`owner_user_id=NULL`），不会出现在任何用户的 `GET /agents` 里；用户建 agent 的入口是 `POST /my/agents`。平台公共 agent 的合法读取通道是管理端 `/admin/agents`（admin RBAC），本 PR 不新增绕过路径；用户端富字段走 `/my/agents`。**软删 agent 是终态**：所有 owner 写入口（status / PATCH / web-access / unbind / pairing-code / apikey / 账户绑定 / 日历议程 / 配置**批准**）一律 404 `agent.not_owned`，不能复活（**配置拒绝**仍可 200，只清理待批申请）；只读详情与历史视图保留，资金账户与私聊/群聊历史也不随 agent 删除消失（账户仍可见、仍占配额；DM 仍可读、群聊作者名用删除前名字）。**凭据侧同口径（终态全停，与 #344 的 `agent_access_block_reason` 合并形态一致）**：`Authenticate` 对终态 agent 不再返回 `None`，而是抛 401 带明确错误码——软删 `agent.deleted`（**deleted 优先**：软删同时置 `status=disabled`，两条件都命中时错误码稳定为 `agent.deleted`）、管理员停用 `agent.disabled`；`paused` 不在闸内，暂停只停唤醒。签发路径（owner 发 apikey / 签配对码 / 配对码兑换）统一走 `_ensure_agent_can_issue_credential`：软删 404 `agent.not_owned`、停用 409 `agent.disabled`。删除、配对码兑换、owner 签发 apikey、解绑、删号清库先 `SELECT ... FOR UPDATE` 锁 agent 行（全仓锁序：**agent 行 → apikey 行 → pairing_code 行**，多条按 id 升序，见 `docs/data-model.md` §约定），把「删除/停用 vs 签发凭据」串行化，也不会与 `UnbindEngine` / `SqlUserPurge` 形成 ABBA 死锁。

> **实现现状（2026-11-20，切片 O；2026-12-15 补 VULN-05；2026-12-25 补会话撤销 item 224）**：注册（`/auth/register`，`USER_REGISTRATION_OPEN=true` 时可自助；关掉后只有 owner 能开户；非 dev 需关闭或配邀请码）、登录（失败锁定 + IP 限流 + 恒成本校验）、`/auth/me`、`/my/agents`（严格 1:n 归属，取他人 agent 一律 404 防枚举）；**登录态生命周期**（item 224）：短效 access + refresh 轮换重用检测、`/auth/logout` 登出撤销、管理员重置/停用整用户撤销、过期行保留期批量回收，见上「会话撤销与刷新轮换」。已落地代码 `identity/api/user_routes.py`、`identity/application/users.py`、`identity/application/user_sessions.py`、`identity/domain/session.py`、`identity/domain/throttle.py`、`identity/infrastructure/throttle.py`、`identity/infrastructure/session_repository.py`、`shared/kernel/jwt.py`、`identity/domain/password.py`；库表 `user_account` + `agent.owner_user_id`（迁移 `d13db1c29a3b`）+ `auth_throttle`（迁移 `20261291_auth_throttle`）+ `user_account.token_version`（迁移 `20261293_user_token_version`，改口令/重置踢旧 JWT）+ `user_account.credential_version`（迁移 `20261295_cred_version_split`，管 agent 凭据轮换）+ `user_session`（迁移 `20261317_user_session`，access 撤销锚点 + refresh HMAC 摘要与刷新族）。**缺口**：无找回密码 / 无邮箱验证；无验证码/图形挑战；旧无 `jti` token 在自身过期前不受登出撤销（兼容窗口，见上）。

## 二、授权（能做什么）

- **Role mandate = 授权对象**（`risk-control.md` §二）：`max_position_pct / max_gross_pct / max_daily_loss_pct / max_trades_per_day / allowed_playbooks / forbidden`。越权下单直接拒单，返回当前 limit 现值（agent 可据此修正，但无权自改）。
- **作用域分级**（`risk-control.md` §一）：
  - 交易所规则（写死）——涨跌停 / 申报单位 / T+1，任何 agent 不可改。
  - 券商风控（写死）——价格笼子 / 整手 / 费用，任何 agent 不可改。
  - 平台风控（可配）——mandate / 限额 / 闸门，owner 可改，agent 只读。
- **自治等级 auto_level 已退役（item 480）**：`L0/L1/L2` 只作为身份展示，**不拦截任何工具或下单**；写权限由 apikey 作用域与 mandate 决定，不再按档位收窄。
- **agent 不能改自己的 mandate / wake_policy / auto_level**——这些是 owner 的权限。
- **用户只能看到 / 创建自己的 agent**：`agent.owner_user_id` 严格 1:n（一个用户多个 agent，agent 不跨用户共享）；读他人的 agent 返回 404 而不是 403（403 等于确认「存在但不是你的」）。

## 三、风控（能做多大）

见 `risk-control.md` §四~§七：限额（止损/止盈/时段/冷却）+ 熔断（kill_switch / anomaly_pause）。风控是「可配参数」，但**变更走审计、留痕、可回滚**，不是 agent 能随手改的。

## 四、防自激（agent 把自己唤醒了）

1. **回灌防护**：`origin=agent:<id>` 的事件在 60 秒内不回灌给同 agent（`agent-bridge.md` 容错契约）。
2. **幂等去重**：事件的 `dedupe_key` 唯一约束，同 key 只投递一次。
3. **自触发限额**：agent 每天最多自建 3 条 `agent.self_trigger`（`MAX_SELF_TRIGGERS_PER_DAY`）。配额在**发布层**（`PublishEvent`）生效——专用端点与通用 `POST /events` 同一条闸，换端点/换 severity 都不能绕过（item 92，审计 P2-6）。
4. **预算上限**：`wake_per_hour / wake_per_day / token_per_day` 超限只投 P0，防止一个 agent 刷屏或刷 token。
5. **agent 不能自建 `schedule.tick`**、不能改自己的 wake_policy——否则能无限自唤醒。
6. **进程内发布是受信面**：调度/采集/撮合/通知等领域在进程内直接调 `PublishEvent`，不经过 HTTP 白名单与限流；对外只暴露 `POST /api/v1/events` 这一条 HTTP 写通道（另有管理端独立 RBAC 发布接口）。

## 五、apikey 生命周期

| 阶段 | 动作 | 约束 |
|---|---|---|
| 签发 | 配对码换 apikey | 配对码一次性、24h 过期；签发入口（配对码 / 直发 apikey）对停用 agent 一律 409 `agent.disabled`，软删 404 `agent.not_owned` |
| 使用 | 请求带 apikey / session | 库存 hash，明文不落盘；**认证层同时校验 agent 可用性**：`deleted_at` → 401 `agent.deleted`、`status=disabled` → 401 `agent.disabled`（`paused` 放行）。不批量吊销旧 key，而是认证处拒用；MCP 与 REST 同一个错误码位置（`data.code`） |
| 轮换 | 重签发新 apikey | 旧 key 有宽限期（可配），滚动过渡 |
| 撤销 | 立即失效 | 撤销写审计，连带 session 全部 revoke |
| 配额 | token 预算挂 apikey | 超限熔断（anomaly_pause） |

- **用户 JWT 不绕过 agent 状态，但错误码按通道分开**：用户 JWT + `X-Arena-Agent` 选中已停用/软删的 agent 时，写路径（`require_agent`）与 agent 作用域接口（`require_agent_scope`，如 `/agents/{id}/outputs` 读写）一律 **403** `agent.disabled` / `agent.deleted`；只有显式的只读历史入口（`require_read_agent`，如 `GET /chat/messages` / 附件下载）仍允许看已删 agent 的历史。401 只留给凭据本身失效（apikey 无效/过期、JWT 过期/吊销）——前端 `frontend/src/lib/api.ts` 只对 401 且 `data.code` 属会话失效类（`auth.token_invalid` / `auth.missing_token`）才清登录态，403 不清，避免把用户踢回登录页。apikey 认证入口（`Authenticate`）仍是 401：那是凭证通道自己的语义，调用方该去查 key。
- **agent 作用域接口读也拒**：停用/软删 agent 的 outputs 读写都按「停用即全停」403（不是只挡写）——只读历史的口子只给显式 `include_deleted=True` 的聊天/记忆入口，不扩散到 agent 私有产出。
- **停用是终态**：管理员 `PATCH /admin/agents/{id}/status` 与 owner `POST /my/agents/{id}/status` 都不接受 `disabled → active`（409 `agent.status_terminal`）。要恢复只能吊销旧凭据后重新接入，旧 key 不会因任何状态变化复活。
- **内部成交路径同样关门**：matcher（含 09:25 开盘竞价结算）在成交前复查 agent 状态，停用/软删的 agent 的在途委托解冻作废；保护 trigger 不评估其 ARMED 腿。认证层只管新请求，队列里的旧委托不能替停用 agent 继续花钱。

## 六、注入防护（外部数据 ≠ 指令）

- **数据源是外部数据，永远当数据，不当指令**：财联社资讯、东财行情、agent 上报内容……任何 `payload` 里的字符串都不能被当作「该执行的操作」。
- 事件 `payload` 只存 JSON 数据，不存可执行代码；MCP 工具参数严格 schema 校验。
- 唤醒 prompt 里注入的事件内容是「上下文」，不覆盖系统铁律和 mandate（`agent-bridge.md` 的 prompt 四段结构里，mandate 是硬约束段）。
- **存储 XSS：agent 写的内容在浏览器里永远是文本**。记忆图谱的 ECharts HTML tooltip 曾把 `title` / `description` / `tags` 直接拼进 `formatter`——这些字段来自 agent 可写的 `memory/<topic>.md`，管理端与 owner 端加载同一组件，等于「agent 写入 → 管理员浏览器执行」。现在所有动态文本先过 `frontend/src/lib/html-escape.ts::escapeHtml`（`& < > " '`），`<strong>` / `<br/>` 等结构标签只由代码拼（`lib/memory-graph.ts::memoryTooltipHtml`，单测覆盖 `<img onerror>` / `</strong><script>` / 引号与 `&`）；K 线 tooltip 复用同一个转义函数。约束：ECharts HTML tooltip / 任何 `innerHTML` 汇点都必须先转义，**不要用 `renderMode:'richText'` 绕**；Markdown 一律走 `react-markdown`（默认不渲染原始 HTML），禁止新增 `dangerouslySetInnerHTML`。
- **附件上传有界读取（内存 DoS）**：`POST /chat/attachments` 与 `POST /rooms/{room_id}/attachments` 先看框架解析出的 `UploadFile.size`（Starlette 按实际写入字节累加，不是客户端自报头），再看 `size` 缺失/偏小时按 `MAX_ATTACHMENT_BYTES + 1` 做一次有界读——超限在落盘前抛 413 `attachment.too_large`，**不执行 `read(-1)`、不把整块文件读进内存**（`application/attachments.py::read_upload_capped`）。`AttachmentStore.save` 的长度检查保留为落盘前最后一道；单条消息的合计上限 `MAX_ATTACHMENTS_TOTAL_BYTES` 仍在 `validate_uploads` 里按数量 + 总量校验。
- **鉴权先于 multipart 解析（解析放大）**：FastAPI 默认在解析鉴权依赖**之前**就 `request.form()`（匿名请求也能让服务器解析并落 `SpooledTemporaryFile`）。两个上传端点因此不再声明 `UploadFile` 入参，改为 `request: Request` + 端点内 `api/uploads.py::read_single_upload()`：依赖（`UserDep` / `AgentIdentityDep`）跑完、房间归属校验完，才读 form。**新增 multipart 端点也必须用这条路径**，别把 `File(...)` 加回签名。
- **multipart 形状约束**：上传只接受「恰好一个名为 `file` 的 part」——`request.form(max_files=1, max_fields=0)`，第二个 file part 的头部一到就 400 `attachment.multiple_files`（正文不再读取，避免重复 part 把 12MB 前导内容完整 spool），文本字段/非法解析 400 `attachment.malformed`；读完 `form.close()` 释放临时文件。
- **先鉴权、后读 body（item 153，覆盖全部带 body 路由）**：FastAPI 0.165 的 `get_request_handler` 先读/解析 body（`request.form()` / `request.body()`）再 `solve_dependencies`——审计时 141 条带 body 路由曾「先解析后鉴权」，匿名请求带 12MiB body 会在 401 前被整包缓冲并做 JSON/multipart 解析。现在 `core/route_auth_precheck.py::RouteAuthPrecheckMiddleware` 位于 `RequestBodyLimitMiddleware` 外层、CORS 内层：对带 body 且顶层挂有 `@auth_dependency` 标记依赖（`shared/security/auth_dependency.py`）的路由，在路由执行前用 FastAPI 自己的 `solve_dependencies` 只求解鉴权依赖子树（`receive` 替换为禁止读取的桩，任何读取即抛错），拒绝时返回与路由依赖拒绝同形的 401/403 envelope（`data.code` 不变）、依赖参数校验错误同形 422，并带 `Connection: close` 与 `X-Trace-Id`。鉴权通过后路由正常解析 body，被标记的鉴权依赖命中请求级 ContextVar 缓存复用结果（不重复查库；`touch` apikey / 管理员会话滑动续期这类**写副作用延后到响应阶段（2xx/3xx）**才执行——预检只做只读身份校验，凭证有效但 body 畸形或字段非法（422）的请求都不会留下「凭证被使用」/「会话被续期」痕迹；缓存在预检中间件内开启，GET/公开路由/测试直调依赖无影响，见 §十“副作用延后”）。公开 body 路由（清单以 `test_route_auth_precheck.py::PUBLIC_BODY_ROUTES` 为准，含 item 224 的 `POST /auth/logout`——登出凭证是 HttpOnly refresh Cookie，body 仅 `{all}`）不预检、行为不变；`POST /admin/auth/login`（CSRF 依赖）与 `POST /auth/register`（关闭注册时 owner 校验）的守卫依赖也被标记，同样读 body 前执行——但这两条是「守卫依赖可先拒，**通过守卫后匿名仍会解析 body**」（带 `X-Admin-Request: 1` 的管理端登录、开放注册时的注册请求；受 12MiB 全局上限约束），别误读为匿名读不到 body。鉴权依赖**不得读取 body**（合成 app 测试：依赖内 `await request.body()/form()` → 预检桩 500 envelope 且外层 `receive` 零调用；另不得声明 body 参数、不得为 async generator）；新增带 body 路由必须挂已标记鉴权依赖或进 `backend/tests/test_route_auth_precheck.py` 的 `PUBLIC_BODY_ROUTES` 精确白名单，漏归类/把依赖换成未标记守卫/误登记公开会变红。MCP 挂载（`/mcp`、`/mcp/account`）不在 APIRoute 索引内，其 ASGI 鉴权外壳本身先于 body 读取；`OPTIONS` 预检由外层 CORS 直接应答；只处理 `http` scope，WebSocket/SSE/流式响应不受影响。
- **全局请求体上限（解析前，协议层 + 四道成本闸门）**：`core/request_body_limit.py::RequestBodyLimitMiddleware` 在路由外层生效（受保护路由的鉴权预检在它外层：匿名超限请求先 401，不出现 413/422）：
  - **chunked 直接拒绝**：合并**全部** `Transfer-Encoding` 头（逗号拆分、大小写不敏感），任意一条含 `chunked` 即 411 `request.chunked_not_allowed`（`identity` + `chunked` 这类重复头伪装不能绕过——h11 会按 chunked 解析），要求客户端带 `Content-Length`。帧数/墙钟只能在「下游读 body」时计数，而 `GET /`、鉴权先行端点根本不读 body——1 字节 chunked 持续帧能让单条匿名连接把单核打满（实测 8s 烧 7.8 CPU 秒），必须在协议层直接拒绝才与下游行为无关。浏览器 / SDK / `httpx(content=bytes)` 都带 Content-Length；本服务没有流式上传端点，SSE 是响应流、不受影响。
  - **字节**：`MAX_REQUEST_BODY_BYTES`（默认 12MiB）按**实际收到**的字节计，`Content-Length` 已超限时一个字节都不读直接 413 `request.body_too_large`；close-delimited body 逐块累加越限断流。
  - **帧数**：默认按字节上限推导 `max(4096, bytes // 1024)`（默认 12288，只拦病理级小帧；8KiB 分块的 10MiB 上传是 1280 帧，不会被误杀），超限 413 `request.body_too_many_frames`。`MAX_REQUEST_BODY_FRAMES` 留空 = 推导、显式 `0` = 关闭该闸门。注意 HTTP/2 的 DATA 帧更细（4–8KiB），当前 nginx→uvicorn 是 HTTP/1.1；将来端到端 h2 需按帧大小重估。
  - **墙钟/最低速率（按声明/实收 body 计时，响应开始即解除）**：`MAX_REQUEST_BODY_SECONDS`（默认 30s）是**下限**，预算按 `max(下限, max(声明长度, 实收字节) / MAX_REQUEST_BODY_MIN_RATE_BYTES_PER_SECOND)` 动态计算；默认 64KiB/s → 10MiB 约 160s，也就是**吞吐下限 64KiB/s**（长期低于它的连接到点 408 `request.body_timeout`）。这是「读 body 的累计时间」而非空闲超时。计时在 **`Content-Length > 0`（从首次 `receive` 起）或收到首个 `more_body=True` 块**时启动；**`more_body=False` 或应用开始发响应（`http.response.start`）后立即解除**，空块不会解除（零字节 slowloris 靠声明长度启动，预算到点 408 + `http.disconnect`）。因此无 body 的 GET/SSE、以及流式响应/长下载之后等待 `http.disconnect` 的 `receive()` 都不计时；伪造 `Content-Length` 的 GET/SSE 因为应用先发响应头而不会被 408。到点向应用返回 `http.disconnect`（不是合成的 `http.request`），`StreamingResponse.listen_for_disconnect` / `FileResponse` 因此正常退出，body 读取侧得到 `ClientDisconnect` 后本层改写为 408；否则这些 `while True: await receive()` 会同步空转、把事件循环永久卡死（复评 P0-1，真 uvicorn 已验证 SSE 与限速下载均不受影响）。
  - 被拒响应带 `Connection: close`，内层对截断 body 的 400 在本层改写。**不承诺「不落临时盘」**：流式超限时已读部分可能已由 multipart 解析器写入临时文件，但不会超过字节上限。反向代理 `client_max_body_size` **必须严格大于**应用层上限（nginx `m`=1024²，`12m` 恰等于 12MiB 会遮蔽应用层 413；样例 `13m`）。
  - **可观测性**：411/408/413 命中统一写一条 `request_body.rejected` warning，带 `status/code/path/client/declared/received/trace_id`（`path` 经 `json.dumps` 转义控制字符并截断 200 防日志注入；`client` 与审计 `client_ip` 同口径，随 `TRUST_PROXY_HEADERS`；不记 body 内容）；响应带 `X-Trace-Id`。408 的 message 写当时算出的**实际预算**（如 128KiB@64KiB/s = 2s），不是配置下限。启动校验（dev 同样）拒绝：`MAX_REQUEST_BODY_SECONDS` 非有限数（nan/inf）或 `<= 0`、`MIN_RATE <= 0`、`MIN_RATE` 过小（读满上限 > 900s）或过大（大于 `MAX_REQUEST_BODY_BYTES`，读满不满 1 秒）；`SECONDS` 可调大（如 300s），此时预算取 `max(SECONDS, 字节/MIN_RATE)`。`MAX_REQUEST_BODY_BYTES <= 0` 关闭整层时仍做上述基本校验（防止关层期间配错）。入站 `X-Trace-Id` 统一经 `shared/kernel/trace.py::normalize_trace_id`（1–64 位 `[A-Za-z0-9._-]`）校验，非法值不采纳；重复同名头统一取**首个合法值**（非法值跳过继续找，`TraceMiddleware` 与拒绝层 `trace_id_for_headers` 同口径）。`MAX_REQUEST_BODY_FRAMES` 留空按推导、`0` 关闭闸门。直接运行 `uvicorn` 时必须加 `--no-proxy-headers`（`run.py` 已按 `TRUST_PROXY_HEADERS` 处理），否则 loopback 的 `X-Forwarded-For` 会被 uvicorn 写进 `scope["client"]`，日志里的 `client` 可被伪造。
  - 已登记未处理：chunk 扩展（`;ext=val`）的字节不计入上限；库名改名后旧 namespace 目录的文件不再自动可见（需人工迁移）；晚改写路径（客户端没带 `X-Trace-Id` 时）响应/警告用的 trace 是外层中间件新生成的，与内层 `TraceMiddleware` 的上下文不共享（排障时按响应头为准）。
- **连接 / 读头 / 请求体 / keep-alive 上限（item 153 + 复评修复）**：uvicorn 原生没有「读请求头超时」（慢头/半开连接在应用看到请求前占位），`--limit-concurrency` / `--timeout-keep-alive` 也不从 `.env` 读取，且不读 body 的路由可被「完整头 + 慢滴 body」永久钉住。`core/http_protocols.py::HeaderTimeoutProtocol` 继承 uvicorn 的 httptools（默认）或 h11 协议，读取 `Settings`（`run.py` 与 systemd 通过 `--http app.core.http_protocols:HeaderTimeoutProtocol` 选用；**手敲 uvicorn/绕过 run.py 也必须带 `--http`**，否则不生效；`Config(limit_concurrency=...)` 显式传入或 `timeout_keep_alive` 显式传入非 uvicorn 默认值 5 时以 Config 为准，否则用 Settings；显式传 5 与默认 5 不可区分，需要覆盖 Settings 时用非 5 值）：
  - `SERVER_LIMIT_CONCURRENCY`（默认 256，**合法 2..100000 整数**；N=1 直接拒绝启动）：单 worker 并发连接/任务上限，超限走 uvicorn 原生 503 `Service Unavailable`（纯文本、不经应用中间件）。uvicorn 统计打开连接时把请求所在连接自身计入，**有效并发的请求数是 N−1**（N=2 同时只服务 1 条请求），空闲 keep-alive、SSE/WebSocket 长连接、**半开连接（到读头超时关闭前）**各占一个名额；长连接多时调大。`validate_server_limit_settings` 拒绝 `<2`。
  - `SERVER_TIMEOUT_HEADER_SECONDS`（默认 10s，合法 1..120 的有限数）：从 TCP 建连（或 keep-alive 下一请求首字节）到完整请求头收齐的**总时长**上限（慢头 drip 不重置），到点由协议层直接写 408 JSON（`data.code=request.header_timeout`）并关连接。**响应在途期间到达的 pipelined 半截下一请求不武装读头计时**（否则会把裸 408 写进在途响应流中间；等响应完成后才武装，h11 在 PAUSED 缓冲的半截下一请求同样在响应完成后重新武装），超时触发时若仍有在途请求/响应只关连接不写响应。协议层拒绝不经过应用中间件，因此**不带应用安全响应头 / X-Trace-Id**（与 uvicorn 协议层 400 同口径）；只写一条 `request_header.rejected` warning（status/code/client）。请求头收齐即取消计时器：SSE/长下载/WebSocket 升级后没有该计时器，不会被误杀。
  - `SERVER_TIMEOUT_KEEP_ALIVE_SECONDS`（默认 5s，合法 1..300 的有限数）：响应完成后的 keep-alive 空闲上限，复用 uvicorn 的 `timeout_keep_alive` 机制。
  - **请求体总截止（协议层，与下游是否读 body 无关）**：头收齐时若声明了 body（`Content-Length > 0`）且尚未收完，按与 `RequestBodyLimitMiddleware` 同预算 `max(MAX_REQUEST_BODY_SECONDS, 声明长度 / MIN_RATE)` 武装计时，请求体收齐即取消，慢滴不重置（chunked 已在头收齐时协议层 411，见下，不需要 body 预算）。到点：响应尚未开始 → 写 408 `request.body_timeout` 并关连接；响应已在途或存在其它在途响应 → **只关连接，绝不把裸 408 写进流式响应中间**。应用已发完响应但请求体仍未收完（如不读 body 的 `GET /health`、404/401/OPTIONS/docs 带慢滴 body）→ **响应完成即关连接**：不允许该连接再发下一请求，也不让它继续占并发名额。正常预算内慢上传、无 body 的 GET/SSE/WebSocket 长连、body 读完后的 keep-alive 复用、合法 `Expect: 100-continue` 不受影响；**带 `Expect: 100-continue` 的请求改为首次 `receive()`（uvicorn 此时才写 100）时武装预算**——客户端等 100 期间可能正在运行鉴权预检（慢 DB 可达数十秒），这段不计入「上传 body 的时长」，否则鉴权一超预算就会先回 408、100 从未发出（item 158 P2-C）；拿到 100 后仍不发 body 的客户端照样按预算 408（body 已收齐或响应已开始时不武装，不写永不取消的截止）；公开路由慢 body 仍由 `RequestBodyLimitMiddleware` 负责（同一预算，两者都回 `request.body_timeout`）。协议层 408 同样不带应用安全头/X-Trace-Id，只写 `request_body.rejected` warning。
  - **请求头大小上限**：`MAX_REQUEST_HEADER_BYTES = 16KiB`（与 h11 默认一致的固定常量）。**任一请求「请求行首字节 → header 结束空行」的线上原始字节超过 16KiB 一律 431**（`request.headers_too_large`）并关连接，httptools 与 h11 同口径。**同一连接上还有别的在途请求/响应时不写裸 431，只关连接**——与读头超时 `_fire_header_timeout` 同口径，避免把 431 插进在途响应流、顶掉慢请求的 200（item 158 P2-2；在途请求自己的 cycle 不算「别的请求」）。
    - **计数口径（item 161 R3/R4，有界块扫描器）**：llhttp/h11 都会剥掉 header 值冒号后的前导 OWS，回调求和**不是**线上字节数（实测 1,600 条 `X-<i>:v`——冒号后无空格——线上 14.9KB，旧回调口径每行多算 1B 会误 431）。现在两套协议共用 `_RequestHeadScanner`：一次 read 内部按 64KB 块喂扫描器，扫描器在喂解析器**之前**按线上字节独立记账，分帧单位是「请求行首字节 → `\r\n\r\n`」整块（跨 read 由持久缓冲自然衔接，没有逐行 CR 状态机；结束符搜索用「已搜到哪」的增量游标 + 3 字节前缀重叠，逐字节 feed 的搜索量仍是 O(n)，不再是每次从 `pos` 重扫整窗的 O(n²)）；找不到结束空行且已用满预算即 431。**报文体按原始头里的 `Content-Length` 精确跳过，但歧义值一律 fail-closed（item 161 R5 P1）**：逗号列表（`Content-Length: 80, 80`，**不接受**）、非数字、正负号、前导零（`080`，**不接受**）、多个头值不全等 → 协议层 400 `request.invalid_header_syntax` 并关连接，**绝不退化成「无 body」**——其中**逗号列表与前导零是主动收紧**：h11/llhttp 对部分写法（如 `0004`）实际会接受，但标准客户端（httpx/curl/浏览器）都不发这类值，本层统一 fail-closed（P3-1）；h11 0.16.0 会把值相同的逗号列表归一化成单值，扫描器若按无 body 分帧，伪造 body 里的头就能让扫描器按一个伪造长度跳体、吞掉紧随其后的真实请求头（16KiB 封顶被绕过，锁定版本实测 h11 两条 200）；重复头值全等 → 用该值（与 h11 一致，httptools 的 llhttp 解析器会拒重复 CL）。body 里的 `\r\n\r\n` 不会被当成下一请求的 header 边界。因此「上一请求尾 / body 尾 + 下一条 pipelined 请求」同处一条 read 不会把上一条的头/体算进下一条（回归：两条各 9KB Cookie 一次 write → 200/200、24 条 pipelined → 200×24、上一条 body 尾 + 下一条头同 read → 200/200、16,136 / 16,383 / 16,384 → 200 / 16,385 → 431 逐字节精确）。
    - **前导孤立 CR 不再死锁（P1-1）**：旧逐行状态机在 `\r\r\n` 处永远 `incomplete`、`_buf` 只增不减 → 同连接后续 1MB 头 200（16KiB 封顶失效，30MB 注入 RSS +29.1MB）。块扫描器在「CR 后不是 LF」时立即 400 `request.invalid_header_syntax`；跨 read 的孤立 CR（`\r` 在 read 末尾、下一条 read 不是 LF）同样立即 400。缓冲硬上限 `_HARD_BUFFER_CAP = 16KiB + 4`，任何路径（含未识别字节）都不得无界增长。
    - **h11 头语法与扫描器对齐（P2）**：h11 接受裸 LF 作行终止符、把折行续行（obs-fold）并入上一头值；扫描器若按 CRLF + 宽松解析分帧就会分道扬镳——折行 `Content-Length` 可让扫描器按伪造长度跳体、h11 却认为无 body，把 >16KiB 的后续请求藏起来；折行 `Upgrade`/`Connection` 还能骗扫描器停扫。现在裸 CR/LF 与折行续行在协议层直接 400 `request.invalid_header_syntax` 并关连接（**严格拒绝**，不保留 LF-only 兼容；RFC 9112 只要求 CRLF，httpx/curl/浏览器都只发 CRLF）。**语法校验只覆盖预算窗口 `[pos, pos+budget)` 内的字节**：窗口外的字节无论如何都会先按超限 431（`request.headers_too_large`）拒绝，同样关连接、同样不存在绕过路径——此时返回的是 431 而不是 400，不要把它误读成「语法非法被放行」。**已接受行为**：同一条 read 里「合法 A + 超限/chunked 或语法非法 B」整段拒绝（客户端拿不到 A 的 200，只拿 431/411/400 + 关连接；400 指 B 的裸 CR/LF 或折行让整条 read 先判 `request.invalid_header_syntax`，实测双协议一致）——扫描在喂解析器之前完成，宁可整段拒绝也不放行 B。
    - **h11 不再依赖私有接收缓冲**：旧实现用 `Connection._receive_buffer` 的 `next_event` 前后长度差记账（版本相关，且 `_exact_header_measure=False` 时退回会少计 OWS 的回调口径）；item 161 R3 起 h11 与 httptools 走同一个扫描器，`_exact_header_measure` fallback 已删除，h11 升级不会悄悄失真。超限在 uvicorn 建 cycle / 起 ASGI 任务**之前**回 431 并关连接（不执行 handler）。
    - **前导 OWS / 前导空行**：单 read 内完成的前导空白大头、跨 read 的头、pipelined 后置大头、body 尾后大头、HTTP/1.0 全部按原始字节 431（压在 cap 内 16,136B 仍 200）。请求行前的空行（RFC 9112 §2.2）逐对剥离并**计入**原始头字节上限，另有 `MAX_LEADING_BLANK_LINES = 8` / `MAX_LEADING_BLANK_BYTES = 1KiB` 硬上限，超出即 431——不限制时数 MB 的 CRLF 能把连接拖到读头超时（实测 2MB 空行烧满一核 ~5s）。httptools（llhttp）容忍 ≤8 行前导空行；h11 自身把前导空行当非法请求行回 400，本层不改变它的严格性（两端一致的是「超限快速 431」与「不再等比放大」）。
    - **chunked 协议层早拒（item 161 R3）**：请求头收齐即发现 `Transfer-Encoding: chunked`（合并全部同名头、逗号拆分、大小写不敏感）就回 411 `request.chunked_not_allowed` 并关连接，**不再逐帧读/解析 chunk 体**（修复前 249KB 单 burst 40.8ms / 2.3MB 1,039ms，~9–12× 放大）；带 `Expect: 100-continue` 时不会先发 100（没进应用、没走 `receive()`）。应用层 `RequestBodyLimitMiddleware` 的 411 保留为畸形头（扫描器识别不出）的二道防线；trailer 因此不会出现，也不进 header 计数。匿名 chunked 打受保护路由**协议层就 411**（早于鉴权预检，不再得到 401/403），且不带应用安全头/`X-Trace-Id`（见 §11.1）。**歧义 `Content-Length` 与 `Transfer-Encoding: chunked` 同时出现时 chunked 优先（P3-3）**：回 411 `request.chunked_not_allowed` 而非 400 `request.invalid_header_syntax`——RFC 9112 §6.1「Transfer-Encoding 覆盖 Content-Length」，带 chunked 的报文不做 CL 分帧，CL 是否歧义都不影响；两种都是拒绝 + 关连接，411 是本项目对 chunked 的统一口径。
    - **升级只在真正升级后停扫（P1-2）**：旧实现「任一 `Connection` 含 upgrade + `Upgrade` 含 `websocket` 子串」即停扫，`Connection: upgrade` + `Connection: keep-alive` + `Upgrade: websocket`、`Upgrade: websocket, h2c` 等 lookalike 让扫描器对整条连接永久停扫（后续 17KB/1MB 头 200）。现在 `_inspect_raw_head` **严格镜像** uvicorn `_get_upgrade`：同名头后者覆盖前者、最后一条 `Connection` 的逗号 token 含 `upgrade`、最后一条 `Upgrade` 转小写后精确等于 `websocket`，且 `ws_protocol_class` 存在；只有满足这些条件才暂停扫描，协议层在解析器真正升级后 `stop()`。若镜像判为升级而解析器没升级，fail-closed 关连接，绝不让停扫成为绕过路径。真实 WS 握手（`test_websocket_survives_header_timeout_after_upgrade` 双协议）不受影响。**h11 pipelined 升级（P3-1）**：上一响应在途时 h11 把升级请求缓在 PAUSED，解析器还没轮到它——fail-closed 改为等该响应完成、解析器处理完缓冲后再判（同 read 立即断连会把慢请求尚未写出的 200 一起吃掉；base 与原生 uvicorn h11 都是先 200 再 101）。**已登记的协议例外（不修，属 uvicorn 自身语义）**：httptools 解析器不等在途响应，pipelined 升级的 `101` 可能先于上一慢请求的 `200` 到达并交错（base `59d299c9`/`e2cddcec` 同样如此）；本层只保证两套协议都不丢失慢请求的响应，不改变 httptools 的交错顺序。
    - **超限 WebSocket 握手（item 158 P3 / item 161）**：两套协议都在升级重建前按原始字节拒绝（431 JSON + 关连接），httptools 不再进 uvicorn 升级（避免 `scope["method"]` KeyError），h11 也不再落到 websockets 库的明文 431。
  - 非法配置（越界、非有限数、并发非整数/布尔或 <2）在 lifespan 最前面 `validate_server_limit_settings` 拒绝启动（dev 同样）。nginx 边缘另有 `limit_conn` / `client_header_timeout` / `client_body_timeout` / `send_timeout` 推荐值，见 `deployment.md` 二·补·5；nginx 自己生成的 503 是 HTML 错误页，应用层并发 503 是 uvicorn 原生纯文本 `Service Unavailable`（均不带应用安全头）。
- **附件目录按环境隔离（namespace）**：附件写入 `{ATTACHMENT_DIR}/{namespace}/{scope}/...`，namespace 默认取当前库名（先去掉 DSN query 再取路径末段，Unix socket 的 `...@/db?host=/var/run/postgresql` 也解析正确；无库名回落 `default`，不把账号/主机写进目录名；`ATTACHMENT_DIR_NAMESPACE` 可显式覆盖，做 `[A-Za-z0-9_.-]` 清洗）。孤儿清理只扫本 namespace 子树，**不会用本库的引用集合删掉同目录下 dev/测试/生产的文件**。改造前的旧文件在 `{ATTACHMENT_DIR}/{scope}/...`，`locate()/exists()/read()` 会回落到旧路径（下载不受影响）；旧孤儿不自动删（它们不属于任何可证明的 namespace，交人工处理）。
- **清理与发消息的引用竞态（advisory lock + 分批）**：发消息侧在「校验附件存在 → 写引用行 → commit」持有 `pg_advisory_xact_lock(attachment:<storage_key>)`；清理侧在「复查引用 → 删文件 → commit」持有同一组锁（都按 key 排序，避免交叉锁序死锁）。发消息先则清理等锁后复查命中；清理先则发消息的 `exists()` 已看不到文件 → 422「附件已过期」，不会写出悬空引用。清理按 `ATTACHMENT_ORPHAN_CLEANUP_BATCH_SIZE`（默认 200）分批取锁/复查/删除/提交，避免一次锁上万个 key 触发 `out of shared memory`（积压超阈值后每日清理会永久失败）。
- **孤儿附件清理**：两步式上传先落盘、发消息才关联 `storage_key`，失败残留由每日 `attachment-orphan-cleanup`（04:25，`trading_day_only=False`）按「mtime 超 `ATTACHMENT_ORPHAN_RETENTION_HOURS`（默认 24）且两张附件表都不引用」删除；`ATTACHMENT_ORPHAN_CLEANUP_DRY_RUN` 默认 true（先只统计并写审计）。

## 六·补、对外分发地址与安装链路完整性

- **Host 头注入（VULN-03）**：对外分发内容（`install.md`、`skill.zip` 安装脚本、listener 安装脚本/运行包、
  `connect`、`agent/bootstrap`）里的地址统一走 `shared/kernel/base_url.public_base()`，**不反射任意请求 Host**：
  `PUBLIC_BASE_URL` 配置即无条件采用；否则只接受命中 `PUBLIC_ALLOWED_HOSTS` 白名单的请求 `Host` 或
  `X-Forwarded-Host`（`TRUST_PROXY_HEADERS=true` 且 TCP 对端在 `TRUSTED_PROXY_CIDRS` 内时才读代理头）；代理头
  与安全头/HSTS 判断同源：`X-Forwarded-Host` 取重复同名头的最后一行、逗号链最后一段（最右可信值），
  `X-Forwarded-Proto` 按 XFF 下标对齐到客户端那一跳（见前文 IP 口径），`public_base` 拼出的 scheme
  与 HSTS 判断不会互相矛盾；非 dev 未配置两者启动期拒绝启动、
  运行期请求返回 `400`（`public_base.unconfigured` / `public_base.host_not_allowed`，错误信息不回显请求 Host）；
  dev/test 且未配置时只允许回落到本机 loopback / 局域网私网 IP / `testserver`（链路本地 `169.254.*` 仍拒绝）；
  白名单解析与 `PUBLIC_BASE_URL` 形态校验在 `shared/kernel/public_url.py`，启动期与请求期共用同一套规则：
  **任一白名单项非法（含通配符、空白主机名）非 dev 启动期即拒绝**，避免「服务起来了但所有分发端点 400」。
  `listener_routes` 等原先直读 `request.base_url` 的路径已全部收口到 `public_base`；心跳记录的 `endpoint` 也取受控 base。
- **安装链路完整性（VULN-04）**：`/api/v1/listener/package` 返回确定性构建的 zip，响应头带
  `x-package-sha256` / `x-package-size`，`/api/v1/listener/package/manifest` 给出同源 `{version, sha256, size}`；
  `install.sh` / `install.ps1` 下载后**解压前**校验版本、大小与 sha256（不匹配或拿不到清单 fail closed，
  报「校验和不匹配」），并对 `--base-url` / `-BaseUrl` 做方案/主机/字符校验（拒绝 userinfo、空白/控制字符、
  引号、路径穿越）。运行包版本号只接受 `x.y.z` 三段数字，且必须与 manifest 一致，校验发生在任何目录操作之前
  （防服务端返回 `../`/空/超长版本号导致 `rm -rf` 任意目录）。listener 自更新同样先取清单再下载，版本/大小/
  sha256 任一不符保持当前版本。分发端点统一 `Cache-Control: no-store` + `Vary: Host, X-Forwarded-*`。
  明文 `http://` 打印风险警告，`--require-https` / `-RequireHttps` 可强制 HTTPS（scheme 判断前统一小写，
  `HTTP://` 不能绕过）；生产仍应启用 TLS 并配 `PUBLIC_BASE_URL=https://...`（见 `docs/deployment.md`）。
  技能包 `/api/v1/skill/manifest` 的 `zip_sha256` 与 `/api/v1/skill.zip` 字节一致，listener 同步侧按
  `zip_sha256` + 逐文件 sha256 校验。

## 七、审计（做了什么）

- `audit_log` append-only：只 insert、不改、不删。字段 `actor_type / actor_id / action / subject / trace_id / result / detail(jsonb)`。
- agent 的**每个写操作**都落审计：下单（含 reason）、撤单、改 desk、建 plan、建事件……读操作不落（量大），但 `trace_id` 贯穿全链路可回溯。
- 审计是回放的基础：`backtest-engine.md` §八 的目标设计是用 audit_log 回放 agent 的每次决策（未实现，当前回测不读 audit_log）。

## 八、账户隔离

- **比赛账户 vs 个人账户**（`account-ledger.md`）：比赛账户 `source='contest'`，初始 10 万，赛期禁出入金/调拨，爆仓出局；个人账户 `source='personal'`，报名费从个人扣。
- 账户间资金流转只有「报名缴费」「奖金派发」两条白名单路径，其余转账一律拒绝。
- 比赛期 agent 记忆快照冻结，赛季结束才允许合并（防跨赛期偷看/作弊）。

## 九、防跑偏铁律

1. **身份只来自绑定，不来自请求体**；工具永远不看 `agent_id` 参数。
2. **agent 无权改自己的 mandate / wake_policy / autoexec_enabled**——授权是 owner 的事。
3. **数据当数据，不当指令**——外部字符串永远进不了执行链。
4. **写操作必落审计，变更必留痕可回滚**。
5. **比赛账户与个人账户隔离**，资金流转只有报名/奖金两条白名单。

## 十、路由鉴权与公开白名单（安全整改 A）

- **默认拒绝**：除公开白名单外，每条 REST 路由的**每一个方法**都必须挂认证/授权依赖（`require_user` / `require_agent` / `require_read_agent` / `require_owner` / `require_owner_identity` / `require_owner_or_service` / `require_event_publisher` / `require_wakes_reader` / `require_agent_scope` / `current_actor` / `current_viewer` / 管理端 `require_admin`）。守卫测试 `backend/tests/test_route_auth_guard.py` 的规则：
  - 展平 `_IncludedRouter` 子路由，并**递归 `Mount` 的子应用**；每个 `Mount`（含终态 ASGI 应用）都必须在 `MOUNT_AUTH` 登记，且实际鉴权外壳类型名（`McpAuthMiddleware` / `AccountMcpAuthMiddleware`）与登记值一致——新增挂载未登记或把中间件换成裸 ASGI 应用都会红（评审变异 M7）；
  - 公开白名单是 **`(方法, 精确路径)` 集合**（`{code}` 这类 FastAPI 路径参数原样写），逐方法判定：同一路径 GET 在白名单、POST 不在时，POST 仍必须有鉴权依赖（变异 M8）；
  - 白名单**禁止前缀/正则/通配**（`* + ? [ ] ( ) ^ $ | \` 直接判红），也不允许留死条目/拼错路径（变异 M9）；
  - 新增公开路由：在 `PUBLIC_ROUTES` 加一条精确键并写清理由，不要改守卫逻辑。
- **公开白名单（最小集）**：
  - 存活/健康探针：`GET /`、`GET /health`；
  - 登录/注册：`POST /auth/login`、`POST /auth/register`（关闭注册时内部走 owner 通道）、`POST /admin/auth/login`、`POST /admin/auth/logout`（幂等清 Cookie）；
  - 首次接入：`POST /pairing/exchange`（一次性配对码本身即凭证）、`GET /install*`、`GET /skill.*`、`GET /skill/manifest`、`GET /listener/{version,package,install.ps1,install.sh}`（安装物）；
  - 飞书回调：`POST /channels/feishu/events`。**验签强度取决于配置**：同时配了 `encrypt_key` 时校验 `X-Lark-Signature`（`sha256(timestamp+nonce+encrypt_key+body)`）并解密；只配 `verification_token` 时只比对明文事件里的 token（没有签名校验）；两者都没配时直接 401 拒收（fail closed）。生产接入建议配 `encrypt_key`（渠道配置项见 `backend/app/notification/application/channel_apps.py`）；
  - 公开行情只读：`GET /api/v1/market/**`（逐条精确路径，共 52 条，含 item 633 市场温度三条 `market-temperature` 只读查询）；
  - 公开选股只读：`GET /analysis/{candidates,patterns,screen/fields,screen/live}` 与 `POST /analysis/screen/{query,explain,backtest}`、`POST /analysis/intraday-replay`（只读历史行情/tick/五档在内存模拟回放，不写表不读用户/agent 私有数据、不调 LLM、不下单）。**残余风险**：这些 POST 暂无速率限制，公开可达的查询接口可能被用来刷库（`intraday-replay` 另有 60s 超时与 ≤200 票日上限）；当前按「无私有数据 + 只读」放行，后续若出现滥用需加限流或改鉴权（roadmap 已记）；
  - 公开赛事/战绩只读：`GET /contests`、`GET /contests/{id}`、`GET /contests/{id}/announcements`、`GET /contests/{id}/leaderboard`、`GET /agent-records`、`GET /agent-records/{agent_id}`。
- **运维接口口径**：`GET /system/schedule`、`POST /system/schedule/run`、`POST /system/pulse`、`POST /system/expire-plans`、`POST /trading/roll-t1` 统一走 `OwnerOrServiceDep`（`X-ZT-Key` 或 `X-Arena-Service-Token`；agent apikey 403、匿名 401；dev 仅在本机显式 opt-in 开启且无 owner key 时保留 `owner:dev` 便利）。调度器/撮合在进程内直接调用用例，不经这些 HTTP 路由，不受影响。
- **风控只读接口**：`GET /risk/kill-switch`、`GET /risk/protection` 需 agent 身份（`AgentIdentityDep`；MCP `risk_get` 带 agent apikey 正常读），匿名 401；`POST /risk/kill-switch` 仍是 owner 通道。
- **配对码签发（VULN-12）**：两个签发入口都必须鉴权——`POST /agents/{agent_id}/pairing-code` 走 owner 通道（`OwnerDep`）；`POST /my/agents/{agent_id}/pairing-code` 走用户 JWT（`UserDep`）+ 归属校验（只能签自己名下未软删 agent，他人/软删 404 `agent.not_owned`）。`POST /pairing/exchange` 公开，但一次性、24h 过期、审计照旧（无效 404、已用/过期 403）。**一次性由数据库原子闸保证**：兑换时 `UPDATE pairing_code SET used_at=now() WHERE id=:id AND used_at IS NULL RETURNING id`，只有抢到行的请求继续发 key，并发多路兑换恰好 1 成功、其余 403；应用层「先查 used_at 再写」的 TOCTOU 已移除。**软删是终态**：`IssuePairingCode` / `ExchangePairingCode` 都拒绝 `deleted_at` 非空的 agent，`DeleteAgent` 在软删/硬删时把该 agent 未兑换的配对码一并置 `used_at`，旧码不能把删掉的 agent 换回可用 apikey。
- **默认上下文读端点（VULN-02）**：`/agent/me`、`/chat/messages`、`/activity`、`/watchlist`、`/portfolio/account`、`/agents/{id}/memory/files`、`/agents/{id}/outputs`、`/listener/status`、`/chat/acp-sessions`、`/wakes`、`POST /turns/{batch}/cancel`、`/strategy/roles`、`/strategy/playbooks` 全部要求身份；dev flag 关闭或非 dev 时匿名 401/403。用户 JWT 名下没有 agent 时，agent 作用域接口返回 404 `agent.none` / `agent.not_owned`，不会落到默认 agent 或别人 agent；`/strategy/*` 是产品既有口径：登录用户（即使无 agent）可读目录，匿名仍 401。
- **先鉴权、后读 body（item 153）**：全部带 body 的 REST 路由（审计时 141 条：137 条挂已标记鉴权依赖走预检，4 条完全公开 body 路由）都在读取/解析 body **之前**完成鉴权：
  - 预检：`RouteAuthPrecheckMiddleware` + `@auth_dependency`（`shared/security/auth_dependency.py`）标记的一等鉴权依赖（`identity/api/deps.py`、`identity/api/admin_deps.py`、`strategy/api/routes.py` 的 `current_actor` / `current_viewer`）在 body 被读前由 FastAPI `solve_dependencies` 求解；通过后路由复用同请求缓存结果（只执行一次）。匿名/坏凭证/越权/缺少 owner key/CSRF 头缺失等直接返回原来的 401/403 `data.code` 与 `Connection: close`（不出现 413/422，也不等待声明的大 body）；依赖自身路径参数校验失败返回同形 FastAPI 422；`X-Trace-Id` 与安全响应头照常下发。
  - 公开 body 路由白名单（`backend/tests/test_route_auth_precheck.py::PUBLIC_BODY_ROUTES`，精确方法+路径+理由）：`POST /auth/login`、`POST /pairing/exchange`、`POST /analysis/screen/query`、`POST /analysis/screen/explain`、`POST /analysis/screen/backtest`、`POST /analysis/intraday-replay`、`POST /auth/logout`（item 224：登出凭证是 HttpOnly refresh Cookie 或 Bearer，无法挂 JWT 鉴权依赖，body 仅 `{all}`，handler 内两条支路都缺凭证即 401）。`POST /admin/auth/login`（CSRF 守卫）与 `POST /auth/register`（关闭注册时 owner 守卫；开放时匿名可读 body，行为不变）按受保护预检处理：守卫依赖可先拒，但通过守卫后匿名仍会解析 body（受 12MiB 全局上限约束）。
  - 静态守卫：枚举所有带 body 路由，必须归为公开白名单或挂有已标记鉴权依赖；新增漏挂路由 / 换未标记守卫 / 把受保护路由误登记公开都会变红；已登记鉴权依赖漏标记也会红。鉴权依赖不得读 body（预检桩禁止）；MCP 挂载由自身 ASGI 鉴权先拒；`OPTIONS`/HEAD 由 CORS/路由处理；WebSocket/SSE 不受影响。
  - 约束/残余边界：预检只识别顶层 `Dependant.dependencies` 中被 `@auth_dependency` 标记的鉴权依赖；新增鉴权职责必须挂顶层并打标（当前全部如此）；鉴权通过后，非鉴权依赖与 body 校验仍在原位置执行。标记依赖**不得声明 body 参数、不得为 async generator**（`inspect.iscoroutinefunction` 对 async generator 为假，缓存会拿到生成器对象），更不得读取/消费请求体。
  - 守卫边界（手工读 body）：FastAPI `body_field` 索引看不到 handler 内手工 `await request.body()/json()/form()/stream()` 的路由。`test_route_auth_precheck.py` 另有源码扫描守卫：此类路由必须登记在 `MANUAL_BODY_READ_ROUTES`（现有 4 条：心跳、单聊附件上传、房间附件上传——顶层已挂 `@auth_dependency` 标记依赖，FastAPI 先求解依赖再进 handler，handler 内才 `read_single_upload(request)`/`request.json()`；飞书回调在 `MANUAL_BODY_READ_PUBLIC` 显式登记为唯一公开例外，用原始 body 验签）。新增手工读 body 路由未登记、或登记了但无标记前置依赖/误标公开，扫描变红。
  - 测试 override：`app.dependency_overrides` 覆写被标记鉴权依赖时，预检与路由会各执行一次覆写后的可调用对象（缓存键是 `@auth_dependency` 包装函数对象自身，绕过它的 override 不命中缓存）→ **测试里的 override 必须幂等**（现有 `require_user` 覆写是无副作用 lambda）。
  - **副作用延后（item 158 P2-B / item 161 R2）**：预检阶段被标记依赖只做**只读**身份校验——apikey 校验用 `Authenticate(touch=False)`（不写 `last_used_at`），管理员会话校验不回写滑动续期。这类写操作经 `shared/security/auth_dependency.py::run_auth_side_effect` 登记为「本请求待执行副作用」，**预检与真实依赖求解阶段都只登记，不执行**：FastAPI 0.165 在 `solve_dependencies` 里先求解依赖、后校验 body 字段，若在依赖里 flush，「合法 JSON 但缺必填字段」（`{}`）的 422 仍会 touch。真正的 flush 由 `RouteAuthPrecheckMiddleware` 在**响应阶段**做：只对 `http.response.start` 状态 **2xx/3xx**（请求通过校验、被正常受理）执行一次；畸形 JSON / 字段非法（422）、401/403、413、其它 4xx/5xx、以及根本没走到响应的请求都不写。**flush 在响应头已交给外层之后执行**（item 161 R3 / P2-D）：状态一旦交出，写失败就只能降级成 `auth_side_effects.flush_failed` warning（含 trace_id/status/method/path），**绝不把已确定的 2xx 覆盖成 500**（handler 的业务写早已完成，flush 只影响「凭证使用时间戳 / 会话滑动」）；流式响应（SSE）在 `response.start` 时 flush 一次，后续 body 帧不重复。待执行项先整体摘下再逐个 await（中途异常不会重复执行）。语义变为「`last_used_at` / 会话续期只表达：凭证被一个被受理的请求使用」。审计与限流计数不受影响（这两个依赖不写审计、不计限流；登录限流在 handler 内）。无预检缓存的请求（GET/公开路由/测试直调依赖/override）状态未激活，副作用立即执行，行为与改造前一致；测试覆写依赖仍需幂等（见上一条）。真库回归：畸形 JSON 与 `{}` 都不写、合法 body 恰好写一次（`backend/tests/test_auth_side_effects_db.py`）；变异「flush 不看响应状态」→ `{}` 的 422 也写（红）。
  - **有意语义变化（item 158 / item 161）**：预检阶段的 401/403（坏凭证、越权、缺少 owner key、**缺 `X-Admin-Request` 的 CSRF 拒绝**、管理员权限不足）都不再写副作用——不 touch apikey、不滑动管理员会话；**body 解析成功但 schema 422（如 `{}`）同样不写**（item 161 R2 修复点；此前依赖求解先于字段校验，会先 touch/滑动）。只有「请求通过校验且响应 2xx/3xx」才续期/记使用。响应形状与错误码不变。
  - **P2-B 已知边界（未纳入预检索引，已评估成本后登记）**：① `/mcp`、`/mcp/account` 是 Starlette 挂载而非 `APIRoute`，不在预检索引内；鉴权由 `McpAuthMiddleware`/`AccountMcpAuthMiddleware` 在 ASGI 层先于 MCP 传输层完成。副作用延后在中间件自身这一层补齐（B 路线 BF1）：`McpAuthMiddleware` 认证阶段开 `auth_result_cache()` 让 `authenticate_key` 只读校验，再复用 `route_auth_precheck.wrap_send_with_auth_flush` 包装 `send`，apikey `last_used_at` 只在首个 2xx/3xx `http.response.start` 之后落库一次——有效 apikey 发畸形 JSON-RPC（协议层 400）或其它被拒请求**不再**留下凭证使用痕迹（真库回归：`backend/tests/test_mcp_touch_defer_db.py`）；`/mcp/account` 的 owner JWT 通道认证阶段本就无凭证使用类写库副作用（`user_from_token` 只读），无需延后。② 手工读 body 路由（`POST /agent/heartbeat`、`POST /chat/attachments`、`POST /rooms/{room_id}/attachments`，见 `MANUAL_BODY_READ_ROUTES`）没有声明 body 字段、不进预检索引：顶层已挂标记鉴权依赖，FastAPI 先求解依赖再进 handler，鉴权仍先于 body 读取，但请求没有预检状态上下文，副作用在依赖求解时立即执行（handler 内 `read_single_upload`/`request.json()` 的校验在后面）——有效凭证 + 畸形 multipart/JSON 仍会 touch/滑动，影响面仅凭证使用时间戳与会话滑动，不写业务数据。这是「索引按声明的 body 字段识别」的既有成本取舍，收口它需要给这类路由另建延后通道。公开的飞书回调没有用户凭证，不在其中。
  - **pipelined `Expect: 100-continue` 的共享 deadline（代码推演，极罕见）**：协议层每条连接只有一个 body 截止定时器（`_body_deadline`）和一个 owner（`_body_timeout_cycle`），带 Expect 的请求在首次 `receive()` 时武装。HTTP 上 pipelined 请求的 body 是串行的（下一条头只能在上一条 body 结束后出现），上一条 `on_message_complete` 会取消定时器，所以正常路径不会共享。若出现两条请求的 body 同时处于「已武装」状态，后一条的 `arm()` 因定时器已武装而不延长（总截止语义），并覆盖 owner——最坏结果是后一条 body 复用先到者的预算被**更早**拒绝，不会获得额外时间。

## 十一、安全响应头与接口文档暴露（安全整改 D）

### 11.1 安全响应头（VULN-09）

应用层由 `backend/app/core/middleware.py::SecurityHeadersMiddleware` 统一注入。它是**纯 ASGI 中间件**（只改 `http.response.start` 的 headers，不缓冲 body，SSE / 流式响应原样透传），并且通过 `ArenaFastAPI.build_middleware_stack` 包在 Starlette `ServerErrorMiddleware` **之外**——未捕获异常的 500 由后者直接生成响应，普通 `add_middleware` 会漏掉这层。

所有**经 ASGI 的响应**（2xx / 4xx / 500 / 流式 / 文件下载）都带（**例外**：uvicorn/协议层直接拒绝的 400（含 item 161 R4 的 `request.invalid_header_syntax`）、item 153 协议层慢头 408 `request.header_timeout`、请求体总截止 408 `request.body_timeout`、请求头过大 431 `request.headers_too_large`、chunked 协议层早拒 411 `request.chunked_not_allowed`、并发超限 uvicorn 原生 503 `Service Unavailable`（纯文本）都不进入应用中间件，不带安全响应头与 `X-Trace-Id`；nginx 边缘自己生成的 503 是 HTML 错误页；**匿名 chunked 打受保护路由**现在在协议层就 411（请求头收齐即拒，早于鉴权预检），不再是 401/403）：

| 响应头 | 值 | 说明 |
|---|---|---|
| `X-Content-Type-Options` | `nosniff` | 禁止 MIME 嗅探 |
| `X-Frame-Options` | `DENY` | 不允许被 iframe 嵌入（与 CSP `frame-ancestors 'none'` 双保险；后端不提供需要同源 iframe 的页面） |
| `Referrer-Policy` | `no-referrer` | 不外泄来源 URL |
| `Permissions-Policy` | `geolocation=(), microphone=(), camera=()` | 关闭不需要的浏览器能力 |
| `X-XSS-Protection` | `0` | 现代推荐值：显式关闭旧版浏览器的 XSS 过滤器（其反射型内容泄露已被利用；现代浏览器已移除）。保留该头是为满足扫描基线并声明「关闭」 |
| `Content-Security-Policy` | JSON API：`default-src 'none'; frame-ancestors 'none'`；文档页（`/docs`、`/redoc`、`/docs/oauth2-redirect`，兼容 `root_path` 前缀）：允许内联脚本与 `cdn.jsdelivr.net` / Google Fonts 的页面 CSP（见 `middleware.py::CSP_DOCS`） | API 响应不加载任何资源；Swagger/Redoc HTML 需要内联初始化脚本和 CDN 资源，单独放行。文档关闭时（非 dev 或 `OPENAPI_ENABLED=false`）`/docs` 404 也按 API 严格 CSP，不带 `unsafe-inline`/CDN 来源 |
| `Strict-Transport-Security` | `max-age=31536000; includeSubDomains` | **只在 HTTPS 请求发送**：`scope["scheme"] == "https"`，或 `TRUST_PROXY_HEADERS=true` + TCP 对端在 `TRUSTED_PROXY_CIDRS` 内 + `X-Forwarded-Proto` 按「与 XFF 同一右→左跳过可信代理」规则解析为 `https`（应用层把 XFF 与 XFP 按下标对齐到客户端那一跳；链里没有可信 hop 时退回最右值。重复同名头取最后一个，与 uvicorn `ProxyHeadersMiddleware` 一致；uvicorn 对不精确等于 `http/https/ws/wss` 的整值直接忽略，这一条是应用层自己的规则）。`includeSubDomains` 覆盖所有子域，上线前确认所有子域支持 HTTPS |
| `Server` | 删除 | 中间件剔除响应里已有的 `Server` 头；`backend/run.py` 同时给 uvicorn 加 `--no-server-header`（uvicorn 的 `server: uvicorn` 在 ASGI 之外拼接，只能靠启动参数去掉）。nginx 侧另配 `server_tokens off`（见 `deployment.md`） |

**HSTS 信任边界（评审 P2-1 实测）**：uvicorn 默认 `proxy_headers=True`、`forwarded_allow_ips=127.0.0.1,::1`，会把来自 loopback 的 `X-Forwarded-Proto: https` 直接改写成 `scope["scheme"] = "https"`——即使 `TRUST_PROXY_HEADERS=false`，明文 HTTP 也会发 HSTS（`client` 也会被 `X-Forwarded-For` 改写）。因此 `backend/run.py` 与 systemd 单元**无条件**给 uvicorn 传 `--no-proxy-headers`：转发头的信任只由应用层 `shared/kernel/proxy_trust.py` 决定，uvicorn 先改写 `scope["client"]` 会让应用层无法校验真实 TCP 对端。**绕过 `run.py` 手敲 uvicorn 命令部署时也必须带 `--no-proxy-headers`**。这样 HTTP 明文请求（含 loopback 伪造的 `X-Forwarded-Proto: https`）不发 HSTS；`TRUST_PROXY_HEADERS=true`、TCP 对端在 `TRUSTED_PROXY_CIDRS` 内且按上述右→左规则解析为 `https` 才发。

保留 `X-Trace-Id` 与 CORS 白名单行为不变（`CORS_ORIGINS` 默认仅 localhost，不放宽为 `*`）。前端静态资源若由 nginx 直接托管，静态页面的安全头与 CSP 在 nginx 配（`deployment.md` 二·补·3）。

### 11.2 接口文档暴露开关（VULN-08）

- 默认：只有显式 `APP_ENV=dev`（或 `test`/`local` + `ALLOW_INSECURE_DEV_DEFAULTS=true`）注册 `/docs`、`/redoc`、`/openapi.json`；其余环境（含未设置 `APP_ENV`）**不注册**（404）。
- 配置项 `OPENAPI_ENABLED`（`Settings.openapi_enabled`，`bool | None`）：`None` = 按上述环境默认；`true` = 显式公开（**匿名可读**，部署方必须在反代/网络层限制访问）；`false` = 即使在 dev 也关闭。
- 实现：`backend/app/core/openapi_security.py::openapi_paths(settings)` 传给 `FastAPI(docs_url=..., redoc_url=..., openapi_url=...)`；关闭时三者皆 `None`。

### 11.3 OpenAPI 安全声明

`app.openapi()` 生成规范后由 `core/openapi_security.py::apply_openapi_security` 按**每个 operation 实际挂载的鉴权依赖**补齐 `components.securitySchemes`、`operation.security` 与受保护操作的 401/403 响应（`ErrorEnvelope`）。声明与实际鉴权一致，不改变运行时行为：

| securityScheme | 定义 | 对应运行时依赖 |
|---|---|---|
| `UserJwt` | `http` / `bearer` / `bearerFormat: JWT` | `require_user`；`require_agent` 的用户 JWT 分支（可带 `X-Arena-Agent` 选 agent）；`require_owner_identity` |
| `AgentApiKey` | `apiKey` / `header` / `X-API-Key` | `require_agent` / `require_read_agent` / `require_agent_scope` 等的 agent apikey 分支 |
| `AgentBearer` | `http` / `bearer` | 同上，`Authorization: Bearer <apikey>`（与 `X-API-Key` 等价） |
| `OwnerKey` | `apiKey` / `header` / `X-ZT-Key` | `require_owner`、`require_owner_or_service`、`require_event_publisher`、`require_wakes_reader`；`require_owner_when_registration_closed`（条件鉴权：运行时会按 `USER_REGISTRATION_OPEN` 判断；**声明在同一开关下生成**——开启（默认）匿名 `{}` 可用且 `OwnerKey` 亦可，关闭则只有 `OwnerKey`、不含匿名分支，operation description 同步说明） |
| `ServiceToken` | `apiKey` / `header` / `X-Arena-Service-Token` | `require_owner_or_service`、`require_event_publisher` |
| `AdminSession` | `apiKey` / `cookie` / `admin_session`（默认名，随 `ADMIN_COOKIE_NAME` 配置） | `require_admin(...)`（管理后台 Cookie 会话） |
| `AdminRequestHeader` | `apiKey` / `header` / `X-Admin-Request` | `require_csrf`：admin 写方法（POST/PUT/PATCH/DELETE）必须带 `X-Admin-Request: 1`；`POST /api/v1/admin/auth/login` 与 `/auth/logout` 直接挂该依赖（`security: [{"AdminRequestHeader": []}]`） |

- 语义：同一 requirement 对象里的多个 scheme 是 **AND**（如写操作 admin 的 `{"AdminSession": [], "AdminRequestHeader": []}`）；数组里多个对象之间是 **OR**（如 `require_agent` → `UserJwt` 或 `AgentApiKey` 或 `AgentBearer`）；`{}` 表示匿名可用（条件鉴权用）。
- `require_event_publisher`（`POST /api/v1/events`）**不接受用户 JWT**：声明为 `OwnerKey` / `ServiceToken` / agent apikey 三选一。`require_owner_identity`（人发消息入口）只声明 `UserJwt`（agent apikey 会 403）。
- 公开操作显式 `security: []`，清单由 `backend/tests/test_security_headers_openapi.py::PUBLIC_OPERATIONS` 锁定（含 health、market 只读、auth login、pairing exchange、listener 分发、飞书回调、analysis screen 只读等；**运维触发与风控只读操作不在此列**，见安全整改 A）。新增未分类路由会让测试变红。`POST /api/v1/auth/register` 是条件鉴权，security 按当前 `USER_REGISTRATION_OPEN` 生成（开启 `OwnerKey` OR 匿名 `{}`，关闭只有 `OwnerKey`），不在公开白名单里；飞书回调 `POST /api/v1/channels/feishu/events` 的鉴权是 handler 内验签（无传输层 scheme），operation description 已注明。
- **handler 体内直调鉴权函数的守卫**：`tests/test_security_headers_openapi.py::test_route_handlers_do_not_bypass_dependency_auth` 静态扫描每个 operation 的 endpoint 源码，禁止在 handler 体内直接调用 `require_*`（如原 `register` 里的 `require_owner(request)`）——这类调用对 FastAPI 依赖图不可见，会被 OpenAPI 静默标成公开；必须写成依赖（如 `require_owner_when_registration_closed`、`Depends(require_csrf)`）或显式登记并保证 security 非空。
- **运维触发 / 风控只读操作**：`GET /api/v1/system/schedule`、`POST /api/v1/system/schedule/run`、`POST /api/v1/system/pulse`、`POST /api/v1/system/expire-plans`、`POST /api/v1/trading/roll-t1` 已挂 `OwnerOrServiceDep`，OpenAPI 声明为 `OwnerKey` / `ServiceToken`；`GET /api/v1/risk/kill-switch|protection` 已挂 `AgentIdentityDep`，声明为 `AgentApiKey` / `AgentBearer` / `UserJwt`；均不在公开白名单。`POST /api/v1/analysis/screen/query|explain|backtest` 与 `POST /api/v1/analysis/intraday-replay` 仍公开只读（`security: []`）。
- **dev 匿名兜底（安全整改 A）**：只有 `APP_ENV=dev`（`test`/`local` 需再显式设 `ALLOW_INSECURE_DEV_DEFAULTS=true`）、`DEV_ANONYMOUS_FALLBACK=true`、`API_AUTH_REQUIRED=false` 三者同时满足时，`require_agent` 才允许匿名回落到默认在册 agent；默认关闭。非 dev 启动校验强制 `API_AUTH_REQUIRED=true` 且拒绝误开该 flag（`core/auth_config.py`），不影响上述生产语义。
- MCP 的 `/mcp`、`/mcp/account` 是独立 ASGI 挂载（不在 OpenAPI 里），鉴权在传输层由 `McpAuthMiddleware` 处理。

## 十二、非 dev 启动的传输层/浏览器侧门禁（生产硬化）

除 §十一 的应用层安全头外，启动期（`core/auth_config.py::validate_auth_settings`，在任何副作用之前）还把「传输与浏览器信任边界」纳入 fail-closed。完整清单与每项拒绝行为见 `deployment.md` §九，这里只记安全理由：

- **环境判定只认显式 `APP_ENV=dev`**：此前 `test`/`local` 与 `dev` 同属白名单，任何拼写变体或共享 CI 环境都可能静默关掉整套门禁。现在只有 `dev` 跳过；`test`/`local` 需要显式 `ALLOW_INSECURE_DEV_DEFAULTS=true`（默认 false），`staging`/`prod`/空串/未设置即使打开该开关也会被拒绝（并作为启动问题报出）。

- **`ADMIN_COOKIE_SECURE`**：管理后台会话 Cookie 必须 `Secure`。留空时由 `PUBLIC_BASE_URL=https://` 推导；**显式 false 在非 dev 直接拒绝启动**——否则 HTTPS 站点也会把管理员会话放进可被明文回放的 Cookie。
- **`TRUST_PROXY_HEADERS` 必须显式决策**：反代后置 `true`；确为直连（不经任何代理）置 `false` **并** `TRUST_PROXY_HEADERS_EXPLICIT_DIRECT=true` 声明。两者都不配、或同时为 true（自相矛盾）都拒绝启动。原因：来源 IP 是所有 IP 维度限流（登录/注册/配对码/管理后台）与审计 `client_ip` 的输入；不决策就会静默塌缩成代理一个桶，限流互相锁定、审计失去追责价值。
- **转发头只信可信对端（`TRUSTED_PROXY_CIDRS`）**：`TRUST_PROXY_HEADERS=true` 只表示「部署在反代后」，不代表「每个请求都经过反代」。应用层在 `shared/kernel/proxy_trust.py` 校验 TCP 对端 CIDR（默认 `127.0.0.1/32,::1/128`）后才采信 `X-Forwarded-*`；非 dev 启动期**严格解析**（主机位必须为 0；裸 IP 按 /32），拒绝非法项、空值以及 `0.0.0.0/0` / `::/0`（等于信任任意对端）；只配 `PUBLIC_ALLOWED_HOSTS` 时启动日志会打印生效的代理信任配置（同机 nginx 用默认回环是正常部署，不拒绝启动）；真正决定 scheme 的是运行期 `public_base`。直接暴露后端时，伪造的 `X-Forwarded-For/Proto/Host` 不会进入审计/限流/HSTS/对外地址推导。
- **`PUBLIC_BASE_URL` 必须 `https://`**：它被原样渲染进 `install.sh` / 运行包 / MCP 模板，http 等于把安装脚本与后续 token 放进明文信道。只配 `PUBLIC_ALLOWED_HOSTS` 的 allowlist-only 模式：走代理信任（`TRUST_PROXY_HEADERS=true`）时按可信代理的 `X-Forwarded-Proto` 推导并打印生效配置告警；**allowlist-only + 声明直连拒绝启动**——反代终止 TLS 时请求 scheme 是 http，会把安装链接/回跳发成明文。运行期兜底：非 dev 最终解析出的 `public_base` 若仍是 http，该请求直接 400 `public_base_insecure`，不下发明文地址；同机 nginx 默认回环是正常配置，不因此拒绝启动。
- **`CORS_ORIGINS` 禁止 `*` 与 `null`**：`Access-Control-Allow-Origin: *` 与 `allow_credentials=True` 互斥（浏览器拒绝），放行则等于任意站点可带管理员 Cookie 跨域调用；`null` 代表沙箱 iframe / 本地文件等不可信来源，同样不能带凭据。非 dev 启动期拒绝；运行期 `CORSMiddleware` 也按 `cors_allow_credentials()` 在含 `*` 时关闭 credentials（dev 允许调试但自动关闭凭据，并打印告警）。白名单项会先 `strip()`，` * ` 之类的空白变体同样命中。
- **`ARENA_SERVICE_TOKEN` 至少 32 字节、不含空白、不同字符 ≥8**：它等同于内部服务身份（可发布事件 / 读唤醒队列），弱 token 可被暴力猜中；不配置即关闭该通道，配置了就必须是 `openssl rand -hex 32` 级别的随机串。按 UTF-8 **字节**计长（避免 11 个汉字 = 33 字节却只有 11 个字符），首尾空白 strip 后为空、或中间含空白都拒绝启动；重复字符凑长度（如 `a`×32）因不同字符 <8 被拒绝。比较用 `secrets.compare_digest`（UTF-8 字节，恒定时间），错误信息只说明「未配置/无效」，不回显 token。
