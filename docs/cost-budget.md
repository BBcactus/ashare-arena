---
title: 成本计量与预算硬闸
aliases: [Cost Budget, token 预算, 成本闸]
status: implemented
updated: 2026-12-20
tags: [doc/spec, domain/agent, domain/events]
code_anchor: [backend/app/shared/events/domain/budget.py, backend/app/shared/events/domain/usage.py, backend/app/agent/listener/usage.py, backend/app/shared/events/application/wake.py]
---

# 成本计量与预算硬闸

> 一次唤醒烧掉多少 token，是 agent 竞技场**唯一无法从数字工具反推**的成本：行情能重采、账能对，
> token 烧了就没了。本文定三件事：怎么量（计量口径）、量到多少就停（三级硬闸）、怎么让人看见
> （成本视图）。属于 `shared/events`（唤醒链）+ `agent/listener`（CLI 侧）。

## 1. 为什么量、为什么闸

一个节点的 agent 一天跑 60 次唤醒、每次带几万 token 的上下文，月度账单会远超「跑通功能」的预期；
更糟的是**失控**：agent 自己投 `agent.self_trigger` 叫醒自己、群聊里互相 @、pulse 事件刷屏——
这些都不产生交易价值，却等量烧钱。2026-11-23 的实测就是「全部 run 的 `token_used` 都是 0」，
等于连「烧了多少」都不知道，谈不上管。

两条底线：

1. **不量就别限**——数字是闸门的依据，不是报表装饰。所以 `token_used=0` 有两种含义必须区分：
   真的没花（不可能）与**没测到**。后者记估算值 + `token_measured=false`，不许写 0。
2. **闸门要分层**——单次失控（一个 prompt 把 20 万上下文灌进去）、单日失控（某个 agent 死循环叫醒自己）、
   单房间失控（群聊里 N 个 agent 互相回）是三种故障，用一个阈值拦不住任何一种。

## 2. 计量：usage 从哪来、怎么合

解析在 **listener 侧**（`backend/app/agent/listener/usage.py`），服务端只收线格式。理由：CLI 输出格式是
listener 的知识，服务端不该随 CLI 版本变化改代码；且 listener 随包发布、不能 import 服务端模块，
所以口径实现了一份自包含镜像（两处一起改，docstring 互相点名）。

| CLI | 命令 | 真 usage 位置 | 总量 |
|---|---|---|---|
| claude | `claude -p --output-format stream-json --verbose --include-partial-messages` | 流式 `message_start.message.usage`；收尾 `result.usage` | `input + cache_creation + cache_read + output` |
| codex | `codex exec --json -` | `turn.completed.usage` | `input + output`（`cached_input_tokens` 是 input 子集，先扣出再计入 cache_read） |
| dsh | `dsh --profile acp` | ACP `usage_update` 只给上下文；token 分项读 DSH 本地会话日志 `session.v4.jsonl[.zstd]`（见 agent-listener §7.1.6） | `input + output + cache_read + cache_write` |
| 其它 / raw | — | 没有结构化 usage | 未计量（估算入账） |

四条用真实 CLI 输出验过的口径（数字来自本机实跑，见 changelog）：

- **Anthropic 的 `input_tokens` 不含缓存**：同一会话第二轮 `input_tokens=198`、
  `cache_read_input_tokens=32256`。只加 input+output 会把命中缓存的三万 token 记成 0，
  「省钱的缓存」在账上等于没发生。
- **OpenAI 的 `cached_input_tokens` 含在 input 里**：实测 `input_tokens=18189, cached_input_tokens=3712`，
  再单独加一遍就是重复计费。`from_raw` 先把 cached 从 input 扣掉，两条 CLI 因此共用「四项相加」。
- **codex `turn.completed` 是累计快照**：同一会话第二轮 input ≈ 首轮两倍。同一次调用内 `grown`（逐项取大），
  跨调用才 `plus`（相加）；一律相加会把第二轮算成三轮。
- **DSH 分项在本地会话日志、不在 ACP 响应里**：`usage_update` 只有上下文 `used/size`；Listener 按
  prompt 前 baseline 只认本轮完整 `turn/start…turn/end` 的真实 `input/output/cacheRead/cacheWrite`，
  四桶互不重叠直接相加，`usage_source=dsh_session`；缺日志/字段不全/无法对应轮次时保持 `unmeasured`。

`usage_source` 记口径来源，排障时一眼看出这行数字哪来的：
`claude-result` / `claude-stream` / `codex-turn` / `dsh_session` / `cutoff:*`（被单 run 闸掐断前测到的）/ `unmeasured` / `legacy`（回填的历史行）。

## 3. 三级硬闸：拦在哪、为什么拦在那儿

| 级别 | 默认值 | 判在哪 | 为什么是这个位置 |
|---|---|---|---|
| 单 run | `budget_max_run_tokens` = 200 万 | **listener 流式解析**（`run_cli_streaming(token_limit=…)`） | 只有进程侧能在「还在烧」的时候掐断。服务端看到的是事后数据 |
| 单 agent 日 | `budget_agent_tokens_per_day` = 1 亿（owner 定：默认不动） | `/events` 投递闸（预算快满时不再入队）+ `/wakes/claim`（认领前再判一次） | 投递侧省事件、认领侧才是真拦。两道都要：入队到认领之间还会累积别的 run |
| 单 room 日 | `budget_room_tokens_per_day` = 2 亿 | `/wakes/claim`（按 `event_payload.room_id` 汇总） | 房间是「大家互相回」的故障单位；投递侧不知道房间聚合口径，只在真要开跑时判 |

