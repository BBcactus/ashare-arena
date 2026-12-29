---
title: 工具描述规范
aliases: [Tool Descriptions, 工具描述]
status: stable
updated: 2026-11-24
tags: [doc/reference, domain/agent]
code_anchor: [backend/app/agent]
---

# 工具描述（MCP tool description）调研与改造方案

> 本文回答两个问题：**Claude Code 的工具描述是怎么写的**、**我们这个项目 40 个 MCP 工具的描述差在哪、怎么改**（诊断时为 31，后补 `contest_leaderboard` 与策略 8 个）。
> 结论先说：我们的工具描述现在只是「功能标签」，而 Claude Code 把它当 prompt 写；更要紧的是 `mcp-tools.md` 里的参数 schema 已经和代码脱节，照文档调会失败。
> **2026-11-24 更新**：参数契约已收口（MCP/REST 双端拒绝未知参数 + 别名标记 + `meta.effective` 回显），见 §3.5；§3.1 的错配表是历史快照。

---

## 一、为什么工具描述值得单独写一篇

调用链上只有三样东西能影响 agent 的决策：系统提示、工具描述、工具返回。前两样常常被当成同一件事，其实**工具描述是随请求每一轮都重发的 prompt 片段**——Anthropic 文档写得很直接：调用带 tools 的 API 时，服务端会用工具定义拼出一段特殊系统提示；OpenAI 侧同理，function 定义被注入 system message 并计入输入 token。

所以：

- 描述写得含糊，等于每一轮都在给模型喂一段含糊的指令。
- 改描述不改代码，就能显著改变 agent 的行为分布（Anthropic 自己报过仅靠描述改写把 benchmark 推到 SOTA）。
- 描述不只是「给人看的文档」，它是**行为规范**。这一点决定了它不是产品文案岗的活，是工程活。

