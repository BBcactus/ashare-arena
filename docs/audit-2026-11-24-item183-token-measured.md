---
title: item 183 收尾：为什么 listener 0.5.0 跑完是 token_measured=false
aliases: [item183, token_measured, listener 双跑]
status: implemented
updated: 2026-11-24
tags: [listener, 成本计量, 单实例锁, 排障]
code_anchor: backend/app/agent/listener/daemon.py
---

# item 183 收尾：为什么 listener 0.5.0 跑完是 `token_measured=false`

> 结论：**不是解析器的问题，是机器上同时跑着两个 listener 进程**。锁标识取了会轮换的 apikey
> 指纹，重装补发新 key 后新旧进程各握一把锁、互不互斥，旧版抢到唤醒后按老代码收尾（没有 usage
> 字段），服务端只能记「未计量 + 估算 50000」。已改成按 agent 身份分锁 + 服务端双跑检测。

## 一、先分清路径：对话 turn 与唤醒 run 走的是同一条链

- `/chat` 触发的是 `human.directive` 事件 → `wake_queue` 唤醒 → listener 认领 → `daemon._run_session`。
- **两条来源共用同一个 `run_cli_streaming`**（`backend/app/agent/listener/daemon.py:556`），
  收尾只发一次 `client.done(..., usage=usage.wire())`（`daemon.py:716-730`）。不存在「对话走了
  另一条不打 usage 的路径」。
- 所以 `token_measured=false` 只剩两种可能：解析器不认这份输出，或**跑的不是这份代码**。

## 二、codex 侧：本机版本确实输出 usage（真命令，不是桩）

```
$ codex --version
codex-cli 0.171.0

$ printf 'Reply with exactly: pong\n' | codex exec --json --skip-git-repo-check -
{"type":"thread.started","thread_id":"01a20d40-4bcd-7f40-9ed6-a74d1b89c2ca"}
{"type":"turn.started"}
{"type":"item.completed","item":{"id":"item_3","type":"agent_message","text":"pong"}}
{"type":"turn.completed","usage":{"input_tokens":18178,"cached_input_tokens":3712,"cache_write_input_tokens":0,"output_tokens":5,"reasoning_output_tokens":0}}
```

即 `codex exec --json` 本来就输出 `turn.completed.usage`，不需要加参数。`cached_input_tokens`
是 `input_tokens` 的子集（归一时要扣出来单独记 `token_cache_read`）。

## 三、把 run 461 的真实日志喂给当前解析器：算得出来

run 461 对应 `~/.arena-runs/agent-4/agent-4/runs/wake-676/stdout.log`，39 行，最后一行：

```
{"type":"turn.completed","usage":{"input_tokens":259151,"cached_input_tokens":193857,"cache_write_input_tokens":0,"output_tokens":1521,"reasoning_output_tokens":55}}
```

worktree 的 `StreamParser(PARSER_CODEX)` 吃这份日志：

```text
observed measured= True total= 260672
TokenUsage(input=65294, output=1521, cache_read=193857, cache_write=0, measured=True, source='codex-turn')
session 01a20d3c-48bf-79f3-a0bb-5e6c2f6d034f
```

`259151 − 193857 = 65294`，四项和 `65294 + 1521 + 193857 = 260672`。**解析器没问题**。

## 四、8 秒倒挂：wake:676 被两个进程跑过

| 事实 | 值 |
|---|---|
| run 461 `ended_at`（= 发 `wake.done` 的时刻） | 2026-11-24 19:07:43 |
| `wake-676\stdout.log` CreationTime | 2026-11-24 **19:07:51** |
| `daemon._run_session` 里写日志 / 发 `wake.done` 的先后 | 写日志（行 598）**先于** `wake.done`（行 724） |

单进程不可能出现「结束时间早于自己写日志的时间」。所以：**19:07:43 发 `wake.done` 的那个进程
从没写过 `stdout.log`**，它的原始用量被 19:07:51 写日志的另一个进程覆盖，永久丢失。

认领是原子的（`claim_wakes` 用 `FOR UPDATE SKIP LOCKED`），所以不是「同一 wake 被抢两次」，
而是**两个 listener 同时轮询同一个 agent**。

## 五、根因：锁标识取了会轮换的 apikey 指纹

`ListenerConfig.lock_path` 原实现：`~/.arena-runs/listener-{sha256(apikey)[:12]}.lock`。
而**重装会补发新 apikey**（`~/.arena-runs/agent-{3,4}/api-key` 的 mtime 都是 19:06）。于是：

- 旧进程（19:06:11 启动）握 `listener-<旧指纹>.lock`；
- 新进程（19:06:21 启动）握 `listener-<新指纹>.lock`；
- 两把锁互不相干 → 双跑；
- 旧版 listener（`59bfe0c` 之前）收尾只发 `session_id/outcome/summary`，服务端
  `WakeDoneBody.to_usage()` 落 `TokenUsage.unmeasured("unmeasured")`，
  `budget.billed()` 按 `DEFAULT_UNMEASURED_RUN_TOKENS = 50000` 估算入账。

`installer.lock_held` 同样只看新指纹锁，于是安装器判「没在跑」，装完也发现不了双跑。

## 六、修法（三条，缺一不可）