实现要点：

- **求和只认 `run_record.token_billed`**（= 实测总量，或未计量时的估算）。`token_used` 是老契约字段，
  两者收尾时同值写入，但预算口径必须单点，否则历史回填和口径调整会混在一起。
- **单 run 闸读的是实时用量**（`StreamParser.observed`），不是等 `result` 结算后的值——否则闸门要等这一轮
  结束才生效，等于没闸。
- **超限是「先知会、再拒绝」**：
  - 知会：`/wakes/claim` 回执里的 `rejected[{wake_id, code:"token_budget", level, limit, used, remaining}]`，
    listener 据此知道是预算拦的不是故障；同时投一条 `budget.exceeded`（P2，同一 agent×level×天只投一条）
    给后台与事件流。
  - 拒绝：被拦的唤醒落 `wake_queue.status=skipped`（**不是 failed/dead**——它不是失败，也没重试价值），
    回执不返回它的 `session_id`，于是不会被认领开跑。
- **白名单（P0）**：`human.directive`（owner 直接对话）、`system.kill_switch`、`contest.eliminated`、
  `risk.*` 只绕过**单 agent 日档**，不绕过单 run 档与单 room 档。理由：owner 找你说话必须到（这是
  「人在环上」的唯一通道），但「因为 owner 说话所以可以无限烧」也不成立；kill_switch 与风控告警同理。
  群聊是按房间算的账，单个 P0 消息不该给整个房间开后门。
- **低优先级一律进闸**：`agent.self_trigger`、pulse、P2 合并事件没有豁免——它们正是失控烧钱的主要来源。
- **脏数据不静音**：`max_tokens_per_day` 缺失/≤0/非数字一律回落全局默认（默认 1 亿），不是「不限额」，
  也不是「限额 0」（那会把 agent 静音）。代价：**以前没配这个键的 agent（本机 agent 3）现在也受 1 亿限制**。

### 3.1 未计量轮次怎么记账

CLI 没报 usage 时（老版本 listener、未知 CLI、进程被杀来不及收尾）：

- `token_measured=false`，`token_input/output/cache_read/cache_write` 全 0；
- `token_billed = token_used = budget_unmeasured_run_tokens`（默认 5 万）。

选估算值而不是 0 的理由：写 0 等于「这轮免费」，预算永远撞不到，闸门形同虚设；5 万是一次小唤醒量级的
保守下界（真实一次唤醒通常是 3 万–10 万），偏小意味着**不会因为估算把正常 agent 误杀**，但仍能拦住
「几百次未计量唤醒」这种真失控。`token_measured=false` 保证后台能把估的与量的分开看，不会把
「估的 5 万 × 20」当成真实账单。

## 4. 可观测：谁花的多、还能花多少

| 想知道 | 接口 |
|---|---|
| 某 agent 当日用量、剩余额度、近 N 天曲线、被拦次数 | `GET /api/v1/admin/agents/{agent_id}/cost?days=7` |
| 全平台按当日消耗排序（谁最贵） | `GET /api/v1/admin/cost?page=&page_size=` |
| 某次唤醒的用量明细 | `GET /api/v1/admin/agents/{agent_id}/runs`（`token_measured/token_input/token_output/token_cache_read/token_cache_write/token_billed/usage_source/room_id`） |
| 后台页面 | 管理后台 → Agent → 详情 → **成本**折页（今日合计/剩余/实测 vs 未计量估算/上限/被拦次数/近 7 天） |

`today` 一律分实测与估算两栏（`measured_*` / `unmeasured_*`），`measured` 布尔表示「今天全是实测值」。
不分栏的「今天用了 23 万」在有一半是估算时是误导。

管理后台成本页的 `today` 和 `days[]` 另带 `token_input`、`token_output`、
`token_cache_read`、`token_cache_write`，只汇总 `token_measured=true` 的运行，按北京时间的运行开始日分组。
缓存命中率 = `token_cache_read / (token_input + token_cache_read + token_cache_write)`；
分母不含输出。无实测运行、缺少明细或分母为零时显示「—」，估算不参与命中率。
运行账可点击打开单次详情，展示会话、时间、失败原因、心跳、预算记账与上述实测分项；
接口额外返回 `failure_reason`、`last_heartbeat_at`。

## 5. 本片的边界（S1 没做，S2–S5 依赖）

1. **没有站内信模板**：`budget.exceeded` 只进事件流 + 后台接口，不发通知。要做站内信要动
   `NotificationKind` 枚举 + 前端图标，留给 S2。
2. **深度运行档位（S3）**：现在 `run_timeout` 是 listener 本地固定 900 秒、单 run 上限也是统一值；
   S3 要在 claim 里按任务档位下发 `run_timeout` 与 `max_run_tokens`，并让心跳带累计 tokens（可提前预警）。
3. **按 role / 按房间的成本视图**：API 已按 agent 聚合，role 维度（同角色 agent 对比）与 room 维度
   （哪个群最贵）没有页面，S4 群聊 digest 需要。
4. **历史回填只有一次**：迁移里把老行 `token_billed = token_used`，老行 `token_used` 全是 0，
   等于历史成本不可考——那批数据本来就没测到，回填只是让预算口径列不为 NULL。
5. **老 listener 不会自己开始计量**：本机装的 `~/.arena/listener/pkg/0.4.0` 包里没有上报代码，
   必须 `install-listener.ps1 -Action update` 换包；否则服务端收到的一直是「未计量」。