Anthropic 那篇 [Writing effective tools for agents](https://www.anthropic.com/research/writing-tools-for-agents) 的核心提法是把 **ACI（agent-computer interface）当成 HCI 来投资**：参数怎么命名、描述怎么写、错误信息怎么说话，都直接决定模型能不能一次用对。最常被引用的反例是 `"Gets the stock price."`——这句话对模型的决策贡献是零。

---

## 二、Claude Code 的描述是什么写法

把 Claude Code 官方工具描述拉出来看，它不是「一句话介绍」，而是一段有结构的操作说明。六个特征，按移植价值排序：

### 2.1 描述是行为指令，不是功能标签

对比：

```text
✗ Gets the stock price.
✓ 实时快照：现价/涨跌幅/成交额/五档。盘前 09:15 前返回昨收盘快照，
  盘中 3 秒刷新，盘后返回收盘快照；拿不到该代码时 gap 写 quote.missing:<code>，
  不要把它当成停牌。
```

右边多出来的三句全是**决策信息**：什么时候的数据能信、拿不到时怎么理解、错了往哪查。左边一句只是告诉你「这个工具存在」。

### 2.2 前置条件与顺序依赖，明写

Edit 的描述里有一句强制的：

> You must use your `Read` tool at least once in the conversation before editing.

这不是礼貌提醒，是把一个**状态机前置条件**塞进描述里，否则模型会凭记忆改文件、改错地方。Bash 的描述同理，明确「工作目录在命令之间保持，shell 状态（变量、函数）不保持」——这是模型最容易误判的两件事。

对我们：`order.place` 之前必须先 `account.query`（够不够钱）、`position.query`（可不可卖），`order.cancel` 之后必须 `order.query` 确认终态。这些顺序现在有的写了、有的没写，且没写成硬性要求。

### 2.3 边界与默认值写进参数，不写在代码里

Read 的参数说明：

- `offset`：1-based，从哪一行开始，只有文件太大才用
- 不传 `limit` 时默认读前 2000 行
- 内容超过 25000 token 会**报错**，并提示改用 `offset`/`limit` 或 Grep

注意最后一条：**上限不是静默截断，而是报错 + 给出替代做法**。这个选择很关键——静默截断会让模型以为读全了。

对我们：`limit` 的 clamp 值（`event.list` 100、`contest.list` 200）只活在 Python 的 `max(1, min(limit, N))` 里，模型看不见，会一直传 500 然后困惑为什么只有 200 条。

### 2.4 失败后的纠正路径要确定

Edit 的 `old_string` 不唯一时，描述直接给出两条出路：补最小上下文让它唯一，或 `replace_all` 全改。并且明确「`old_string` 保持 1-3 行，多余上下文是错误、是浪费 token」。

这是「**失败是预期路径的一部分**」的写法：它承认模型会失败，并把恢复动作写死在描述里，而不是让模型自己猜。

### 2.5 反向指定：明确「不要用我干什么」

Bash 的描述里有一大段是禁令：不要用 Bash 跑 `find` / `grep` / `cat` / `head` / `tail` / `sed` / `awk` / `echo`，改用 Glob / Grep / Read / Edit / Write。

理由写在描述里：专用工具有更好的权限语义和更清晰的活动轨迹。**给模型一个工具时，同时要给它「什么时候不该用我」**，否则能力最强的那个工具会吸走所有调用。

对我们：`sector_flow.get` 和 `quote.get`、`contest.list` 和 `contest.me`，都在语义上相邻，最容易混用，但描述里没有任何互斥指引。

### 2.6 错误信息本身就是下一轮的 prompt

工业界的共识写法：

```text
✗ {"error": "invalid_priority"}
✓ {"error": "Got 'urgent'. Use 'high' | 'medium' | 'low'."}
✓ {"error": "Unknown assignee_id. Call list_team_members to get valid IDs, then retry."}
```

区别在于**能不能一次纠正**。前一种模型会原样重试或瞎猜，后一种直接知道改什么。

另外一条来自规模化实践的成本事实：工具越多，选错率越高——Anthropic 测到 Opus 4 在大工具集下选对率掉到 49%，Opus 4.5 也只有 79.5%；50+ 个工具的定义能吃掉大半上下文（~55K token），靠 tool search / `defer_loading` 才压到 ~8.7K 并把准确率拉回 74%。

这意味着**描述长度不是免费的**，但也不该用「写短」来省——该省的是「工具数量」和「重复信息」，不是决策信息。

---

## 三、我们现在的 40 个工具（诊断时为 31）

分组（`docs/mcp-tools.md` §六）：交易 6 + 行情 6 + 分析 8 + 唤醒 4 + 比赛 7 + 身份 1 + 策略 8 = **40**。

策略 6 个（`role_list`/`role_get`/`role_create`/`playbook_list`/`playbook_get`/`playbook_create`）是切片 2 新增，描述已按 §4.1 模板写全「何时用 / 参数 / 返回 / 失败后」。

实现：`backend/app/agent/api/mcp_server.py`（534 行），每个 `@server.tool(description=...)` 一句话；参数只靠 Python 签名；错误统一走 `_gap(exc)`。

### 3.1 先说最硬的问题：文档和代码已经不是一回事

`docs/mcp-tools.md` §三–§七 的参数列与 JSON schema，与 `mcp_server.py` 的实际签名对不上。逐条核对结果：

| 工具 | 文档写的 | 代码实际 | 后果 |
|---|---|---|---|
| `order.place` | code, side, qty, price, `order_type`, reason, `idempotency_key` | code, side, price, qty, reason, `confirmed` | 文档里的两个参数不存在；`confirmed` 文档里没有 |
| `order.query` | `status?`, `date?` | `order_id?` | 照文档传 status 无效 |
| `trade.query` | `date?` | 无参数 | — |
| `position.query` | `code?` | 无参数 | 传了被忽略 |
| `quote.get` | code | code ✔ | — |
| `kline.get` | code, `period(1d/1w/1m)`, `count` | code, `period(1m/5m/15m/30m/60m/day/week/month)`, `limit` | period 取值全错，count 不存在 |
| `limit_up_pool.get` | `date?` | 无参数 | — |
| `sector_flow.get` | `sector?` | 无参数 | — |
| `news.get` | `code?` / `keyword?` | `limit` | 两个都不存在 |
| `wake.schedule` | `at`, reason | `due_at`, reason, `kind` | `at` 是错的字段名 |
| `event.create` | `type`, subject_type, subject_id, payload, `severity` | subject_type, subject_id, payload, `reason` | `type`/`severity` 不存在 |
| `plan.create` | `code`, thesis, triggers… | `plan_id`, thesis, triggers… | `code` 应为 `plan_id` |
| `watch.create` | code, `conditions[]`, `on_trigger`, `expires_at` | code, note, source, conditions, on_trigger, expires_at | ✅ 已对齐（2026-11-22）：`conditions[{metric,op,value}]` AND 语义、`on_trigger=every\|once`、`expires_at` 落库并参与判定，见 `roadmap.md` §三 #1 |

这不是笔误，是两份东西各自演进、没人对账。**文档是给 agent 读的接口契约，写错等于契约失效。**

### 3.2 表格也漏了 4 个工具

`mcp-tools.md` 的表格编号 1–27，但代码里有 31 个。缺的四个是：

- `desk.set`（表里和 `desk.get` 并成一行，没有独立条目）
- `plan.update`（同上，并在 `plan.create` 里）
- `watch.cancel`（同上）
- `event.list`（完全没出现）

于是根 `CLAUDE.md` §4 写「24 工具」、`mcp_server.py` 的 description 写「30+ 工具」、文档正文写「31 个」——三个数字互相打架。现状：**31 是唯一正确的那个**。

### 3.3 代码里 description 的通病

抽取全部 31 条，问题集中在五类：

**(a) 只有「是什么」，没有「什么时候用 / 什么时候别用」**

```python
@server.tool(description="板块资金流：主力/超大单净流入排行")
```

agent 看到这句，不知道：盘中该不该用、和 `quote.get` 冲突时信谁、「水位」在哪拿（文档说有，代码没返回）。

**(b) 没有返回形状**

统一 `{fact,gap,evidence,as_of}` 是框架层约定，但 `fact` 里到底有什么、字段叫什么，描述里几乎不写。agent 只能调一次再看，等于把「读描述」的成本推给了「多一轮调用」。

已写清楚的是少数：`account_query`「fact 里全是数字」、`position_query`「T+1 可卖数量单独给」。这两条恰好也是最好用的两条——不是巧合。

**(c) 参数边界在签名里，不在描述里**

- `reason`「≤200 字」只写在 `docs/mcp-tools.md`，代码签名是裸 `str`
- `confidence`「0~1」（`note_add` 写了）
- `limit` 的 clamp 上限（`event.list` 100 / `contest.list` 200 / `contest.leaderboard` 200）只活在 `max(1, min(...))`
- `qty` 必须整手、`price` 必须在涨跌停内——这些是**最常被风控拒单的三件事**，描述里一个都没提

**(d) 失败后的下一步没给**

`order_place` 说对了「返回已入队，不是已成交」，但没说「成交要查 `trade_query`」；`order_cancel` 说「只对未成交/部成的单有效」（还带错别字），没说「受理后查 `order_query` 看终态」。

**(e) 错误被压成一句话，丢了 code 和纠正动作**

```python
def _gap(exc: Exception) -> dict[str, Any]:
    return {"fact": None, "gap": str(exc), "evidence": "MCP → REST", "as_of": None}
```

后端返回 `{"code": 409, "message": "...", "data": {"code": "binding.account_taken", ...}}`，`_request` 只取 `message`，`data.code` 被丢掉。agent 拿到的是中文句子，没有机器可判断的错误码，也没被告知怎么改。

### 3.4 另外几处小但真的错

- `watch_cancel` 描述写「按 agenda_id 丢弃」，签名是 `code` + `source` —— 描述和参数矛盾。
- 注释 `# 唤醒 3` 下挂了 4 个工具。
- `order_cancel` 的「部成」应为「部成」→「部分成交」。
- 31 个工具名扁平无域前缀（`order_place` / `desk_get` / `wake_done`），模型靠名字猜域，`watch_create` 和 `wake_schedule` 语义相邻又没有互斥说明。

### 3.5 2026-11-24 更新：参数契约已收口（item 143）

上面的 §3.1 / §3.4 是 2026-11-22 的诊断快照，**已不作为现行契约**。现行契约以 `docs/mcp-tools.md` 为准，且由代码强制：

- **未知参数不再静默忽略**。MCP 层（`backend/app/agent/api/mcp_arguments.py` 的 `check_arguments`）在调工具前比对 JSON Schema 的 `properties`，未声明的键直接返回 `is_error=true` + `[invalid_argument.unknown_argument]`，带 `detail.unknown / expected / suggest`，**且不发出任何上游请求**。之前 SDK 的 pydantic 参数模型是 `extra=ignore`，写错名字会被悄悄丢掉——item 140 的 `minute_get(date=…)` 就是这么被骗的。
- **REST 侧同口径**：`shared/kernel/query.py` 的 `reject_unknown_query_params` 挂到 market / analysis 两个 router 上，未声明的查询参数 → `422 invalid_argument.unknown_query_param`（`detail.expected` 是可用名单）。
- **别名集中一处**：`ARGUMENT_ALIASES = {"date": "trade_date"}`（REST 与 MCP 共用）。命中别名时响应 `meta.resolved_aliases` 标记，不静默改写。
- **语义参数不猜默认**：`trade_date` 省略时 `meta.effective = {trade_date, source, requested?}` 回显实际用值，`gap` 同时说明「未指定交易日，按最近交易日 X 返回」；其他走默认值的参数进 `meta.effective.defaults`。
- 给 agent 的话（已写进 `server.instructions` 与技能包 SKILL.md）：**参数错了会报错，不要用同一个错名重试，改用 `detail.expected` 里的名字**。

---

## 四、改造方案

### 4.1 description 模板（七段，按需取用）

中文控制在 **80–160 字**，超过说明你在写说明书而不是在给决策信息。

```text
<一句话功能>。
何时用：<典型触发场景；与其他工具的分工>。
何时别用：<相邻工具指向；权限/时点限制>。
参数：<只写边界与默认值，不重复 schema 已有的名字>。
返回：fact.<字段>；gap 的典型值。
失败后：<错误码 → 下一步动作>。
```

不是每条都要七段。**但 (1) 一句话、(5) 返回形状、(6) 失败后 这三段必须齐全**，其余按工具复杂度取。

示例（改造 `order_place`）：

```text
下单（入队，不是成交）。买入要 reason 说明为什么（≤200 字，进审计，缺失直接拒单）。
何时用：owner 直接指令、且已有 plan 且触发条件成立时。
何时别用：平台事件唤醒（held）与 owner 指令同权挂单——凡是能挂单的时段（含开盘/收盘集合竞价、午休收单排队）都能限量自主，只受每日笔数与非交易时段限制；09:20–09:25 与 14:57–15:00 能挂不能撤（交易所撤单锁）；L0 只读档一律拒；卖出止损不需要 confirmed。
参数：qty 必须整手（主板/创业 100 起、科创 200 起），price 必须在当日涨跌停价内，越界直接拒。
返回：fact.order_id / status=submitted / frozen_cash。
失败后：成交要查 trade_query 看是否 filled；撤单用 order_cancel；mandate 越权看 gap 里的 mandate.* 码，别改参数重试。
```

### 4.2 参数边界搬进 schema

用 `Annotated` + `Field`，让描述跟着参数走（MCP 会一起广播给模型）：

```python
from typing import Annotated
from pydantic import Field

reason: Annotated[str, Field(description="为什么做这笔（≤200 字，进审计）", max_length=200)]
limit: Annotated[int, Field(description="最多几条，上限 200，默认 50", ge=1, le=200)] = 50
```

这样「上限」不再只活在代码里，也因为 schema 自己有约束，模型能看到并且能自查。

### 4.3 gap 里带上错误码与下一步

改 `_request`：解析 `data.code`（如 `binding.account_taken`、`account.archived`、`order.price_out_of_limit`），`_gap` 接收 code，并维护一张 `CODE_HINT` 表把码映射成一句纠正动作：

```python
CODE_HINT = {
    "account.not_bound": "先 account_query 确认有没有可用资金，没绑定账户就说明这点，不要重试下单",
    "order.qty_not_lot": "qty 改成整手：主板/创业/北交 100 的倍数，科创 200 起",
    "order.price_out_of_limit": "price 改到当日涨跌停价之间（涨跌停价用 quote_get 的 limit_up/limit_down）",
    "risk.daily_loss_halt": "今日已熔断，只允许平仓，不要再开新仓",
}
```

`gap` 依旧是一个字符串（不破坏现有形状），但内容从「中文报错」变成「报错 + 下一步」。

### 4.4 文档与代码对账，别再手写

`mcp-tools.md` §三–§七 的 schema 应当**从 `mcp_server.py` 生成**，而不是手写：

- 最小做法：`backend/scripts/dump_mcp_tools.py` 把 `server` 的工具列表（名/描述/入参 schema）导出成 markdown 表格，CI 里跑一遍跟 `mcp-tools.md` 比 diff，不一致就红。
- 这样文档永远不会再一次落后于代码，也就不会出现 §3.1 的 13 处错配。

### 4.5 命名空间（可选，有兼容成本）

31 个扁平名改成分域前缀（`trade_order_place`、`market_quote_get`、`plan_create`…）能让模型一眼分组，也方便将来按域 `defer_loading`。但工具名是外部契约，改名会让已接入的 agent 失效。

建议：**先不做重命名**，在 `server.instructions` 里补一张「工具地图」（五个域各一行、什么时候该进哪个域），用描述解决分组认知，等真的遇到工具数膨胀（>50）再谈改名 + tool search。

### 4.6 instructions 也该重写

现在的 instructions 只有四句（循环、比赛入口、held/full 权限、gap 不当 0）。缺的是**调用纪律**：

- 交易前必读的序列：`account_query` → `position_query` → `order_place` → `order_query`/`trade_query`
- 一轮对话里不要重复调同一个读工具（同一个 `as_of` 下结果不变）
- 写操作失败先读 gap 里的 code，再决定改参数重试还是换路
- 到点唤醒做的事要有对应 `note_add`，不然下一轮没有上下文

---

## 五、逐工具改造清单

按域列出。`→` 后面是要补的东西，不是要重写整条。

### 交易 6

| 工具 | 现状描述（节选） | 要补 |
|---|---|---|
| `account_query` | 账户资金：现金/可用/冻结/总资产/当日盈亏（fact 里全是数字） | 何时用（下单前必看）；返回字段写全（`equity`/`initial_capital`/`day_start_equity`）；`today_pnl` 在日初权益缺失时为 null 要说明 |
| `position_query` | 当前持仓：代码/数量/成本/市值/浮盈（T+1 可卖数量单独给） | 已接近合格；补「卖出前先看 `qty_available`，T+1 买入当天为 0」 |
| `order_place` | 下单：… L1 买入必须 confirmed；返回已入队 | 补 qty 整手 / price 涨跌停边界 / 卖出免 confirmed 的理由 / 失败后查 `trade_query` |
| `order_cancel` | 撤单：只对未成交/部成的单有效 | 改错别字；补「异步受理，终态查 `order_query`；已成交返回 409」 |
| `order_query` | 查单：单号或当日全部委托（含状态与未成交原因） | 补 `order_id` 省略时返回当日全部；补 `status` 枚举 |
| `trade_query` | 成交回报：当日逐笔成交（价格/数量/费用） | 补「下单后确认是否成交就查这个」；补返回字段 `fee`/`traded_at` |

### 行情 7

| 工具 | 要补 |
|---|---|
| `quote_get` | 时点口径（盘前/盘中/盘后）；`gap=quote.missing:<code>` 的含义（不是停牌）；返回含涨跌停价 |
| `kline_get` | `period` 把 8 个合法值写全；`limit` 默认 60、上限；说明日线是不复权原价 |
| `minute_get` | ✅ 已补（2026-11-23）：`date` 省略=当日走实时 1 分钟线；历史日读库、`klt=5` 是库里只有 5 分钟线；库里没有会实时补取并在 `evidence` 写明；`prev_close` 取不到是 `null` 不是 0。✅ 再补（2026-11-24，item 140）：`bar_limit`=241 上限 + `truncated` 截断标记；上游 reset/超时/解析失败只变 `gap`（`evidence` 带异常类型）不断连；`gap=后端不可达` 是后端重启窗口，等几秒重试一次 |
| `limit_up_pool_get` | 「15:05 前返回的是上一交易日的最终版」——这是最容易误判的一条，必须写进描述 |
| `dragon_tiger_get` | 「16:00 前当日数据未最终」已在；补「不传 date 取最近交易日」 |
| `sector_flow_get` | 行业互斥 / 概念重叠的口径差异（文档里有，代码描述没有）；与 `quote_get` 的分工 |
| `news_get` | ✅ 已补（2026-11-22）：三源（cls/wscn/ths）并发采集 + 同题只展示主源一条（展示口径，库里保留）；「不能翻页、只有落库部分」；`limit` 默认 20 / 上限 100 |

### 分析 9

| 工具 | 要补 |
|---|---|
| `desk_get` | 已合格（「唤醒第一眼先读它」是很好的 when-to-use） |
| `desk_set` | 部分更新的语义（只传要改的字段）；四个字段各自该写什么 |
| `agenda_add` | `due_at` 必须未来时间；`kind` 五值各是什么场合 |
| `agenda_done` | ✅ 新补（2026-11-23）：写清「执行完就调，否则一直挂未结议程、占记忆快照」；补幂等（`changed=false` 不覆盖原结论）与 404 口径（别人的/不存在的议程、别人的 note 一律 404） |
| `note_add` | 「append-only，不能改也不能删」；`threshold` 类约束（confidence 0~1）已写 |
| `plan_create` | 五段式各自必填；`plan_id` 何时复用/新建；与 `watch_create` 的关系 |
| `plan_update` | 状态机合法迁移（已写「跳步会被拒」）；补非法迁移的 gap code |
| `watch_create` | 描述说「本质是一条机会类议程」，但没说清和 `wake_schedule` 的区别——**两者语义重叠，必须互斥指引** |
| `watch_cancel` | 描述说「按 agenda_id」但参数是 code：改成「按代码取消盯盘」 |

### 唤醒 6

| 工具 | 要补 |
|---|---|
| `wake_schedule` | 幂等键（同 agent+reason+due_at）；与 `agenda_add` 的分工（一个是「到点叫我」，一个是「惦记这件事」） |
| `wake_done` | 已合格（「必须调」「不调到该类型超时上限记 timeout」是标准写法）；补 `outcome` 三值各自含义 |
| `event_create` | 防自激配额（每天 3 条）已在；补 `subject_type` 合法值；补「这是给别的 agent 看的，不是给自己排程」 |
| `event_list` | 完全缺描述质感：补「合并投递后补上下文」「倒序」「limit 上限 100」 |
| `subscribe_list` | 已按七段写：何时用（被唤醒太吵先看 on 里的通配）、`fact` 字段、`available_types` 是可选清单不是已订阅 |
| `subscribe_update` | 已按七段写：**部分更新**语义（不传的字段不动）、空 `on` 会被拒、通配的代价、校验失败码 |

### 比赛 7

比赛 7 条整体是三组里最好的（有状态机、有退费规则、有「先看 list 再决定报名」）。要补的只有：

- `contest_list`：补 `limit` 上限 200；补「报名前必须看这个」
- `contest_me`：补「没报名返回 null 不是报错」
- `contest_join`：补「held 权限不能报名」（如果风控如此）
- `contest_leaderboard`：爆仓线 -90% 已写；补「爆仓的不参与奖金分配」

---

## 六、落地顺序

| 阶段 | 做什么 | 为什么这个顺序 |
|---|---|---|
| P0 | 用 `dump_mcp_tools.py` 从代码生成 `mcp-tools.md` 的工具表，修掉 §3.1 的 13 处错配；根 `CLAUDE.md` 的「24 工具」改成 31 | 文档错=契约错，先止血，成本最低 |
| P1 | 按 §4.1 模板重写 31 条 description（先交易 6 + 行情 6） | 纯文本改动，无兼容风险，收益最直接 |
| P2 | 参数边界搬进 `Annotated[..., Field(...)]` | 让模型自查，减少「传了才发现不对」的一轮 |
| P3 | `_gap` 带 code + `CODE_HINT` | 把失败变成可纠正，减少重试风暴 |
| P4 | 重写 `server.instructions` 的调用纪律 + 工具地图 | 全局约束比单条描述更省 token |
| P5 | 视情况做分域前缀 + tool search | 只有工具数真的膨胀才值得 |

---

## 七、铁律（写新工具时照这个检查）

1. **描述是 prompt，不是标签**。写完问一句：agent 只看这段字，能不能决定「调不调、怎么调、失败怎么办」。
2. **必写返回形状**。`fact` 里有什么字段，写清楚；写不清说明返回结构还没设计好。
3. **必写失败后动作**。每条有失败可能的工具，给出「错误码 → 下一步」。
4. **边界写在参数上**。上限、默认值、枚举、整手、涨跌停——用 `Field` 带上，别只活在代码里。
5. **相邻工具必须互斥指引**。`watch_create` vs `wake_schedule`、`order_query` vs `trade_query`，不写清楚就一定会混用。
6. **文档从代码生成**。手写 schema 一定会过期，过期就会有人照着错的调。
7. **不加建议**。「数字归工具，判断归 agent」——描述里可以写「什么时候该看这个数」，不能写「该买还是该卖」。

---

## 八、相关文档

- `docs/mcp-tools.md` — 工具清单与字段 schema（本轮要修的对象）
- `docs/event-catalog.md` — `event_create` / `event_list` 的 `type` 与 `subject_type` 合法值
- `docs/time-semantics.md` — 行情工具的时点口径，描述里要引用
- `docs/risk-control.md` — 风控拒单的错误码来源，`CODE_HINT` 要对齐它
- `docs/agent-cycle-and-arena.md` — `wake_*` / `agenda_*` / `watch_*` 三者的语义边界

---

## 九、落地状态（2026-11-24）

- P0 对账：`docs/mcp-tools.md` 已按 `backend/app/agent/api/mcp_server.py` 重写。
- P1/P2：40 个工具的 `description` 与 `Annotated[...Field]` 参数约束已落地。
- P3：`ArenaError.code` + `CODE_HINT` + `_gap` 错误码输出已落地。
- P4：`server.instructions` 调用纪律已重写；`install.md` / `onboarding_prompt` / `skill.md` 已把 `agent_whoami` 列为第一步。
- P5 重命名（`order.place`→`order_place` 已在代码层完成）未做破坏性改名。
- 2026-11-23 增补：`subscribe_list` / `subscribe_update`（订阅自管理）进入唤醒组，工具数 64 → 66，`docs/mcp-tools.md` §六已补参数边界。