1. **锁按 agent 身份**：`ListenerConfig.lock_identifier` → `agent-<id>`（`agent_id` 为 0 才退回
   apikey 指纹）。锁的语义本来就是「一个 agent 只能有一个 listener」，重装换 key 都撞同一把。
   `Listener.run()` 顺序改为**先解析身份再抢锁**（锁按 agent 分文件，没身份定位不到锁）。
2. **过渡期同时抢旧指纹锁**：`lock_paths` / `InstallSpec.lock_paths()` 两把都抢，抢不到把持有者
   PID 写进日志并退出（宁可起不来，也不要双跑静默降级）。等机器上不再有 0.5.0 及更早的
   listener 后，删掉 `legacy_lock_path` 与旧指纹分支。
3. **服务端认领留痕**（两条）：
   - `presence.note_claim_listener()`：按 `x-arena-listener`（默认 `pid<pid>`）在 5 分钟窗口内
     数「同一个 agent 有几个进程在认领」，多于一个就 warning——**唯一不依赖锁**的检测手段
     （不同 apikey 的两个进程各握各的锁，互相看不见）。进程内内存，只做观测。
   - `presence.listener_capability_gap()`：比对心跳自报的版本/能力与 `__version__`/`CAPABILITIES`。

listener 版本 `0.5.0 → 0.5.1`：自更新靠服务端现算的 `GET /api/v1/listener/package`，版本不动
机器上的 0.5.0 永远不会更新到这份修复。

## 七、真机复验（发真实 `POST /api/v1/chat/messages`，不是测试桩）

| run | agent / CLI | token_measured | input | output | cache_read | token_used = 四项和 | usage_source |
|---|---|---|---|---|---|---|---|
| 466 | 4 / codex | **True** | 72158 | 1577 | 232831 | 306566 ✓ | `codex-turn` |
| 467 | 3 / claude | **True** | 361943 | 179 | 0 | 362122 ✓ | `claude-result` |

原始行（codex，`runs/wake-708/stdout.log` 末行）：

```
{"type":"turn.completed","usage":{"input_tokens":304989,"cached_input_tokens":232831,"cache_write_input_tokens":0,"output_tokens":1577,"reasoning_output_tokens":104}}
```

`304989 − 232831 = 72158` ✓。

原始行（claude，`runs/wake-707/stdout.log` 137 行中的 `result` 事件）：

```
{"type":"result","subtype":"success","is_error":false,"duration_api_ms":2720912,"num_turns":1,
 "result":"OK","session_id":"a5dfe12c-a46c-4f4e-8679-18bfb416403b","total_cost_usd":322.0158,
 "usage":{"input_tokens":361943,"cache_creation_input_tokens":0,"cache_read_input_tokens":0,"output_tokens":179,...}}
```

同轮另有流式 `message_delta.usage = {cache_creation: 0, cache_read: 0, input: 361943, output: 179}`
（同一次调用逐项取大、跨调用相加，`StreamParser.observed` 负责）。

## 八、门禁（本 worktree 原文）

```text
$ pytest -q
4 failed, 2542 passed, 1 skipped, 15 warnings in 44.60s
FAILED tests/test_pagination_envelope.py::test_lhb_dates_total_is_history_not_page   # 1239 → 1240
FAILED tests/test_pagination_envelope.py::test_small_lists_clamp_out_of_range_page
FAILED tests/test_pattern_screening.py::test_repository_normalizes_lots_and_matches_amount  # volume_unit_fixed_bars 期望 >0 实得 0
FAILED tests/test_pattern_screening.py::test_patterns_api_contract - assert 0...

$ ruff check app tests
All checks passed!

$ alembic heads
20261226_run_token_usage (head)

$ python scripts/check_docs.py
0 error(s), 0 warning(s)
```

4 条失败是**数据漂移**，不是本片引入：2026-11-20 的 volume 单位已被 item 181 回补修好，断言
写死了修好前的现象；分页总数随行情库增长。已在干净的 `D:\projects\ashare-arena`（develop，
b808763）上同样复现这 4 条红。

## 九、本机怎么装上（由 coordinator 执行，本次未动两个计划任务）

机器上现在有 **4 个 19:06 启动的 listener 进程**（2 个 agent × 2 个进程），必须先全部停掉：

```powershell
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*app.agent.listener*' } |
  ForEach-Object { taskkill /F /T /PID $_.ProcessId }
```

然后 `.\install-listener.ps1 -Action update`（或重跑安装脚本）。**不先停会以退出码 2 拒绝启动**，
日志里写明「机器上还有旧版 listener 在跑（占用旧指纹锁 …，PID …）」。

## 十、剩余风险

1. 不同 apikey 的老进程抢不到同一把锁，只能靠服务端双跑告警暴露；根治是装完直接清场。
2. `note_claim_listener` 是进程内内存，backend 多 worker 部署时会各数各的（当前单 worker，
   可接受）；它只做观测，不能当准入。
3. 5 个 `~/.arena-runs/listener-<旧指纹>.lock` 残留文件不影响启动（OS 锁随进程退出释放），
   但会让 `lock_held` 在**旧进程真的还活着**时判「在跑」——这正是期望行为。
4. `legacy_lock_path` 是过渡逻辑，旧进程清干净后要删，否则以后每次启动都多抢一把无用的锁。
