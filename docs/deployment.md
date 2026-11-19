# 部署 / 运维

> 对齐真实量化系统的部署实践：**环境隔离 + 容器化 + CI/CD + 密钥管理 + 数据备份 + 监控告警**。实盘系统「挂了能不能快速发现、数据能不能恢复」和「功能对不对」同等重要。

## 一、环境划分

| 环境 | 用途 | 数据 | 自动交易 |
|---|---|---|---|
| dev | 本地开发 | 假数据 / 小样本 | 关（autoexec_enabled=false） |
| staging | 联调 / 验收 | 脱敏真实数据 | 关，仅回放/纸面 |
| prod | 实盘 | 真实数据 | 按角色授权开 |

> 铁律：**autoexec_enabled 只在 prod 且角色授权后才开**，dev/staging 一律关。这是最后一道「不会误实盘」的保险。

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

## 三、容器化（docker-compose 扩展）

- `postgres:16` + `redis:7`（已有），加上 `backend` / `collector` / `matcher` / `sched` / `evaluator` / `watchdog` 各一个容器，`frontend` 构建后挂 nginx。
- 进程独立成容器的好处：采集挂了不影响撮合，撮合挂了不影响调度——**故障隔离**。
- 健康检查：backend `/health`、各 worker 心跳（租约表心跳时间戳）。

## 四、CI/CD

| 阶段 | 内容 |
|---|---|
| lint | ruff + mypy |
| test | pytest（unit + integration），回测对拍单独 job |
| build | docker build 各服务镜像 |
| deploy | staging 自动、prod 手动审批（双人复核） |

- 回测对拍 job 是**发布闸门**：对拍不过 = 撮合/账务逻辑有回归，禁止部署。

## 五、密钥管理

- `.env` 不入库（已在 .gitignore），用 secrets 注入 / 环境变量。
- apikey / token 只存 sha256 hash（`security.md` §一），明文只在签发响应出现一次。
- `ZT_OWNER_KEY`（owner 通道密钥）定期轮换，轮换期间双 key 过渡。
- 数据库密码 / redis 密码用 secrets，不写死在 compose。

## 六、数据备份

- **PostgreSQL**：每日 `pg_dump` + WAL 归档，保留 N 天。
- **raw jsonl**：collector 落盘的原始数据（`data/raw/quotes/<day>/`）是「可重放」的基础，归档保存——丢库可以重放重建，丢 raw 就永远丢了。
- 备份恢复演练：定期验证「从 dump + raw 能恢复到某个 as_of」。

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

## 八、防跑偏铁律

1. **dev/staging 永远不开 autoexec**，实盘开关是独立的、有审计的。
2. **单实例进程靠锁保证**，不能靠「我觉得只会起一个」。
3. **回测对拍是发布闸门**，对拍不过禁止部署。
4. **raw jsonl 和 PG 一起备份**，可重放的根基不能丢。
5. **密钥只存 hash、secrets 不入库、owner key 轮换**。
