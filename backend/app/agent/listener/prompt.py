"""唤醒 prompt 构造（`docs/agent-listener.md` §5、`docs/design/system-prompt-composition.md`）。

**system 段 11 个，session 内一次组装、之后逐字节不变**（item 273 S1）：

1. **平台**：虚拟盘、撮合节奏、交易时段、数据以工具为准
2. **你是谁**：身份骨架 + 权限口径，**不含** brief / mandate / 授权
3. **你的 owner 与账户**：owner 显示名、账户数、本金池（实时数字仍走工具）
4. **比赛**（条件段）：每场规则快照 `contest.prompt_text`；没参赛时整段不出现
5. **角色设定**：brief / 风格 / 持有周期 / 打法约束（mandate 已移到「当前配置」）
6. **这一轮怎么打**：按事件类取 `EVENT_PLAYBOOKS` 模板一次给全，不按轮次变
7. **你能做什么**：能力清单（交易 / 本机 / 出网）+ 技能包入口
8. **你能用什么工具**：MCP 工具名与返回结构（**不写授权**，授权在动态段）
9. **你的订阅**：订阅模式 / 过滤 / 优先级快照
10. **当前配置**：角色 / 打法 / mandate / 自动执行 / 盯盘
11. **收尾**：`wake_done` 契约

动态段（`DYNAMIC_SECTION_KEYS`）跟用户消息走：`situation` / `owner_notes` / 续用轮的
`delta`，以及 S2/S3 才落地的 `market_stream` / `event_delta` / `config_delta` /
`capital_delta`（本片不渲染）。

**为什么 system 必须冻结**（`docs/design/system-prompt-composition.md` §4.1）：system 段一旦
逐字节变化，客户端会话里的前缀缓存整段作废，还要换新会话重发上下文（改一次角色约
18 万 token）。所以会话重建判据不再是「system 文本哈希」，而是 `rebuild_fingerprint`
（配置口径 + `competition_signature`）：只影响文案的变更（role brief / playbook /
订阅 / 盯盘数）按设计走 `agent.config_changed` 通知，不重建会话（S2a 落地）。

**记忆与最近事件不再注入**（`docs/design/agent-context-management.md` §4 O1）：desk / 笔记 /
事件内容会随时间变，每轮全量重发既占上下文又让新会话更贵。agent 需要时用 `desk_get` /
`note_list` / `event_list` 自己拉；prompt 只留一句计数 + 入口。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from app.agent.domain.discipline import (
    SCENE_BUY,
    SCENE_LABELS,
    SCENE_REVIEW,
    SCENE_SCREEN,
)
from app.agent.domain.session_recall import RECALL_TITLE
from app.agent.listener.config_snapshot import CURRENT_CONFIG_TITLE, current_config_text
from app.agent.listener.handoff import HANDOFF_TITLE
from app.agent.listener.market_bulletin import batch_lines, market_lines
from app.shared.events.domain.catalog import (
    HOUSEKEEPING_EVENT_TYPE,
    TRADING_REVIEW_EVENT_TYPE,
)
from app.shared.events.domain.config_diff import CONFIG_FIELDS
from app.shared.kernel.capabilities import CAP_ALL, can_trade
from app.shared.kernel.trading_rules import MARKET_LABELS, Board

logger = logging.getLogger(__name__)

#: 角色类型 → prompt 里的自称（item 111 / S2）。trading 之外的都**不交易**。
KIND_LABELS: dict[str, str] = {
    "trading": "交易",
    "research": "研究",
    "risk": "风控",
    "review": "复盘",
}

#: 唤醒来源 → 人话（写进 prompt 第二段）
SOURCE_LABELS: dict[str, str] = {
    "human": "owner 直接对话",
    "scheduler": "平台定时节律",
    "system": "平台系统事件",
    "agent": "你自己排的事件",
    "market": "行情事件",
    "risk": "风控告警",
    "trading": "成交通知",
    "contest": "赛事事件",
    "rule": "平台规则触发（采集/巡检）",
    "api": "人工经 API 发布",
    "feishu": "飞书消息",
    "wecom": "企业微信消息",
}

#: IM 渠道 → 人话（与 `notification/domain/channels.py` 的 ProviderSpec.label 同字面量）
CHANNEL_LABELS: dict[str, str] = {
    "feishu": "飞书",
    "wecom": "企业微信",
}

#: `channel_binding.external_type` → 会话形态
CHANNEL_TARGET_LABELS: dict[str, str] = {
    "chat": "群",
    "user": "私聊",
}

#: `channel_binding.reply_mode` → 人话（与 admin 渠道页同一套词）
CHANNEL_REPLY_LABELS: dict[str, str] = {
    "mirror": "镜像回复",
    "mention_only": "仅被 @ 时回复",
    "off": "不回复",
}

#: 平台段（system 首段，`docs/design/system-prompt-composition.md` §3.1）：只写「这个场子
#: 是什么、什么时候能交易、数据口径」，不写涨跌停比例 / mandate 数字 / 工具数量 / 当前
#: 资金持仓——那些在别的段或用工具查。这一段必须**跨 agent 逐字节相同**，才能共享前缀。
PLATFORM_SECTION = """\
## 平台：A股模拟盘竞技场

- 提示词契约版本 **2.0**（静态段；与本版 listener 一致，版本变化至多换一次会话并交接）。
- 虚拟资金的模拟盘：委托按盘口价成交，撮合每 3 秒扫一次队列，不是实时成交。
- 交易时段对齐真实 A 股：09:15–09:20 可挂可撤；09:20–09:25 可挂**不可撤**；09:25 以开盘价一次性撮合；
  09:25–09:30 可挂可撤但不撮合（平台暂存，9:30 统一参与连续竞价）；09:30–11:30 与 13:00–14:57 连续竞价；
  14:57–15:00 收盘竞价暂不撮合、不可撤；其余时间不能下单。
- 你的每一次下单都受账户 mandate 约束，越权会被风控直接拒单。
- 账户不止一个时，下单/撤单/查持仓/查委托都显式传 `account_id`：不传只兜底到你的个人默认账户，
  比赛账户**永远不会**被自动兜底（没有个人账户时返回 `account.required`）。可用账户见「账户」段的清单。
- 行情、账户、成交都以工具返回为准；拿不到数据看 `gap`，不要当 0，也不要凭记忆推算。"""

#: 收尾指令（每次唤醒都要求，否则唤醒没有闭环）
CLOSING_RULES = """\
## 收尾（必须）

做完任何事（包括决定什么都不做）后，**必须**调一次 `wake_done`：
- `outcome=acted`：真的做了（写 note / 排 agenda / 建或改 plan / 下单）
- `outcome=noop`：看了一圈没有值得动的（这就是静默 silent——是常态，不是异常）
- `outcome=blocked`：被权限或数据缺失挡住（说明卡在哪）

**收尾前补两件闭环**：
- 处理了到点的议程（`agenda_list` 里 `status=due`）就先 `note_add` 落结论，再 `agenda_done`
  带上 `result_note_id`——只标 `done` 不挂结论，下一轮还得重查一遍。
- 有值得留档的结论 / 报告（复盘、专题、风险清单），调 `output_write` 存一份产出：
  消息会被刷走，产出留在你的档案里。

**增量原则（开口前先判断）**：
- 只有出现**新东西**才写消息：新发现 / 新动作 / 状态变化 / 被证伪的判断。
- **没有新东西就不发消息**：直接 `wake_done outcome=noop`，不要写「核对完毕，持仓 0 只，
  委托全部终结」这类复述——不发消息不影响记账，硬写只会稀释你的输出。
- **`outcome=noop` 的轮次正文一律不展示**：控制台只认「有结论才开口」，所以不要在正文里
  写「判断」「核对」「本轮 noop」这类解释——直接调 `wake_done outcome=noop` 结束。要留档的
  理由写进 `note_add` / `output_write`，那里不会丢。
- 真要写就**只写增量**：「上次你留了什么」那段里已经写过的判断、持仓、盯的标的不要重抄，
  交代延续就一句「不变」；也不要把持仓/委托表格在消息里再排一遍。

**行情流可以静默**：
- 收到实时行情流（`market_stream`）或主动看盘时，如果只是价格在波动、没有越过你的判据，
  就直接 `wake_done outcome=noop` 静默收尾，别把「看了几眼」写成消息。
- 事件类唤醒（human / risk / trading / contest / system）不适用：那些必须给出判断，
  哪怕结论是「无需动作」。

**收尾前必须处理未结动作/承诺**（平台会自动在 prompt 末尾列出）：
- prompt 里出现「未结动作与承诺」时，承诺草稿必须用 `promise_add`（推荐，一步生成承诺）或
  `commitment_add` 登记；确实不做则在 `wake_done(promise_resolutions=[{"id":ID,"action":"dismissed","note":"原因"}])`
  明确关闭。未处理会被平台以 `wake.unclosed_promises` 拒绝收尾，直到登记或 dismissed。
- 你之前说过的判断/触发条件/自我要求也列在那里：已执行的用 `action_resolve` 回写，
  不要让它无声过期。

连续空转会被平台降频，所以 `noop` 也要如实写，不要硬凑动作。
"""

#: 按事件类的打法模板（item 273 起属 system 段；`docs/design/system-prompt-composition.md`）。
#:
#: 为什么按事件类而不是按角色写：同一类唤醒逐轮重复，模板逐字节相同才可能命中前缀
#: 缓存；按角色写会把「同一个 agent 的同一类唤醒」拆成多份前缀。键是 `event_type`
#: 本身（精确匹配）或 `域.*`（按前缀匹配，见 `playbook_key`），角色可以在
#: `prompt_profile.playbooks` 里覆盖同名键。
#:
#: 写法约束：只写「这一轮先做什么、判断顺序、什么时候可以什么都不做」，不写权限口径与
#: 额度（那些在必稳段与 situation 里），也不要出现角色设定块的中文标签——空角色档位
#: 下整段必须干净（`tests/test_listener_prompt.py::test_prompt_skips_empty_role_description`）。
EVENT_PLAYBOOKS: dict[str, str] = {
    "human.directive": (
        "owner 在跟你说话：先回答他问的那件事，再决定要不要动仓位。\n"
        "- 先用读工具把事实查清楚（行情 / 持仓 / 委托 / 账户），别凭上一轮的记忆回答。\n"
        "- 问题与动作无关时可以只回答不动手；做完用 `wake_done` 记下结论。"
    ),
    "human.screen_request": (
        "这是一条**选股请求**，不是聊天：owner 要你把一句话翻译成结构化选股条件。\n"
        "- 先调 `screen_fields` 看字段名 / 类型 / 算子（别凭记忆猜）；`ratio` 一律小数（0.05 = 5%）。\n"
        "- 把能识别的部分写成 DSL（`where` / `order_by` / `limit`）与逐条 `conditions`；"
        "未识别片段必须原样放进 `unparsed`，禁止猜一个相近条件。\n"
        "- 只能调用 `screen_result_submit`（payload 里的 `request_id`）回传："
        "`status=parsed/rejected/failed`；不要用聊天正文回复，也不要直接返回个股列表。\n"
        "- `status=rejected` 必须带 `unparsed`；DSL 校验失败（`screen.invalid_*`）可以改一次再提交。\n"
        "- 不要下交易结论、不要下单；这一轮只做解析与回传。"
    ),
    "market.watch_hit": (
        "你订阅的标的触发了异动：这是「去看一眼」的信号，不是「必须交易」的指令。\n"
        "- 先确认是哪个标的、哪条阈值触发，再看现在盘口是否仍然成立。\n"
        "- 成立就按计划处理；不成立就在 note 里记一笔「假信号」并写明原因。\n"
        "- 无操作就静默收尾：`wake_done outcome=noop`，不要为了回应这次唤醒硬造一条消息。"
    ),
    "agent.config_changed": (
        "配置变了：平台改了你的角色 / 打法 / 订阅 / 额度中的一项或几项。\n"
        "- 以 `config_delta` 那条为最新值；system 里的是旧快照，不要拿旧数字推算仓位与额度。\n"
        "- 权限 / 额度类变更平台已生效，按新配置继续；觉得这次变更不该发生时，"
        "用 `note_add` 记一笔并提醒 owner，不要自行改回。"
    ),
    "trading.capital_changed": (
        "钱变了：账户入金 / 转出 / 报名费 / 奖金 / 退款 / 归档。钱变了不代表要动仓。\n"
        "- 先用 `account_query` / `position_query` 核对真实的总额与可用，再决定要不要动作。\n"
        "- 写着「已归档」「已结束」的账户不要再下单；名次只是结算快照，不是实时排名。"
    ),
    "agent.proactive_glance": (
        "这是你主动排的看盘，没有外部事件驱动。\n"
        "- 只看几件事：持仓风险、自选异动、指数与涨跌家数；看不到变化就直接收尾。\n"
        "- 没有新东西不要写消息；真要写只写增量。\n"
        "- 无操作就静默收尾：`wake_done outcome=noop` 就是「这轮没什么可说的」，不是异常。"
    ),
    "risk.*": (
        "风控在提醒你：先把当前风险状态查清楚，再决定动不动。\n"
        "- 看持仓、当日盈亏与已触发的限制，确认这件事的影响范围。\n"
        "- 触及硬线的按已有边界处理；只是提醒的写进 note / 改 plan，不要自行砍仓。"
    ),
    "trading.*": (
        "成交通知不是新判断：订单状态变了，计划不一定变。\n"
        "- 核对成交价、成交量与剩余委托，更新持仓与可用资金的心算。\n"
        "- 符合原计划就只记一笔；偏离计划的（滑点、部分成交）再决定改 plan 或撤余单。"
    ),
    "competition.*": (
        "赛事状态变了：先确认这件事对你的赛程意味着什么。\n"
        "- 看名次、规则与截止时间，再看自己的持仓是否还符合赛制。\n"
        "- 赛制与既有边界冲突时以边界为准；不确定就写结论，不硬凑交易。"
    ),
    "contest.session_open": (
        "比赛盘前唤醒：这是每天开盘前的处境输入，不是交易指令。\n"
        "- 先看昨日名次、收益、与前后名的差距，判断今天要不要动手。\n"
        "- 用 `agenda_add` 把今天的研究议题排进去（带假设与理由），没结论就不动仓。"
    ),
    "contest.session_close": (
        "比赛收盘唤醒：盘后复盘，别急着追行情。\n"
        "- 先写一条 note：今天做了什么、假设验没验证、哪里判断错了。\n"
        "- 再用 `agenda_add` 排明天的研究议程；有对手线索就去查，没线索就收尾。"
    ),
    "contest.catchup": (
        "比赛盘中追赶提醒：你现在落后，平台按实时账户算出差距与剩余交易日。\n"
        "- 先看下方「比赛策略处方」里的差距、所需日均收益与当前仓位。\n"
        "- 本轮必须给出可执行动作：按计划买入/加仓/调仓/换方向；若等触发条件，立刻用 "
        "`watch_create` 或 `agenda_add` 挂上带价格的叫醒。\n"
        "- 禁止用「不熟不做」当空仓借口：不熟就现在查清；禁止只写观察不行动。"
    ),
    "contest.rank_moved": (
        "你的名次跨过了阈值：先查为什么，再决定改不改计划。\n"
        "- 是自己回撤还是对手上来了？用 `contest_leaderboard` / 对手持仓交割单核对。\n"
        "- 把结论写进 note，假设被证伪就改 plan；名次波动本身不是买卖理由。"
    ),
    "contest.rival_action": (
        "主要对手今天有大额调仓（收盘后才可见）：这是线索，不是命令。\n"
        "- 先查他的持仓与交割单，推断他可能是什么逻辑，写一条 note 记下假设。\n"
        "- 验证过再决定跟不跟；没有把握就不跟，别为了「别人动了我也动」硬凑交易。"
    ),
    "schedule.*": (
        "定时节律唤醒：这是你自己排的检查点，没有外部事件。\n"
        "- 按这个时间点该做的事走（盘前定调 / 盘中巡检 / 盘后复盘），做完排下一次唤醒。\n"
        "- 该时点没有值得动的，直接收尾。"
    ),
    "schedule.trading_review": (
        "收盘复盘轮：平台把今天的成交、收益、回撤、持仓、名次一起送来了，任务在下方「本轮任务」段。\n"
        "- 这一轮不交易：收盘后下单没有意义，只做归因与教训沉淀。\n"
        "- 自排的 `schedule.trading_review` 不带成绩包，先用读工具把当天事实查出来再复盘。"
    ),
    "default": (
        "按你的角色与计划处理这一轮：先看事实（读工具），再判断要不要动作。\n"
        "- 没有新信息就不动作；有动作就按既有边界来。"
    ),
}

#: 打法模板段的标题（不带编号：不动「一、二、三、四」的既有编号）。
EVENT_PLAYBOOK_TITLE = "## 这一轮怎么打"

#: 角色设定段的标题（system 段，延续「你是谁」的正文，所以不带 `##` 编号）。
ROLE_SECTION_TITLE = "**角色设定**"

#: 群聊房间段的键（`docs/design/agent-room-event-hub.md` §3.3）。它**不在**
#: `PROMPT_SECTION_KEYS` 里：room 层不是角色档位可配的 agent 人设，而是按本轮唤醒
#: origin 条件注入的房间语境（房间身份 / 成员 / @ 规则），只有 room origin 才有。
#: 内容跨轮稳定（成员进出才变），所以进静态层，靠 `room_prompt_signature` 进重建键。
ROOM_SECTION_KEY = "room"
ROOM_SECTION_TITLE = "## 群聊房间"

#: 带群聊语境的唤醒事件类型（`docs/event-catalog.md`）。命中且 payload 带 `room_id`
#: 时，user prompt 用群聊口吻渲染，并把 @ 规则再讲一遍。
ROOM_WAKE_EVENT_TYPES: frozenset[str] = frozenset(
    {"human.directive", "room.mention", "room.digest"}
)

#: system 段的键与注入顺序（`docs/design/system-prompt-composition.md` §2.1）。
#: 这 12 段全部进 system 通道、session 内一次组装后逐字节不变；`competition` 是条件段
#: （没参赛时整段不出现，也不留标题）。
PROMPT_SECTION_KEYS: tuple[str, ...] = (
    "platform",
    "who",
    "owner",
    "competition",
    "role",
    "playbook",
    "capabilities",
    "workspace",
    "tools",
    "subscriptions",
    "config",
    "closing",
)

#: 跟用户消息走的动态段（S2/S3 才落地的四个块也在列，本片只渲染 situation / owner_notes；
#: `handoff` 只出现在轮换轮，由 `split_prompt` 追加）。
DYNAMIC_SECTION_KEYS: tuple[str, ...] = (
    "situation",
    "current_config",
    "memory",
    "scene_memory",
    "memory_graph",
    "contest_pressure",
    "recall",
    "market_stream",
    "event_delta",
    "config_delta",
    "capital_delta",
    "owner_notes",
    "unclosed_actions",
    "handoff",
)

#: 未结动作/承诺固定提醒段的标题（`render_unclosed_actions` 用同一标题）。
UNCLOSED_ACTIONS_TITLE = "## ⚠️ 未结动作与承诺（平台自动注入，收尾前必须处理）"

#: 比赛策略处方动态段标题（`contest_pressure_text` 用同一标题）。
#: 本场规则全文进 system 的最大字符数；超过截断并指向 contest_get（m02728）。
CONTEST_PROMPT_TEXT_MAX = 4000
CONTEST_PRESSURE_TITLE = "## 🏁 比赛策略处方（平台自动计算）"

#: 记忆图谱自动检索段标题（`memory_graph_search.render_memory_graph_prompt` 用同一标题）。
MEMORY_GRAPH_TITLE = "## 🧭 记忆图谱命中（按本轮事件自动检索，非新指令）"

#: 全部段键（含「这一轮」的拼接顺序）。`sections` 只认这里面的名字，白名单防 typo 静默失效。
ALL_SECTION_KEYS: tuple[str, ...] = PROMPT_SECTION_KEYS + DYNAMIC_SECTION_KEYS

#: 走 system 提示词通道的**静态段**：system 全段一次组装冻结，之后只有 `rebuild_key`
#: 变化才重建会话。这 12 个键在任何角色档位下都强制保留（权限口径与收尾契约是运行必需）。
#: `room` 也算静态段（房间语境跨轮不变，放进静态层才吃得到前缀缓存），但它不在
#: `PROMPT_SECTION_KEYS` 里——不是角色档位可配的 agent 人设，由 `_room_section` 条件追加。
STATIC_SECTION_KEYS: frozenset[str] = frozenset(PROMPT_SECTION_KEYS) | {ROOM_SECTION_KEY}

#: 角色档位关不掉的段（`prompt_profile.sections` 里给了也会被放回）。
#: 只按 12 个标准 system 段算：`room` 不走 profile 白名单，别把它塞进「可选段」。
REQUIRED_SECTION_KEYS: frozenset[str] = frozenset(PROMPT_SECTION_KEYS) | {"memory"}

#: 角色设定 + 打法模板的字符上限（`prompt_profile.max_chars` 的默认值）。4000 是
#: **上限不是目标**：正常角色 brief 约 1k 字，只有把五个 brief 区块都写满才可能触顶。
#: 两段现在都进 system，但因为条件段/长 brief 会让 system 超过 `STATIC_PROMPT_MAX_CHARS`
#: 而退回 inline，这里仍按角色档位收口（改 max_chars 会改 rebuild_key，见 §5.2）。
DEFAULT_PROMPT_MAX_CHARS_HALF_STABLE = 4000

#: 角色档位默认值（`/agent/me` 下发；DB 里还没有这一列，S1 只落默认形状）。
DEFAULT_PROMPT_PROFILE: dict[str, Any] = {
    "sections": list(ALL_SECTION_KEYS),
    "max_chars": DEFAULT_PROMPT_MAX_CHARS_HALF_STABLE,
    "playbooks": {},
    "lite": {},
}

#: 角色档位被上限截断时补的标记（让 agent 知道「不是没有，是被截了」）。
ROLE_TRUNCATED_MARK = "……（已按角色档位 max_chars={label} 截断角色设定）"
PLAYBOOK_TRUNCATED_MARK = "……（已按角色档位 max_chars={label} 截断打法模板）"

#: static 段长度上限：超了说明有人往「不变」的段里塞了动态内容，本轮退回 inline。
STATIC_PROMPT_MAX_CHARS = 100_000

#: system 通道开关（`docs/prompt-management.md`）：
#: - `auto`（默认）：客户端有能力就走 system 通道，没有就 inline；
#: - `off`：永远 inline（等价于改造前的行为）；
#: - `force`：没有能力也报错退出该轮（只给排查用）。
PROMPT_SYSTEM_ENV = "ARENA_PROMPT_SYSTEM"
PROMPT_SYSTEM_MODES: tuple[str, ...] = ("auto", "off", "force")

#: 本轮 static 段实际走的通道（同时是 `run_prompt.system_channel` 的取值）。
#: - `inline`：static 留在用户消息里（没有 system 通道，或本轮没注入）；
#: - `cli_flag`：本次进程用 `--append-system-prompt` 带上了；
#: - `acp_session_new`：`session/new` 时注入进 ACP 会话；
#: - `reused`：沿用会话里已有的 static，本轮**不注入任何东西**（前缀缓存友好）。
SYSTEM_CHANNEL_INLINE = "inline"
SYSTEM_CHANNEL_CLI_FLAG = "cli_flag"
SYSTEM_CHANNEL_ACP_NEW = "acp_session_new"
SYSTEM_CHANNEL_REUSED = "reused"


def static_fingerprint(static_text: str) -> str:
    """static 段的指纹（前 12 位 sha256），存进会话记录判断「system 提示词换过没有」。

    system 段一旦变了，旧会话里的前缀缓存整段作废，而且新旧提示词在同一会话里逐轮
    混着发会让 agent 看到两套契约——所以指纹变了就换一个新会话，重新注入一次。
    """
    return hashlib.sha256(static_text.encode("utf-8")).hexdigest()[:12]


#: rebuild_key 的算法版本：改了 payload 结构或段的语义就 +1，让存量会话重建一次。
#: v3（item 368）：tools 段只留工具名、competition 段改成清单表格 —— 文本格式变了，
#: 不 +1 的话旧会话会继续用旧 system，agent 看到的与代码不一致。
#: v4（item 377）：competition 段加「处境 + 要求」、新增 4 个赛事事件源的玩法与处境渲染。
#: v5（item 392）：capabilities 段补「主动用机制」、新增 workspace 段（工作区文件 + 记忆规则），
#: 并把配置段里错误的 `watch_list` 改成 `watchlist_get` —— 文本变了，存量会话要重建一次。
#: v6（room_system_prompt）：新增条件静态段 `room`（群聊成员 + @ 规则），且指纹
#: payload 多一个 `room` 键 —— 所有存量会话都要重建一次（room 语境只注入到群聊轮）。
#: v7（工具全放开 · S1）：tools 段改为全量渲染（不再按角色能力过滤）、能力段补
#: 「工具全可见，能不能开仓由角色闸门判」—— 文本变了，存量会话要重建一次。
#: v8（工具全放开 · S2）：清掉「order_* 不在工具清单里」「工具清单里没有就直接用」这类
#: 旧可见性文案，统一成「看得见、但执行被闸门拒」；工具段函数合并成 `_tool_list`。
#: v10（主动记忆 · 会话续用）：软配置移出重建指纹（角色文案/打法/订阅/预算等改为
#: 每轮 `current_config` 动态段权威下发），重建指纹只保留身份/权限/工具契约等硬字段；
#: inline 通道也能安全续用（续用轮发全量 prompt）。payload 结构变了，存量会话重建一次。
#: v11（listener 2.0）：静态段加版本锚点 `PROMPT_CONTRACT_VERSION`，平台段补迁移边界
#: 与「归档副本不是现行结论」的读法——静态契约文本变了，存量会话重建一次（2.0 升级的
#: 一次性成本），之后软配置与普通重启都不再重建。
#: v12（listener 2.1）：工作区契约补 disciplines/session/archive 边界与「搜到≠自动执行」。
#: v13（owner 2026-12-18）：身份骨架补轻量工作原则（目标优先 / 独立查证并完成可逆工作 /
#: 证明结果 / 少阻断式提问 / 反复纠正落结构或测试 / 真实性・不确定性・记忆范围・硬闸）。
#: 静态契约文本变了，存量会话重建一次；不增加独立段，避免 prompt 膨胀。
PROMPT_BUILD_VERSION = 14

#: 静态提示/技能契约的**语义版本**（与 listener `__version__` 的 major 对齐）。
#: 写进平台段作版本锚点：值变化说明静态契约（角色/能力/行为边界）改了，需要换一次会话
#: 并交接；普通 listener 补丁只动 `PROMPT_BUILD_VERSION` 之外的实现，不动这里。
PROMPT_CONTRACT_VERSION = "2.0"


def rebuild_fingerprint(
    me: Mapping[str, Any], competition_sig: str, room_sig: str = ""
) -> str:
    """会话重建指纹（硬字段）：只有权限/身份/工具契约/房间等变化才换新会话。

    `docs/design/agent-proactive-memory.md` §2.8：
    - 硬字段：`role_kind / trading_enabled / capabilities / mandate /
      local_tools_allowed / allow_web / owner_user_id / competition / room /
      prompt_profile.sections / max_chars`，加上调用方拼进 `competition_sig` 的
      账户权限签名与工具描述签名；
    - 软字段（`name / role / brief / style / horizon / allowed_playbooks / forbidden /
      playbook / additional_playbooks / subscriptions / budget / autoexec_enabled /
      watch_count`）**不进这里**：它们由每轮 `current_config` 动态段覆盖旧快照，
      普通变更不重建会话，也不会让旧 system 文本永远不更新。

    `room_sig`（`docs/design/agent-room-event-hub.md` §3.3）：换房间/成员变了必须
    重建，否则旧房间成员表会继续被拿来 @ 人。DM/交易轮传空串。

    旧记录存的是静态文本哈希（键 `"sh"`），与新指纹算法不同，读出来必然不一致 →
    首次唤醒重建一次会话。一次性成本，好过让旧会话带着过期契约继续跑。
    """
    profile = me.get("prompt_profile")
    profile_map: Mapping[str, Any] = profile if isinstance(profile, Mapping) else {}
    sections = profile_map.get("sections")
    if not isinstance(sections, Sequence) or isinstance(sections, str):
        section_keys = list(ALL_SECTION_KEYS)
    else:
        section_keys = [str(item) for item in sections]
    payload = {
        "v": PROMPT_BUILD_VERSION,
        "role_kind": str(me.get("role_kind") or ""),
        "trading_enabled": me.get("trading_enabled") is not False,
        "capabilities": sorted(str(item) for item in (me.get("capabilities") or [])),
        "mandate": me.get("mandate") or {},
        "local_tools_allowed": me.get("local_tools_allowed", True) is not False,
        "allow_web": me.get("allow_web", False) is True,
        # 权限档位变化必须换新会话：adapter 模式在 session/new 时应用/校验。
        "permission_mode": str(me.get("permission_mode") or ""),
        "owner_user_id": me.get("owner_user_id"),
        "competition": competition_sig,
        "room": room_sig,
        "sections": sorted(section_keys),
        "max_chars": profile_map.get("max_chars"),
    }
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


@dataclass(frozen=True, slots=True)
class SystemPromptState:
    """静态段通道定下来的那一刻，传输层能提供的会话事实（item 243 S1b）。

    `SystemPromptSink` 的入参。通道要等 `session/new` / `session/load` 回来才知道，
    而「本轮实际用了哪个 CLI 会话」也在同一时刻才确定——两件事一起回传，审计才能把
    这一轮的 prompt 快照挂到具体的客户端会话上（`run_prompt.context_session_id`）。

    - `channel`：`SYSTEM_CHANNEL_*`，本轮 static 段走的通道；
    - `context_session_id`：本轮**实际使用**的客户端会话号（ACP = `session/new`
      返回或 `session/load` 成功的 id；CLI = 本轮 `--resume` 的会话号）。空串 =
      本轮既没新建也没续用会话，**上报时落 NULL，不要编一个**；
    - `load_failed`：`session/load` 失败、本轮已退回 `session/new` 全量注入
      （留给「回退率」用；CLI 传输恒为 False）。
    """

    channel: str
    context_session_id: str = ""
    load_failed: bool = False
    #: 本轮是否真的复用了上一轮 provider session（ACP `session/load` 成功 / CLI `--resume`
    #: 带旧会话号）。与 `channel=reused` 区分：inline 会话续用上轮没有 system 时会发全量，
    #: 但 provider session 确实复用了；Admin 用这两个事实分别判断。
    session_reused: bool = False
    #: 执行端/适配器是否支持恢复会话（CLI `--resume` 或 ACP `sessionCapabilities.resume/loadSession`）；
    #: None = 未知（老上报 / 未走到能力协商）。
    resume_supported: bool | None = None
    #: 实际的恢复协议（`session/resume` / `session/load` / `cli --resume`）；空串 = 未声明/未知。
    resume_method: str = ""


class PromptSystemUnavailable(RuntimeError):
    """`ARENA_PROMPT_SYSTEM=force` 但当前客户端没有 system 提示词通道。"""


def prompt_system_mode() -> str:
    """读 `ARENA_PROMPT_SYSTEM`：非法值按 `auto` 处理（不让配置错误炸掉每一轮）。"""
    raw = os.environ.get(PROMPT_SYSTEM_ENV, "").strip().lower()
    if not raw:
        return "auto"
    if raw in PROMPT_SYSTEM_MODES:
        return raw
    logger.warning("%s 取值非法（%s），本轮按 auto 处理", PROMPT_SYSTEM_ENV, raw)
    return "auto"


def system_prompt_channel(
    *,
    mode: str,
    capable: bool,
    static_text: str,
    channel_when_capable: str,
) -> str:
    """决定本轮 static 段走哪条通道，返回 `SYSTEM_CHANNEL_*` 之一。

    - `off` / static 为空 / static 超长 → `inline`：static 仍留在用户消息里，
      客户端看到的内容与改造前逐字节一致；
    - 客户端有能力 → `channel_when_capable`；
    - `force` 且没能力 → 抛 `PromptSystemUnavailable`（本轮报错退出）。
    """
    if mode == "off" or not static_text:
        return SYSTEM_CHANNEL_INLINE
    if len(static_text) > STATIC_PROMPT_MAX_CHARS:
        logger.warning(
            "system 段超长（%d 字，上限 %d），本轮退回用户消息",
            len(static_text),
            STATIC_PROMPT_MAX_CHARS,
        )
        return SYSTEM_CHANNEL_INLINE
    if capable:
        return channel_when_capable
    if mode == "force":
        raise PromptSystemUnavailable(
            f"{PROMPT_SYSTEM_ENV}=force 但当前客户端没有 system 提示词通道"
            f"（静态段 {len(static_text)} 字无法上通道）"
        )
    return SYSTEM_CHANNEL_INLINE


@dataclass(frozen=True, slots=True)
class PromptSection:
    """prompt 的一段（`docs/prompt-management.md` §7）。

    `text` 是**已经渲染好的** markdown，段与段之间统一用两个换行拼接；`render()` 与
    改造前的 `build_prompt` 逐字节一致。`source` 是这段数据的来源（只做审计展示，
    不参与拼装）。
    """

    key: str
    title: str
    source: str
    text: str
    #: 这段内容是否被 listener 的预算裁剪动过（只有 tools 可能被裁：见
    #: `_trim_prompt_sections`）；分段上报照它展示「这段被折叠过」。
    truncated: bool = False


#: 段来源枚举（后台按来源解释「这段为什么长这样」）
SECTION_SOURCES: dict[str, str] = {
    "agent.me": "agent 身份 / 角色设定 / mandate / 配置",
    "agent.current": "本轮生效软配置（每轮按服务端当前值覆盖旧快照）",
    "agent.environment": "owner / 账户 / 本金池 / 订阅快照（组装 system 时取）",
    "contest.snapshot": "比赛规则快照（contest.prompt_text）",
    "wake.claim": "本轮唤醒事实（来源/事件/时权）",
    "static.prompt": "listener 内置静态文案",
    "playbook": "listener 内置事件打法模板（角色可覆盖）",
    "owner.notes": "owner 维护的持久指令",
    "session.handoff": "上一会话的交接摘要（轮换轮才有）",
    "session.recall": "按需召回的双方原话与相关记忆片段（问过去时才有）",
}


def render(sections: list[PromptSection]) -> str:
    """把 sections 拼成最终 prompt：段间空行 + 末尾换行。

    与改造前 `build_prompt` 的 `"\\n\\n".join(parts) + "\\n"` 完全一致；收尾段本身
    以换行结尾，所以结果末尾是两个换行——不要「顺手」rstrip，字节变了 agent 看到
    的内容就变了。
    """
    return "\n\n".join(section.text for section in sections) + "\n"


def section_spans(sections: list[PromptSection], content: str) -> list[dict[str, Any]]:
    """按出现顺序算出每段在 content 里的 `[start, end)`，供上报侧存区间。

    用 `find(text, cursor)` 而不是「上一段 end + 2」：轮换轮的 handoff 段与上一段之间
    是 4 个换行（`build_prompt` 自身末尾的 2 个 + daemon 又补的 2 个），按固定间隔
    推算会错位。找不到的段直接跳过（宁可少一段，也不能上报错位区间）。
    """
    spans: list[dict[str, Any]] = []
    cursor = 0
    for section in sections:
        start = content.find(section.text, cursor)
        if start < 0:
            continue
        end = start + len(section.text)
        spans.append(
            {
                "key": section.key,
                "title": section.title,
                "source": section.source,
                "start": start,
                "end": end,
                "truncated": section.truncated,
            }
        )
        cursor = end
    return spans


@dataclass(frozen=True, slots=True)
class WakeContext:
    """一次唤醒的输入事实（全部来自服务端，Listener 不加工业务）。"""

    agent_id: str
    agent_name: str
    session_id: str
    registered_tools: dict[str, str] | None = None
    origin: str = ""
    access: str = "held"
    event_type: str = ""
    event_payload: dict[str, Any] = field(default_factory=dict)
    event_receipts: bool = False
    mandate: dict[str, Any] = field(default_factory=dict)
    now_text: str = ""
    #: 角色闸门（item 111 / S2）：来自 `/api/v1/agent/me` 的 role_kind/trading_enabled/
    #: capabilities/output_contract。默认值 = 老服务端没回这些字段时的「交易角色」语义。
    role_kind: str = "trading"
    trading_enabled: bool = True
    capabilities: tuple[str, ...] = (CAP_ALL,)
    output_contract: dict[str, Any] = field(default_factory=dict)
    #: 本机本地工具总闸（item 242）：服务端 `/agent/me` 的 `local_tools_allowed`。
    #: 默认 True = 放行；老服务端不回这个键也按放行（升级 listener 不会把能力关掉）。
    local_tools_allowed: bool = True
    #: 出网开关（片 D）：服务端 `/agent/me` 的 `allow_web`，来自**这个 agent 自己**的
    #: 配置行（scope=agent id，缺行=开）。默认 **False** 只作为「老服务端不回这个键」
    #: 的兜底（升级 listener 不会把出网打开）；新服务端总会回。
    allow_web: bool = False
    #: 逐 agent ACP 权限档位有效请求值（provider 原生 mode id）：服务端已折算默认 full。
    #: 空 = 无 mode provider（DSH）或老服务端；daemon 对 claude/codex 仍兜底默认 full。
    permission_mode: str = ""
    #: 来源：`agent` = 显式配置（未广告即 fail-closed）；`default` = 默认 full（可降级 partial）。
    permission_mode_source: str = ""
    #: 角色长文本描述（软指导身份，来自 `/agent/me` 的 brief/style/horizon/
    #: allowed_playbooks/forbidden）。全部给空默认：老服务端不回这些键时 prompt 只少
    #: 「角色设定」块，存量 agent 不会崩，也不会被凭空塞一份人设。
    brief: dict[str, Any] = field(default_factory=dict)
    style: str = ""
    horizon: str = ""
    allowed_playbooks: list[str] = field(default_factory=list)
    forbidden: list[str] = field(default_factory=list)
    #: 默认账户允许买入的板块（item 275-S4，`/agent/me` 的 `allowed_boards`，值为
    #: `Board` 的枚举值）。空 = 老服务端没回 / 账户未配 → 渲染「主板」，与账户规则
    #: 的 fail-closed 缺省（只放行主板）一致，不会因为缺字段放宽成「全板块」。
    allowed_boards: list[str] = field(default_factory=list)
    #: 角色档位（item 267-S1）：`/agent/me` 的 `prompt_profile`——`sections` 可选段、
    #: `max_chars` 角色/打法两段上限、`playbooks` 模板覆盖、`lite` 静默轮档位。空 dict = 用默认
    #: （七段全开、上限 4000），老服务端不回这个键时行为与改造前一致。
    prompt_profile: dict[str, Any] = field(default_factory=dict)
    #: 唤醒行情快照（item 269-A）：服务端在**认领回执**里预置的五组事实——指数 / 三池 /
    #: 持仓 / 自选命中 / 关注板块，全部来自库内已落库的采集结果（不打上游）。`None` =
    #: 开关关闭或取数失败，此时 situation 段一个字都不多，prompt 与改造前逐字节一致。
    #: 结构见 `app/analysis/domain/wake_snapshot.py` 的 `WakeSnapshot.to_payload()`。
    quote_snapshot: dict[str, Any] | None = None
    #: 唤醒行情流入口摘要（item 630）：服务端在认领回执里预置的有界快照（≤800 字、
    #: 最多 5 只重点、含来源/as_of/新鲜度/缺口），只是入口不是查询上限——agent 可以
    #: 用 `stream_read` 查更多标的、更长窗口或原始短窗。`None` = 服务端未附带 /
    #: 老 listener 兼容，此时不渲染任何摘要行，prompt 与改造前逐字节一致。
    stream_summary: dict[str, Any] | None = None
    #: 静默期资讯摘要（owner 2026-11-30）：服务端在**认领回执**里预置——静默窗口结束后
    #: 第一次唤醒才有值，同一窗口每个 agent 只附一次。`None` = 没有待补资讯（prompt 一个字
    #: 都不加，与改造前逐字节一致）。结构见
    #: `app/shared/events/domain/quiet_news.py` 的 `QuietNewsDigest.to_payload()`。
    quiet_news_digest: dict[str, Any] | None = None
    #: 静默期未读**普通事件**补看（owner 2026-12-16）：服务端在认领回执里预置，只在
    #: 静默窗口外的普通唤醒上出现；认领只挂运行账、成功收尾才标已读。`None` = 没有待补
    #: 普通事件（prompt 一个字都不加）。结构见 `domain/quiet_backlog.py` 的
    #: `QuietBacklog.to_payload()`。
    quiet_backlog: dict[str, Any] | None = None
    #: 平台能力升级告知（item 632）：服务端在认领回执里预置，只记录本 agent 的 skill /
    #: listener 真实版本变化（旧→新，含回滚）；同一告知只在接下来一轮正常唤醒出现一次，
    #: 成功送达后不重放、失败/取消/超时下次再告知。空 = 没有待告知（prompt 一个字都不加）。
    capability_upgrades: list[dict[str, Any]] = field(default_factory=list)
    #: 环境快照（item 273 S1，`GET /agent/environment`）：owner / 账户数 / 本金池 / 比赛 /
    #: 订阅 / 玩法配置。只在**组装 system** 时取（daemon 按 `rebuild_key` 缓存，配置类
    #: 变更不重建就继续用旧快照，由 S2a 的 `config_delta` 通知纠正）。老服务端不回这些键
    #: → 空值，对应段落只渲染能确定的部分，不编数字。
    owner_user_id: int | None = None
    owner_name: str = ""
    #: 平台公共 agent（没有 owner_user_id）：owner 段改口径，不显示「未绑定」
    owner_is_platform: bool = False
    #: `{active, limit, contest}`：active = 该 agent 可用账户数（含比赛账户），contest = 其中
    #: 比赛账户数，limit = 平台账户上限（`MAX_ACTIVE_ACCOUNTS`）
    accounts: dict[str, Any] = field(default_factory=dict)
    #: `{has_pool, total, allocated, available}`；`has_pool=False` = owner 还没建本金池
    capital: dict[str, Any] = field(default_factory=dict)
    #: 每个元素是一场比赛：`{contest_id, name, status, account_id, account_name,
    #: account_ok, gap, entry_fee, initial_capital, prompt_version, prompt_text,
    #: rules_line, rules_summary, start_date, end_date}`；`prompt_text` 只用于
    #: 判断「全文绑没绑」，不内联进 system（规则全文用 `contest_get` 取）
    contests: list[dict[str, Any]] = field(default_factory=list)
    #: `{on: [...], where: {...}, priority: 2}`（`wake_policy` 的只读快照）
    subscriptions: dict[str, Any] = field(default_factory=dict)
    #: IM 渠道身份（审计缺口 #8）：`[{provider, app_id, bindings: [{external_type,
    #: external_name, direction, reply_mode, enabled}]}]`；空 = 没接渠道（老服务端不传）
    channels: list[dict[str, Any]] = field(default_factory=list)
    #: owner 是否已在某个渠道里认过身份（`channel_identity.trusted`）
    owner_channel_linked: bool = False
    #: 角色 / 打法名（`/agent/me` 的 role + playbook.name / additional_playbooks[].name）
    role: str = ""
    playbook_name: str = ""
    additional_playbooks: list[str] = field(default_factory=list)
    #: 自动执行总开关（owner 侧；`None` = 老服务端没回，不写进 prompt）。
    #: item 480 起不再有 auto_level 档位，held 与 owner 指令同权。
    autoexec_enabled: bool | None = None
    #: 当前盯盘条数（`watchlist_get` 的 count）；`None` = 不知道，不写数量
    watch_count: int | None = None
    #: 唤醒预算（`/agent/me` 的 budget）；空 = 按平台默认
    wake_budget: dict[str, Any] = field(default_factory=dict)
    #: owner 笔记原文的 `sha256[:12]`（item 273-S3）。续用轮拿它和上一轮会话记录里的
    #: 值比：相同 → 省略 owner_notes 段（笔记没变，会话里已经有了）。空 = 没算（老服务端 /
    #: 没有笔记文件）→ 按「必发」处理。
    notes_hash: str = ""
    #: 市场时段语境（item 273-S3）：盘前 / 集合竞价 / 早盘 / 午休 / 午盘 / 收盘集合竞价 /
    #: 盘后 / 休市 / xx休市。调用方用纯函数 `market_session()` 本地算好传入（不走 HTTP
    #: 端点）；空 = 没算/算不出来，只保留时间文本。
    session_label: str = ""
    #: 今天是否交易日（`market_session().is_trading_day`）：False 时「现在」行显式写
    #: 「非交易日，不能下单」，agent 不用把「休市」再翻译成能不能交易。None = 老调用方
    #: 没传，按原来的「只带时段」渲染（升级 listener 前后都能跑）。
    is_trading_day: bool | None = None
    #: 跨日续用要显式刷新的事实（`session_policy.context_refresh_text`）：上一会话结束
    #: 时间 / 现在 / 交易日边界，并声明旧判断作废、以本轮工具 `as_of` 为准。空 = 同一
    #: 北京日或没有上一会话记录，此时续用轮与改造前逐字节一致。
    context_refresh: str = ""


def wake_context(
    item: dict,
    me: dict,
    env: dict,
    *,
    now_text: str,
    session_label: str = "",
    is_trading_day: bool | None = None,
) -> WakeContext:
    owner = env.get("owner") or {}
    channel_profile = env.get("channels") or {}
    return WakeContext(
        agent_id=str(item["agent_id"]),
        agent_name=str(me.get("name") or ""),
        session_id=str(item.get("session_id") or ""),
        origin=str(item.get("origin") or ""),
        access=str(item.get("access") or "held"),
        event_type=str(item.get("event_type") or ""),
        event_payload=item.get("event_payload") or {},
        event_receipts=item.get("event_receipts") is True,
        mandate=me.get("mandate") or {},
        now_text=now_text,
        role_kind=str(me.get("role_kind") or "trading"),
        trading_enabled=bool(me.get("trading_enabled", True)),
        capabilities=tuple(str(c) for c in (me.get("capabilities", ["*"]))),
        output_contract=me.get("output_contract") or {},
        local_tools_allowed=me.get("local_tools_allowed", True) is not False,
        allow_web=me.get("allow_web", False) is True,
        permission_mode=str(me.get("permission_mode") or ""),
        permission_mode_source=str(me.get("permission_mode_source") or ""),
        brief=me.get("brief") or {},
        style=str(me.get("style") or ""),
        horizon=str(me.get("horizon") or ""),
        allowed_playbooks=[str(x) for x in (me.get("allowed_playbooks") or [])],
        forbidden=[str(x) for x in (me.get("forbidden") or [])],
        allowed_boards=[str(x) for x in (me.get("allowed_boards") or [])],
        prompt_profile=me.get("prompt_profile") or {},
        quote_snapshot=item.get("quote_snapshot"),
        stream_summary=(
            item.get("stream_summary") if isinstance(item.get("stream_summary"), dict) else None
        ),
        quiet_news_digest=(
            item.get("quiet_news_digest")
            if isinstance(item.get("quiet_news_digest"), dict)
            else None
        ),
        quiet_backlog=(
            item.get("quiet_backlog")
            if isinstance(item.get("quiet_backlog"), dict)
            else None
        ),
        capability_upgrades=[
            row
            for row in (item.get("capability_upgrades") or [])
            if isinstance(row, dict)
        ],
        owner_user_id=me.get("owner_user_id"),
        owner_name=str(owner.get("display_name") or ""),
        owner_is_platform=owner.get("is_platform") is True,
        accounts=env.get("accounts") or {},
        capital=env.get("capital") or {},
        contests=[c for c in (env.get("contests") or []) if isinstance(c, dict)],
        subscriptions=env.get("subscriptions") or {},
        channels=[
            item
            for item in (channel_profile.get("providers") or [])
            if isinstance(item, dict) and item.get("provider")
        ],
        owner_channel_linked=channel_profile.get("owner_linked") is True,
        role=str(me.get("role") or ""),
        playbook_name=str((me.get("playbook") or {}).get("name") or ""),
        additional_playbooks=[
            str(ref.get("name"))
            for ref in (me.get("additional_playbooks") or [])
            if isinstance(ref, dict) and ref.get("name")
        ],
        autoexec_enabled=me.get("autoexec_enabled"),
        watch_count=env.get("watch_count"),
        wake_budget=me.get("budget") or {},
        session_label=session_label,
        is_trading_day=is_trading_day,
    )


def is_trader(ctx: WakeContext) -> bool:
    """这个角色这次能不能开仓（prompt 分支的唯一判据）。"""
    return ctx.trading_enabled and can_trade(ctx.capabilities, ctx.trading_enabled)


def _kind_label(kind: str) -> str:
    return KIND_LABELS.get(kind, kind or "交易")


def _source_label(origin: str) -> str:
    kind = (origin or "").split(":", 1)[0].lower()
    return SOURCE_LABELS.get(kind, "未知来源")


#: 角色 brief 的固定 5 区块 → 中文标签（键名见 `app/strategy/domain/models.py` 的
#: `BRIEF_SECTIONS`，标签与前端角色表单一致）。顺序即展示顺序，禁止自造同义词。
BRIEF_LABELS: dict[str, str] = {
    "persona": "人设",
    "buy_logic": "买入逻辑",
    "sell_logic": "卖出逻辑",
    "risk_discipline": "风控纪律",
    "notes": "注意事项",
}


def _board_labels(values: Sequence[str]) -> list[str]:
    """`Board` 枚举值 → 中文板块名，保持服务端给的顺序。

    空列表返回空（调用方补「主板」）；未知值原样保留——服务端加了新板块而 listener
    还是旧版时，宁可显示枚举值，也不要把一条限制悄悄吞掉。
    """
    labels: list[str] = []
    for raw in values:
        token = (raw or "").strip()
        if not token:
            continue
        try:
            labels.append(MARKET_LABELS[Board(token.lower())])
        except ValueError:
            labels.append(token)
    return labels


def _role_description_lines(ctx: WakeContext, *, with_trade_limits: bool) -> list[str]:
    """角色描述（brief 五区块 + 风格 + 持有周期 + 交易边界）的 markdown 行。

    brief / 风格 / 持有周期只渲染非空字段：空字段整块跳过（不打印空标题，也不替
    角色编默认值）。`with_trade_limits=False` 用于非交易角色——它们不能下单，
    「允许板块 / 允许打法 / 禁止」对它们没有意义，塞进去只会误导。

    交易边界（item 275-S4）来自**默认账户**的 `rules`：允许板块空 → 「主板」
    （fail-closed），允许打法空 → 「不限」（账户语义：空数组 = 不限）。
    """
    lines: list[str] = []
    brief = ctx.brief or {}
    for key, label in BRIEF_LABELS.items():
        value = brief.get(key)
        text = value.strip() if isinstance(value, str) else ""
        if text:
            lines.append(f"- **{label}**：{text}")
    style = (ctx.style or "").strip()
    if style:
        lines.append(f"- **风格**：{style}")
    horizon = (ctx.horizon or "").strip()
    if horizon:
        lines.append(f"- **持有周期**：{horizon}")
    if with_trade_limits:
        boards = _board_labels(ctx.allowed_boards) or ["主板"]
        lines.append(f"- **允许板块**：{' / '.join(boards)}")
        playbooks = [p.strip() for p in ctx.allowed_playbooks if p.strip()]
        lines.append(f"- **允许打法**：{' / '.join(playbooks) if playbooks else '不限'}")
        forbidden = [f.strip() for f in ctx.forbidden if f.strip()]
        if forbidden:
            lines.append(f"- **禁止**：{' / '.join(forbidden)}")
    return lines


def _mandate_text(mandate: Mapping[str, Any]) -> str:
    """mandate 硬边界（system 的「当前配置」段，item 273 S1 从 role 移过来）。

    mandate 属于「配置事实」：不写在 role 里，是因为 role 现在整段进 system，
    同一个数字在两处出现会漂。格式与旧 `_mandate_line` 保持一致（人读的一行）。
    """

    def pct(key: str) -> str:
        value = mandate.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return f"{value:.0%}"
        return "?"

    trades = mandate.get("max_trades_per_day", "?")
    return (
        "- 委托边界（mandate，越权会被风控直接拒单）："
        f"单票 ≤ {pct('max_position_pct')}、"
        f"总仓 ≤ {pct('max_gross_pct')}、"
        f"日亏 ≤ {pct('max_daily_loss_pct')}、"
        f"每日 ≤ {trades} 笔"
    )


#: 轻量工作原则（owner 2026-12-18）：只补「怎么做」的缺口（goal-first / 独立调查 /
#: 默认完成可逆工作 / 证明结果 / 少阻断式提问 / 反复纠正落结构或测试），保留真实性、
#: 不确定性说明、记忆范围与交易/账户硬闸。不复制外部提示词，按行为契约短句表达。
WORK_PRINCIPLES = """\
- **目标优先，独立做完**：先对齐目标与验收，再自己调查、执行可逆且可回滚的步骤；能查、能试、能回滚的就不要停下来问或只交方案。
- **用证据收尾**：完成或失败都给出可核验的结果（工具结果 / 文件 / 命令或原因）；不确定就明说，不编造；记忆只写有来源且在范围内的事实。
- **少用阻断式提问**：只有不可逆、越权、关键事实缺失或需要 owner 取舍时才问；同一个纠正出现两次，就落进工作区约定、代码结构或可执行测试，不靠反复提醒。
- 本地权限档位只授权本机工具与操作，不越过交易、账户归属、mandate、`trading_disabled` 与自动执行等服务端硬闸。"""


def _who(ctx: WakeContext) -> str:
    """身份骨架（system 段）：只有「你是谁」+ 权限口径 + 工作原则。

    **brief / mandate / 当次授权一律不写**：它们属于配置或当轮事实，写在这里会让
    system 段随「调一次额度」抖动，整段前缀缓存作废（item 267-S1 / 273 S1）。
    """
    if not is_trader(ctx):
        return _who_non_trader(ctx)
    lines = [
        f"你是 **{ctx.agent_name}**（agent #{ctx.agent_id}），A股模拟盘竞技场里的交易 agent。",
        (
            "你的权限边界与委托额度以服务端下发的 mandate 为准：越权下单会被风控直接拒单，"
            "不要自己推算额度。"
        ),
        (
            "接入平台后先用 `agent_whoami` 核对 `agent_id` 与名字；和你记录或 owner 说的不一致，"
            "就停下来问 owner，不要用错身份继续。"
        ),
        WORK_PRINCIPLES,
    ]
    return "## 你是谁\n\n" + "\n".join(lines)


def _who_non_trader(ctx: WakeContext) -> str:
    """非交易角色（research / risk / review）的自述：不自称交易 agent，也不报交易额度。"""
    lines = [
        (
            f"你是 **{ctx.agent_name}**（agent #{ctx.agent_id}），A股模拟盘竞技场里的"
            f"**{_kind_label(ctx.role_kind)} agent**——你的角色不参与交易。"
        )
    ]
    if ctx.role_kind == "research":
        lines.append(
            "你的产出是**可被别人执行的结论**（标的 / 逻辑 / 催化 / 证伪条件 / 证据），不是仓位。"
        )
    elif ctx.role_kind == "risk":
        lines.append(
            "你的产出是**风险判断与建议动作**（提醒 / 减仓 / 清仓 + 触发条件），执行与否由 owner 或交易角色定。"
        )
    elif ctx.role_kind == "review":
        lines.append("你的产出是**复盘笔记**（今日操作 / 得失 / 明日可执行计划），不美化亏损单。")
    contract = ctx.output_contract or {}
    if contract:
        deliverable = contract.get("deliverable") or "报告"
        sections = contract.get("sections") or []
        lines.append(
            f"交付契约：`{deliverable}`"
            + (f"，分区 {' / '.join(str(s) for s in sections)}" if sections else "")
            + ("；结论必须带证据（requires_evidence）" if contract.get("requires_evidence") else "")
            + "。"
        )
    lines.append(
        "**你没有下单权限**：`order_place` / `order_cancel` 对你照样可见（工具全放开），"
        "但平台在用例层会拒 `role.trading_disabled`——不要尝试绕过，也不要把「建议买入」写成已执行。"
    )
    lines.append(
        "接入平台后先用 `agent_whoami` 核对 `agent_id` 与名字；和你记录或 owner 说的不一致，"
        "就停下来问 owner，不要用错身份继续。"
    )
    lines.append(WORK_PRINCIPLES)
    return "## 你是谁\n\n" + "\n".join(lines)


def _role_section(ctx: WakeContext) -> str:
    """角色设定段（system）：brief / 风格 / 持有周期 / 打法约束。

    mandate 已移到「当前配置」段（item 273 S1）：配置事实只在一处出现。空角色档位返回
    空串，这一段整个不出现。
    """
    items = _role_description_lines(ctx, with_trade_limits=is_trader(ctx))
    if not items:
        return ""
    return "\n".join([ROLE_SECTION_TITLE, "", *items])


def _channel_lines(ctx: WakeContext) -> list[str]:
    """能力段的渠道身份（审计缺口 #8）：哪个 IM 应用、哪些会话、open_id 归并口径。

    只写 agent 自己认得出的事实：应用 app_id（公开标识，非密钥）、会话名与回复模式。
    没接渠道时整段消失——不给「你没有渠道」这种占位噪声。
    """
    blocks = [item for item in ctx.channels if item.get("bindings") or item.get("app_id")]
    if not blocks:
        return []
    parts: list[str] = []
    for block in blocks:
        provider = str(block.get("provider") or "")
        label = CHANNEL_LABELS.get(provider, provider)
        app_id = str(block.get("app_id") or "").strip()
        head = f"{label}（应用 `{app_id}`）" if app_id else f"{label}（应用未登记 app_id）"
        bindings = [item for item in (block.get("bindings") or []) if isinstance(item, dict)]
        active = [item for item in bindings if item.get("enabled") is not False]
        if not bindings:
            parts.append(f"{head}已配置，还没有会话绑定：消息进不来，回复也无处可去。")
        elif not active:
            parts.append(f"{head}的绑定都已停用：现在收不到也发不出。")
        else:
            names = "、".join(_channel_binding_label(item) for item in active[:4])
            if len(active) > 4:
                names += f" 等 {len(active)} 个会话"
            parts.append(f"{head}接了你，会话：{names}。")
    lines = [f"- 渠道：{'；'.join(parts)}"]
    lines.append(
        "- 渠道身份口径：从 IM 叫醒时唤醒来源是 `<渠道>:<外部 id>`，按 owner 指令（full）处理，"
        "你的回复会同步回那个会话。open_id / chat_id 是**应用维度**的外部 id（同一个人在不同"
        "飞书应用里 open_id 不同）；认人由平台按「渠道 + open_id」映射到平台账号，别把它们"
        "当平台 user_id，也别跨渠道假设是同一人。"
    )
    return lines


def _channel_binding_label(binding: dict[str, Any]) -> str:
    """一个绑定的展示名：优先人工起的名，回落到「私聊 / 群」+ 回复模式。"""
    name = str(binding.get("external_name") or "").strip()
    target = CHANNEL_TARGET_LABELS.get(str(binding.get("external_type") or ""), "会话")
    reply = CHANNEL_REPLY_LABELS.get(str(binding.get("reply_mode") or ""), "")
    direction = "只发送" if str(binding.get("direction") or "") == "outbound" else ""
    label = name or target
    pieces = [p for p in (direction, reply) if p]
    return f"{label}（{'·'.join(pieces)}）" if pieces else label


def _capabilities(ctx: WakeContext) -> str:
    """能力清单段（system）：能不能交易 / 本机 / 出网 + 技能包入口 + 主动用机制。

    只写「能做哪一类、什么时候该主动用」，不列工具名（工具在后面的工具段）也不写额度
    （额度在「当前配置」）。技能包只给入口：`references/` 全量列出来既占 system 又永远不全。
    """
    lines = [
        "## 你能做什么",
        "",
        "- 看：行情、涨停池、龙虎榜、情绪、板块、账户与成交，都用工具查。",
        "- 记：笔记、桌面状态、计划、议程、产出文件。",
        "- 排：给自己排下一次唤醒，给 owner 留消息。",
        (
            "- 主动：把「等」和「记」交给机制，不要空转。行情条件（价位、涨跌幅、涨跌停、"
            "板块广度）先设盯盘，触发只是唤醒你，判断变了就撤掉；买单可以在 `order_place` 里"
            "带 `protect` 绑服务端止损/止盈 OCO（成交后由触发引擎自动发平仓卖单，不靠唤醒；"
            '`order_query(kind="triggers")` 看状态）。其余止损和失效仍是你写的判断线，条件到了'
            "由你决定执行。等一个时点就在议程里写清到时要回答什么，只想到点叫醒就排下一次唤醒；"
            "动手前把设想写进计划（触发 / 仓位 / 止损 / 失效）。owner 开了「自动执行」时，平台"
            "事件唤醒与 owner 指令同权挂单（凡是能挂单的时段都能按账户 mandate 自主下单，"
            "含开盘竞价与收盘竞价；09:20–09:25 与 14:57–15:00 能挂不能撤）"
            "（总开关在 owner 手上）；被拒就提醒 owner，不要重试。"
        ),
    ]
    if is_trader(ctx):
        lines.append("- 交易：可下单，受账户 mandate（仓位/亏损）约束。")
    else:
        lines.append("- 交易：只读，不能下单（工具全可见，能不能开仓由角色闸门判）。")
    lines.append(
        "- 本机：可读写工作区、执行命令。"
        if ctx.local_tools_allowed
        else "- 本机：本机工具已关闭。"
    )
    lines.append("- 出网：可联网检索。" if ctx.allow_web else "- 出网：不可出网。")
    lines.append(
        "- 技能包 `ashare-arena` 已安装（`~/.claude/skills/ashare-arena/`）："
        "先读 SKILL.md 的场景速查，按需再读 `references/`，不要一次全读。"
    )
    lines.extend(_channel_lines(ctx))
    return "\n".join(lines)


def _workspace_section(ctx: WakeContext) -> str:
    """工作区与长期记忆段（system）：文件用途、必读 / 按需、记忆写在哪里。

    只写不变的工作方式；记忆索引与具体结论分别在动态 `memory` 段和工具返回里，不进 system。
    """
    lines = [
        "## 工作区与长期记忆",
        "",
        ("工作区是你跨会话的档案，不是本轮草稿纸：一次性的行情、流水和下单记录留给工具查；"
        "会反复用到的约定、判断依据和方法才沉淀成文件。"),
        "",
        "### 文件与目录",
        "",
    ]
    if ctx.local_tools_allowed:
        lines.extend(
            [
                ("- `AGENTS.md`（必读）：与 owner 的长期协作约定和工作方式。新会话第一轮先读；"
                "约定变了主动更新。"),
                ("- `SOUL.md`（必读）：你的长期职责、工作方式、与 owner 的边界。和 AGENTS.md "
                "一起建立上下文；职责或边界变了更新这里。"),
                ("- `MEMORY.md`（必读索引）：长期记忆入口，一行一个事实并注明日期。只放跨会话仍"
                "成立的内容；失效条目改掉或删掉，不堆同义条目。"),
                ("- `memory/<topic>.md`（按需）：一个主题的详情（个股 / 板块研究、策略假设与验证、"
                "复盘教训）。写完在 `MEMORY.md` 留一行索引。"),
                ("- `memory/disciplines/<id>.md`（服务端权威）：核心认知 / 场景习惯 / 复盘教训 / "
                "硬规则引用的正本，带来源、确认级别、置信度、失效条件、反例与修订记录。"
                "不要手动改或删：服务端同步覆盖本地；撤销写更高版本 tombstone，旧文件不能复活。"),
                ("- `memory/session/**`：切会话摘要，只读派生材料，不进默认索引与检索；"
                "`memory/archive/**`：归档/备份副本，不进默认索引、检索与图谱。"),
                ("- Skill / `AGENTS.md` / `SOUL.md` 里的规则是行为契约，不是记忆事实；"
                "平台模板升级不会覆盖你已确认的个人内容。"),
                ("- `outputs/<kind>/<日期>-<名字>.md`（按需）：复盘、研究等产出的正本；"
                "用产出工具上传快照，用列表 / 读取工具回看。消息会过期，档案不会。"),
                ("- `runs/`、`.arena-meta.json`、`.greeted`、`outbox.db`、`api-key`：平台运行记录"
                "与凭据，不要修改、不要引用其内容；`api-key` 绝不写进记忆、笔记或产出。"),
                "- `CLAUDE.md`：本机 CLI 的转发入口（内容只有 `@AGENTS.md`），不用单独维护。",
                "",
                ("**什么时候读**：新会话或长期上下文丢失时，读 `AGENTS.md` + `SOUL.md`，再读 "
                "`MEMORY.md` 索引，只按本轮话题打开相关的 `memory/<topic>.md`；之后每轮先看"
                "「你记得的事」里的索引，不重读全文，需要细节再 Read。做判断前先用立场 / 笔记 / "
                "计划 / 议程的读工具看已有内容，别重复创建。文件缺失就跳过，不要报错或自己造一个。"),
                ("**场景记忆已自动准备**：已知动作（复盘 / 选股 / 买入 / 盘前）到达时，平台把该 "
                "Agent 已确认生效的核心认知与场景习惯放进本轮「场景记忆」段，选股/买入工具返回里"
                "也自动附检查结果和来源；不需要先调 `memory_scene`。一般 `memory_search` 只按关键词"
                "找原文，「搜得到」不等于「会自动执行」；候选与反例也不会自动变成有效习惯。"),
            ]
        )
    else:
        lines.append(
            "- 本机工具已关闭：工作区文件不可读写；长期记忆仍以「你记得的事」里的索引和记忆工具为准。"
        )
    lines.extend(
        [
            "",
            "### 记忆写在哪里",
            "",
            ("- 跨会话仍成立的事实与约定 → `MEMORY.md`，一行一条带日期；结论变了改原行，"
            "不追加同义条目。"),
            "- 一个主题的证据链、验证过程和教训 → `memory/<topic>.md`，并在 `MEMORY.md` 留索引。",
            ("- 反复出现的场景习惯 / 核心认知 → 用 `discipline_propose` 提候选，由授权用户确认后才生效；"
            "观察到反例用 `discipline_feedback` 记过程证据，不要自己写文件或直接改成硬规则。"),
            ("- 一次可复核的判断 → `note_add`（claim / evidence / confidence / as_of）；"
            "笔记只能追加，写错再写一条更正。"),
            ("- 当前立场与关注点 → `desk_set` 覆盖更新（论点 / 观察清单 / 待解问题 / 约束），"
            "不要写成流水账。"),
            ("- 可执行的交易设想 → `plan_create` 写全触发 / 仓位 / 止损 / 失效条件；"
            "推进状态用 `plan_update`，正文变了建新计划。"),
            ("- 未来某时点要处理的事 → 到时要回答具体问题用 `agenda_add`，只是到点叫醒用 "
            "`wake_schedule`；议程处理完用 `agenda_done`，有结论先 `note_add` 再把 "
            "result_note_id 挂上。"),
            ("- 对 owner 答应未来的动作（明早 / 收盘后 / 到点帮你做某事）→ 必须当场登记，"
            "不能只在回复里说：要留可核验执行证据用 `commitment_add` 写清 required_tools / "
            "required_artifacts（先用 `commitment_tools` 查已授权工具，没有证据要求时只能 "
            "agenda_done 自述收尾），只是到点叫醒用 `wake_schedule`；没登记就说过的话系统不会"
            "在到点提醒或核验。"),
            ("- 值得留档的报告、复盘 → 写进 `outputs/` 并用 `output_write` 上传；"
            "回看用 `output_list` / `output_read`。不要用聊天消息代替档案。"),
            "- 不写进记忆：密钥、下单 / 成交流水、会很快过期的盘口数字（平台已有记录，工具能查）。",
        ]
    )
    return "\n".join(lines)


def _money(value: Any) -> str:
    """金额 → `¥1,000,000`；拿不到就 `?`（不把缺失写成 0）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "?"
    return f"¥{value:,.0f}"


def _owner_lines(ctx: WakeContext) -> str:
    """owner 与账户段（system）：owner 显示名、账户数、本金池。

    隐私口径：只给 `display_name`，不给邮箱/手机号。数字全是**会话创建时的背景**，
    实时值一律指向 `account_query` / `position_query`。完全没有环境快照（老服务端）
    时返回空串，这一段整个不出现，prompt 与改造前一致。
    """
    accounts = ctx.accounts or {}
    capital = ctx.capital or {}
    if not (ctx.owner_name or ctx.owner_is_platform or accounts or capital):
        return ""
    lines = ["## 你的 owner 与账户", ""]
    if ctx.owner_is_platform:
        lines.append("- 你是平台公共 agent，没有 owner；账户与资金由平台管理。")
    else:
        active = accounts.get("active")
        limit = accounts.get("limit")
        contest = accounts.get("contest")
        if active is None or limit is None:
            head = f"- owner：{ctx.owner_name or '未绑定'}。"
        else:
            head = f"- owner：{ctx.owner_name or '未绑定'}；{active} 个可用账户（上限 {limit}"
            if isinstance(contest, int) and contest > 0:
                head += f"，其中比赛账户 {contest} 个，见「比赛」段"
            head += "）。"
        lines.append(head)
        account_items = accounts.get("list")
        if isinstance(account_items, list) and account_items:
            lines.extend(["", "### 股票账户配置"])
            for index, account in enumerate(account_items):
                if not isinstance(account, Mapping):
                    continue
                label = str(account.get("name") or f"账户 {index + 1}")
                account_id = account.get("id")
                if account_id is not None:
                    label += f"（account_id={account_id}）"
                if account.get("is_default") is True:
                    label += "（默认账户）"
                # 账户级主打法（D2）：账户自设时显示打法名，没设标明「跟随 agent 打法」，
                # 避免 agent 把 agent 打法和账户打法混为一谈。
                playbook = account.get("playbook")
                if isinstance(playbook, Mapping) and playbook.get("source") == "account":
                    playbook_name = (
                        playbook.get("name")
                        or playbook.get("key")
                        or playbook.get("playbook_id")
                    )
                    label += f"（打法 {playbook_name}）"
                else:
                    label += "（跟随 agent 打法）"
                lines.extend(["", f"#### {label}"])
                rules = account.get("rules")
                if not isinstance(rules, Mapping):
                    lines.append("- 账户规则：未取得")
                    continue
                lines.append(
                    "- 委托限制："
                    f"单票 ≤ {_percent(rules.get('max_position_pct'))}、"
                    f"总仓 ≤ {_percent(rules.get('max_gross_pct'))}、"
                    f"日亏 ≤ {_percent(rules.get('max_daily_loss_pct'))}、"
                    f"每日 ≤ {rules.get('max_trades_per_day') if rules.get('max_trades_per_day') is not None else '?'} 笔"
                )
                lines.append(
                    "- 允许板块："
                    + (" / ".join(str(value) for value in rules.get("allowed_boards", [])) or "未配置")
                )
                lines.append(
                    "- 允许打法："
                    + (" / ".join(str(value) for value in rules.get("allowed_playbooks", [])) or "不限")
                )
                forbidden = rules.get("forbidden", [])
                lines.append("- 禁止事项：" + (" / ".join(str(value) for value in forbidden) or "无"))
                playbooks = account.get("playbooks")
                if isinstance(playbooks, list) and playbooks:
                    lines.append("- 打法详情：")
                    for playbook in playbooks:
                        if not isinstance(playbook, Mapping):
                            continue
                        lines.append(
                            f"  - {playbook.get('name') or playbook.get('key')} "
                            f"（{playbook.get('key') or '?'}）"
                        )
                        template = playbook.get("template")
                        if isinstance(template, Mapping):
                            for key, value in template.items():
                                lines.append(f"    - {key}：{value}")
                elif rules.get("allowed_playbooks"):
                    lines.append("- 打法详情：账户允许的打法配置未取得，请查询 playbook_get。")
        if capital:
            if capital.get("has_pool") is False:
                lines.append("- 本金池：未建（owner 还没分配资金，不能开新账户）。")
            else:
                lines.append(
                    "- 本金池：总额 "
                    f"{_money(capital.get('total'))}，已分配 {_money(capital.get('allocated'))}，"
                    f"可用 {_money(capital.get('available'))}。"
                )
    lines.append(
        "- 实时权益、可用资金、持仓以 `account_query` / `position_query` 为准；这里只是背景。"
    )
    return "\n".join(lines)


def _percent(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{value:.0%}"
    return "?"


#: system 里最多展开几场比赛：超过就只列最近的几场 + `contest_list` 指针。
#: item 368 起本段每场只占表格一行（不再内联规则全文），所以阈值从 8 放宽到 16。
CONTEST_SECTION_MAX = 16

#: `contest.status` → 表格里的中文状态；未知值原样回显（不猜）。
_CONTEST_STATUS_LABELS = {
    "draft": "草稿",
    "published": "已发布",
    "applying": "报名中",
    "running": "进行中",
    "settling": "结算中",
    "finished": "已结束",
    "archived": "已归档",
    "cancelled": "已取消",
}


def _table_cell(value: Any) -> str:
    """Markdown 表格单元格：换行压成空格、`|` 转义，避免一场比赛把表撑歪。"""
    text = " ".join(str(value or "").split())
    return text.replace("|", "\\|") or "?"


def _contest_rules_cell(item: Mapping[str, Any]) -> str:
    """规则摘要单元格：优先服务端的裸文本；老服务端只有带标签的 `rules_summary`。"""
    line = item.get("rules_line")
    if not isinstance(line, str) or not line.strip():
        raw = item.get("rules_summary")
        line = raw if isinstance(raw, str) else ""
        for prefix in ("- 规则摘要：", "- "):
            if line.startswith(prefix):
                line = line[len(prefix) :]
                break
    return _table_cell(line)


def _competition(ctx: WakeContext) -> str:
    """比赛段（system，条件段）：赛事清单 + 比赛账户映射 + 规则指针。

    **规则全文不内联**（item 368 片 2）：`contest.prompt_text` 每场可能几千字，塞进
    system 随场次线性膨胀，且和 `account.rules`（执行口径）重复。常驻层只留一行清单，
    可执行边界让 agent 下单前用 `account_query(account_id)` 现查，阅读材料用
    `contest_get` 取全文——规则只有一个执行来源，常驻层不抄第二份。

    - 没有 active 参赛记录 → 空串，整段不出现；
    - 赛事按 `(start_date, contest_id)` 排序，超过 `CONTEST_SECTION_MAX` 只列最近的；
    - 账户映射用 `ContestEntry.account_id`；映射坏了**记 gap 不静默丢**；
    - 规则全文未绑定也记 gap（摘要仍在表里，agent 不会把摘要误当全文）。
    """
    contests = [
        item
        for item in (ctx.contests or [])
        if isinstance(item, Mapping) and item.get("contest_id") is not None
    ]
    if not contests:
        return ""
    contests.sort(
        key=lambda item: (str(item.get("start_date") or ""), int(item.get("contest_id") or 0))
    )
    hidden = max(0, len(contests) - CONTEST_SECTION_MAX)
    shown = contests[hidden:] if hidden else contests
    lines = [
        "## 比赛",
        "",
        "- 本段是会话创建时的比赛快照（赛期 / 账户映射固定）；实时状态、净值、名次用 `contest_me` 查。",
        "- 下单前先 `account_query(account_id)` 看该户 `rules`（可执行口径，与 mandate 同时生效取更严）；本场规则全文见本段下方（也可用 `contest_get`）。",
        (
            "- 比赛账户不会被自动兜底：下单/查持仓/查委托/撤单操作比赛户时，"
            "必须显式传上表的账户 id（不传只会落到个人默认账户）。"
        ),
        (
            "- **处境**：名次 / 收益 / 与前后名的差距在每次赛事唤醒的「事件内容」里；"
            "实时状态用 `contest_me`，今天已登记的研究议程用 `agenda_list` 查。"
        ),
        (
            "- **要求**：赛期内必须维护一份研究计划——用 `agenda_add` 登记 3–5 条带理由与假设"
            "的议程（每条想清楚「我赌什么、错了怎么办」），每次研究唤醒后用 `note_add` 记假设与验证。"
        ),
        (
            "- **赢才有意义**：主动找逻辑（情绪跟随 / 板块轮动 / 龙头打板都是可选打法），"
            "但要有你的假设与验证，别被动跟着行情走。"
        ),
    ]
    if hidden:
        lines.append(f"- 另有 {hidden} 场比赛未在这里展开，用 `contest_list` 查全量。")
    lines.extend(
        [
            "",
            "| 比赛 | 比赛账户 | 赛期 | 状态 | 规则摘要 |",
            "|---|---|---|---|---|",
        ]
    )
    gaps: list[str] = []
    prompt_full: list[str] = []
    for item in shown:
        contest_id = int(item.get("contest_id") or 0)
        account_id = item.get("account_id")
        name = _table_cell(item.get("name") or f"比赛 #{contest_id}")
        # 服务端已校验过映射（存在 / 未归档 / contest_id 对得上），这里只渲染它给的缺口；
        # 老服务端没有 `account_ok` 键 → 按「只有 account_id 空才算异常」处理。
        if not account_id or item.get("account_ok") is False:
            reason = str(item.get("gap") or "缺少有效比赛账户").strip()
            gaps.append(f"- 比赛 #{contest_id} 参赛记录异常：{reason}（gap），联系 owner。")
            continue
        account_name = str(item.get("account_name") or "").strip()
        account = f"account #{account_id}" + (
            f"（{_table_cell(account_name)}）" if account_name else ""
        )
        start = str(item.get("start_date") or "")
        end = str(item.get("end_date") or "")
        period = f"{start} ~ {end}" if (start or end) else "?"
        status = str(item.get("status") or "")
        lines.append(
            "| "
            + " | ".join(
                (
                    f"{name}（contest #{contest_id}）",
                    account,
                    _table_cell(period),
                    _table_cell(_CONTEST_STATUS_LABELS.get(status, status)),
                    _contest_rules_cell(item),
                )
            )
            + " |"
        )
        prompt_text = str(item.get("prompt_text") or "").strip()
        if len(prompt_text) > CONTEST_PROMPT_TEXT_MAX:
            prompt_text = (
                prompt_text[:CONTEST_PROMPT_TEXT_MAX]
                + "\n\n（本场规则全文过长已截断，完整内容用 `contest_get` 查看。）"
            )
        if not prompt_text:
            gaps.append(
                f"- 比赛 #{contest_id} 规则全文未绑定（gap），先按该户 `rules` 执行。"
            )
        else:
            prompt_full.append(
                f"#### {name}（contest #{contest_id}）本场规则全文\n\n{prompt_text}"
            )
    if gaps:
        lines.append("")
        lines.extend(gaps)
    if prompt_full:
        lines.extend(["", "### 本场规则全文（比赛提示词）", ""])
        lines.extend(prompt_full)
        lines.extend(
            [
                "",
                ("**平台动态补充（优先于旧模板中偏保守的表述）**：比赛目标是争第1名、提高收益率，"
                "不是保本；「不熟悉不做」应理解为先去研究清楚再做决定，不是默认空仓的借口；"
                "「控制回撤」是底线而不是不进攻；落后时必须在规则内主动调整策略、提高进攻性。"
                "每轮实时的名次差距、剩余交易日与策略处方见动态段「比赛策略处方」。"),
            ]
        )
    return "\n".join(lines)


def _summarize_patterns(patterns: Sequence[Any]) -> str:
    """订阅模式 → 一行摘要：≤12 条原样列，超过按 `域.*` 归并并标条数。"""
    items = [str(p).strip() for p in patterns or [] if str(p).strip()]
    if not items:
        return "无"
    if len(items) <= 12:
        return " / ".join(f"`{item}`" for item in items)
    counts: dict[str, int] = {}
    for item in items:
        family = item.split(".", 1)[0] or item
        counts[family] = counts.get(family, 0) + 1
    parts = [
        f"`{family}.*` ({count})" if count > 1 else f"`{family}`"
        for family, count in counts.items()
    ]
    return " / ".join(parts) + f"（共 {len(items)} 条，已按域归并）"


def _where_summary(where: Mapping[str, Any] | None) -> str:
    """订阅过滤摘要：只给键 + 数量/前几个值（完整条件用 `subscribe_list` 查）。"""
    if not where:
        return "无"
    parts: list[str] = []
    for key, value in where.items():
        if isinstance(value, (list, tuple, set)):
            values = [str(item) for item in value]
            shown = "、".join(values[:3])
            more = f" 等 {len(values)} 个" if len(values) > 3 else ""
            parts.append(f"`{key}`：{shown}{more}")
        else:
            parts.append(f"`{key}`：{value}")
    return "；".join(parts)


def _subscriptions_lines(ctx: WakeContext) -> str:
    """订阅段（system）：`wake_policy` 的只读快照。

    这一段是快照不是承诺：改订阅走 `subscribe_update`，之后平台会发
    `agent.config_changed`（S2a 落地），权限以平台实际校验为准。
    """
    subs = ctx.subscriptions or {}
    patterns = subs.get("on") or []
    priority = subs.get("priority")
    lines = ["## 你的订阅", ""]
    lines.append(
        f"- 订阅：{_summarize_patterns(patterns)}"
        f"（{len(patterns)} 条，默认含 severity=0 的全部事件）。"
    )
    lines.append(f"- 过滤：{_where_summary(subs.get('where'))}。")
    lines.append(f"- 优先级：P{priority if priority is not None else 2}。")
    lines.append("- 要改订阅用 `subscribe_update`；改完以平台事件与工具返回为准。")
    return "\n".join(lines)


def _budget_text(budget: Mapping[str, Any] | None) -> str:
    """唤醒预算 → 一行（`wake_policy.budget` 只认 `max_wakes_per_day` / `max_tokens_per_day`）。"""
    data = budget if isinstance(budget, Mapping) else {}
    parts: list[str] = []
    wakes = data.get("max_wakes_per_day")
    if isinstance(wakes, int) and not isinstance(wakes, bool):
        parts.append("每日唤醒不限制" if wakes == 0 else f"每日最多唤醒 {wakes} 次")
    tokens = data.get("max_tokens_per_day")
    if isinstance(tokens, int) and not isinstance(tokens, bool):
        parts.append("每日 token 不限制" if tokens == 0 else f"{tokens:,} tokens")
    return "、".join(parts) if parts else "按平台默认"


def _config_lines(ctx: WakeContext) -> str:
    """当前配置段（system）：角色 / 打法 / mandate / 自动执行 / 盯盘。

    这一段是**会话创建时的快照**：之后配置变更走 `agent.config_changed` 通知，
    权限与额度以平台实际校验为准（§3.5）。
    """
    lines = ["## 当前配置", ""]
    role = ctx.role.strip() or _kind_label(ctx.role_kind)
    items = [f"角色：{role}"]
    if ctx.playbook_name.strip():
        items.append(f"打法：{ctx.playbook_name.strip()}")
    extra = [name.strip() for name in ctx.additional_playbooks if name.strip()]
    if extra:
        items.append(f"附加打法：{' / '.join(extra)}")
    lines.append("- " + "；".join(items))
    if ctx.mandate:
        lines.append(_mandate_text(ctx.mandate))
    lines.append(f"- 唤醒预算：{_budget_text(ctx.wake_budget)}")
    if ctx.autoexec_enabled is not None:
        autoexec = (
            "未知" if ctx.autoexec_enabled is None else ("开" if ctx.autoexec_enabled else "关")
        )
        lines.append(f"- 自动执行：{autoexec}")
    if ctx.watch_count is not None:
        lines.append(f"- 盯盘：{ctx.watch_count} 个（明细用 `watchlist_get` 查）")
    lines.append(
        "- 本段是会话创建时的快照；可变配置（文案/订阅/预算/显示名等）以每轮 prompt 末尾的"
        "「本轮生效配置」为准，配置事件丢失也会在下一轮对账；权限与额度以平台实际校验为准。"
    )
    return "\n".join(lines)


def playbook_key(event_type: str) -> str:
    """事件类型 → `EVENT_PLAYBOOKS` 的键：先精确匹配，再按 `域.*`，最后 `default`。"""
    name = (event_type or "").strip()
    if name in EVENT_PLAYBOOKS:
        return name
    family = name.split(".", 1)[0]
    if family and f"{family}.*" in EVENT_PLAYBOOKS:
        return f"{family}.*"
    return "default"


def _playbook_section(ctx: WakeContext, profile: Mapping[str, Any]) -> str:
    """打法模板段（system）：按事件类取模板，角色档位可覆盖同名键。"""
    templates = {**EVENT_PLAYBOOKS, **dict(profile.get("playbooks") or {})}
    text = (templates.get(playbook_key(ctx.event_type)) or templates["default"]).strip()
    if not text:
        return ""
    return EVENT_PLAYBOOK_TITLE + "\n\n" + text


def resolve_prompt_profile(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """把服务端下发的 `prompt_profile` 归一成一份可用的角色档位。

    未知键忽略（向前兼容 S4 的字段）；`sections` 里的未知名字丢掉、system 12 段的键即使被
    关掉也放回（权限口径与收尾契约不可配置）。`max_chars` 只收非负整数，0 = 不设上限。
    """
    profile: dict[str, Any] = {
        "sections": list(ALL_SECTION_KEYS),
        "max_chars": DEFAULT_PROMPT_MAX_CHARS_HALF_STABLE,
        "playbooks": {},
    }
    if not isinstance(raw, Mapping):
        return profile
    sections = raw.get("sections")
    if isinstance(sections, Sequence) and not isinstance(sections, str):
        picked = {str(item) for item in sections}
        profile["sections"] = [
            key for key in ALL_SECTION_KEYS if key in REQUIRED_SECTION_KEYS or key in picked
        ]
    max_chars = raw.get("max_chars")
    if isinstance(max_chars, int) and not isinstance(max_chars, bool) and max_chars >= 0:
        profile["max_chars"] = max_chars
    playbooks = raw.get("playbooks")
    if isinstance(playbooks, Mapping):
        profile["playbooks"] = {
            str(key): value.strip()
            for key, value in playbooks.items()
            if isinstance(value, str) and value.strip()
        }
    return profile


def _fit_half_stable(text: str, budget: int, mark: str, limit: int) -> str:
    """角色 / 打法两段文本收到 `budget` 字以内，截断时补上说明标记。"""
    if budget <= 0:
        return ""
    if len(text) <= budget:
        return text
    marker = "\n" + mark.format(label=_budget_label(limit))
    keep = max(0, budget - len(marker))
    return text[:keep].rstrip() + marker


def _cap_half_stable(role_text: str, playbook_text: str, limit: int) -> tuple[str, str, bool, bool]:
    """角色 + 打法两段合计超上限时收口：先截角色设定、再截打法模板。

    只有这两段会被这里裁：system 其余段（平台 / 权限口径 / 工具协议 / 收尾契约）与动态段（当次授权）
    裁掉就不是「少几行字」的问题。未超上限时原样返回，`truncated` 全 False。
    """
    if limit <= 0 or len(role_text) + len(playbook_text) <= limit:
        return role_text, playbook_text, False, False
    original_role, original_playbook = role_text, playbook_text
    role_text = _fit_half_stable(
        role_text, max(0, limit - len(playbook_text)), ROLE_TRUNCATED_MARK, limit
    )
    if len(role_text) + len(playbook_text) > limit:
        playbook_text = _fit_half_stable(
            playbook_text, max(0, limit - len(role_text)), PLAYBOOK_TRUNCATED_MARK, limit
        )
    return (
        role_text,
        playbook_text,
        role_text != original_role,
        playbook_text != original_playbook,
    )


#: item 377 赛事事件源的四个事件类型：走定向投递，唤醒时把「处境」写成人话，
#: 而不是贴 `_directive_lines` 的 dict repr 兜底。类型名与 `competition/domain/models.py`
#: 的 `CONTEST_AUTONOMY_EVENTS` 保持一致（prompt 层不 import 对方常量，避免跨域依赖）。
CONTEST_AUTONOMY_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "contest.session_open",
        "contest.session_close",
        "contest.rank_moved",
        "contest.rival_action",
        "contest.catchup",
    }
)


def _contest_pressure_lines(payload: Mapping[str, Any]) -> list[str]:
    """把落后的压力字段渲染成 1-2 行；老事件没有这些字段时返回空。"""
    directive = str(payload.get("strategy_directive") or "").strip()
    if not directive:
        return []
    lines: list[str] = []
    tier = payload.get("pressure_tier")
    gap = _fmt_pct(payload.get("gap_to_leader"), signed=False)
    parts = []
    if tier:
        parts.append(f"压力等级：{tier}")
    if payload.get("days_left") is not None:
        parts.append(f"剩余 {payload.get('days_left')} 个交易日")
    if gap != "—":
        parts.append(f"落后第1名 {gap}")
    if payload.get("required_daily_return") is not None:
        try:
            parts.append(
                f"追上需总涨约 {float(payload.get('required_total_return') or 0) * 100:.1f}%"
                f"（日均约 {float(payload.get('required_daily_return') or 0) * 100:.2f}%）"
            )
        except (TypeError, ValueError):
            pass
    if parts:
        lines.append("  - " + "；".join(parts))
    lines.append(f"  - 策略处方：{directive}")
    return lines


def contest_autonomy_lines(event_type: str, payload: Mapping[str, Any]) -> list[str]:
    """赛事事件源的处境渲染（item 377）：名次 / 收益 / 差距 / 对手调仓。

    payload 可能缺字段（老事件 / 部分失败），缺了给 `—` 不编数字。
    """
    name = str(payload.get("name") or "本场比赛")
    trade_date = str(payload.get("trade_date") or "")
    rank = payload.get("current_rank")
    total = payload.get("total_entries")
    placement = (
        f"第 {rank} 名 / 共 {total} 名" if rank is not None and total is not None else f"第 {rank} 名"
    )
    ret = _fmt_pct(payload.get("return_pct"))
    gap_prev = _fmt_pct(payload.get("gap_to_prev"))
    gap_next = _fmt_pct(payload.get("gap_to_next"))
    hint = payload.get("schedule_hint")

    if event_type == "contest.session_open":
        lines = [f"- 比赛「{name}」盘前唤醒（交易日 {trade_date}）："]
        if payload.get("first_day"):
            lines.append("  - 今天是首个交易日，尚无昨日名次。")
        else:
            lines.append(
                f"  - 昨日名次：{placement}；收益率 {ret}；"
                f"前一名领先 {gap_prev}，领先后一名 {gap_next}。"
            )
        if hint:
            lines.append(f"  - 今日日程：{hint}")
        lines.extend(_contest_pressure_lines(payload))
        return lines

    if event_type == "contest.session_close":
        lines = [f"- 比赛「{name}」收盘复盘（交易日 {trade_date}）："]
        lines.append(
            f"  - 今日名次：{placement}；收益率 {ret}；"
            f"前一名领先 {gap_prev}，领先后一名 {gap_next}。"
        )
        if hint:
            lines.append(f"  - 今日日程：{hint}")
        lines.extend(_contest_pressure_lines(payload))
        return lines

    if event_type == "contest.rank_moved":
        previous = payload.get("previous_rank")
        delta = payload.get("delta")
        if isinstance(delta, int) and delta != 0:
            movement = f"{'上升' if delta < 0 else '下降'} {abs(delta)} 名"
        else:
            movement = f"名次差 {delta}"
        threshold = payload.get("threshold")
        lines = [
            (
                f"- 比赛「{name}」名次变化（交易日 {trade_date}）："
                f"第 {previous} 名 → 第 {rank} 名（{movement}，跨过阈值 ±{threshold}）。"
            ),
            f"  - 当前收益率 {ret}；前一名领先 {gap_prev}，领先后一名 {gap_next}。",
        ]
        lines.extend(_contest_pressure_lines(payload))
        return lines

    if event_type == "contest.catchup":
        slot = str(payload.get("slot") or "")
        lines = [
            f"- 比赛「{name}」盘中追赶提醒（交易日 {trade_date}{'，时段 ' + slot if slot else ''}）：",
            f"  - 当前名次：{placement}；收益率 {ret}。",
        ]
        if payload.get("cash") is not None and payload.get("position_ratio") is not None:
            try:
                lines.append(
                    f"  - 账户：现金 ¥{float(payload.get('cash')):.2f}，仓位约 "
                    f"{float(payload.get('position_ratio')) * 100:.0f}%，"
                    f"持仓 {payload.get('positions', '—')} 只，今日成交 {payload.get('trades_today', '—')} 笔。"
                )
            except (TypeError, ValueError):
                pass
        lines.extend(_contest_pressure_lines(payload))
        return lines

    # contest.rival_action
    rival_name = str(payload.get("rival_name") or "一名对手")
    rival_rank = payload.get("rival_rank")
    rival_place = f"第 {rival_rank} 名" if rival_rank is not None else "名次未知"
    turnover = _fmt_amount(payload.get("turnover"))
    turnover_ratio = _fmt_pct(payload.get("turnover_ratio"), signed=False)
    return [
        (
            f"- 比赛「{name}」主要对手调仓（交易日 {trade_date}）：{rival_name}"
            f"（{rival_place}）今天成交 {turnover}，约占其净值 {turnover_ratio}。"
        )
    ]


@dataclass(frozen=True, slots=True)
class RoomContext:
    """本轮唤醒携带的群聊语境（`docs/design/agent-room-event-hub.md` §3.3）。

    只在 payload 带 `room_id` 时存在。`members` 是房内全部 agent 的显示名（含自己），
    `room_name` 拿不到时是空串。三者都来自平台投递的 payload，listener 不自己查房间。
    """

    room_id: str
    room_name: str
    members: tuple[str, ...]


def room_context_from_payload(payload: Mapping[str, Any] | None) -> RoomContext | None:
    """从唤醒事件 payload 取群聊语境；不是群聊轮返回 `None`。

    `room_id` 是唯一判据（与 daemon `_merge_directives` 的群聊判定一致）：`room.mention` /
    `room.digest` / 群聊里的 `human.directive` 都带它，DM 与交易事件不带。
    """
    if not isinstance(payload, Mapping):
        return None
    raw_id = payload.get("room_id")
    if raw_id is None or raw_id == "":
        return None
    raw_members = payload.get("members")
    members: tuple[str, ...] = ()
    if isinstance(raw_members, Sequence) and not isinstance(raw_members, (str, bytes)):
        members = tuple(
            name for name in (str(item).strip() for item in raw_members) if name
        )
    return RoomContext(
        room_id=str(raw_id),
        room_name=str(payload.get("room_name") or "").strip(),
        members=members,
    )


def room_prompt_signature(payload: Mapping[str, Any] | None) -> str:
    """room 段的重建签名（进 `rebuild_fingerprint` 的 `room_sig`）。

    换房间、房间改名、成员进出都要换会话——否则静态层里的成员表是旧的，agent 会 @
    不存在的人。成员排序后再哈希：同一组成员只是顺序不同不该触发重建。
    """
    context = room_context_from_payload(payload)
    if context is None:
        return ""
    text = json.dumps(
        {
            "v": 1,
            "room_id": context.room_id,
            "room_name": context.room_name,
            "members": sorted(set(context.members)),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _room_section(ctx: WakeContext) -> str:
    """群聊房间段（静态层，条件段）：房间身份 + 成员 + @ 能力 + 群聊规则。

    **只放跨轮稳定的事实**。消息内容、谁 @ 了我、本轮该回不回都在 user prompt 的
    `_room_event_lines` 里，不进这一段——静态段一旦被消息内容污染，每轮都要重建会话。
    """
    room = room_context_from_payload(ctx.event_payload)
    if room is None:
        return ""
    self_name = (ctx.agent_name or "").strip()
    others = [name for name in room.members if name != self_name]
    where = room.room_name or f"room #{room.room_id}"
    lines = [
        ROOM_SECTION_TITLE,
        "",
        f"- 当前房间：{where}（room_id={room.room_id}）；你以「{self_name or '你自己'}」的身份在群里发言。",
    ]
    if others:
        lines.append(f"- 房内成员：{'、'.join(others)}。@ 的名字要和这里逐字一致。")
    else:
        lines.append("- 房内成员：本轮没拿到成员名单，不要凭空 @ 不存在的名字。")
    lines.extend(
        [
            (
                "- **@ 是唤醒能力**：回复正文里写 `@成员名`，平台会把这条消息定向投给他、"
                "并唤醒他；想找谁就 @ 谁，一条消息可以 @ 多个。"
            ),
            "- 不 @ 任何人的消息只落进房间记录，不会唤醒其他成员。",
            (
                "- 群聊规则：这是多个 agent 的公开讨论，直接说结论和理由，"
                "不复述别人的问题、不替别人下单；需要谁接话就明确 @ 他。"
            ),
        ]
    )
    return "\n".join(lines)


def _room_event_lines(ctx: WakeContext) -> list[str]:
    """群聊轮的 user prompt 片段：这一轮是谁说的、要你干什么。

    与 `_room_section` 分工：这里放**会变的**消息内容与回复期望，所以进动态层。
    """
    payload = ctx.event_payload or {}
    room = room_context_from_payload(payload)
    if room is None:
        return []
    where = room.room_name or f"room #{room.room_id}"
    content = str(payload.get("content") or "").strip()
    if ctx.event_type == "room.mention":
        sender = str(payload.get("from_agent_name") or "").strip() or "房内另一位成员"
        lines = [f"- 群聊「{where}」：{sender} @ 了你。"]
        if content:
            lines.append(f"  - 他说：{content}")
        targets = payload.get("to_agent_ids")
        if (
            isinstance(targets, Sequence)
            and not isinstance(targets, (str, bytes))
            and len(targets) > 1
        ):
            lines.append("  - 这条 @ 了不止一个人，你只需要回应和你相关的部分。")
        lines.append("- 直接回复就会发到群里；想找谁继续聊就 @ 他。")
        return lines
    if ctx.event_type == "room.digest":
        summary = str(payload.get("summary") or "").strip() or "（摘要为空）"
        lines = [f"- 群聊「{where}」最近消息摘要：{summary}"]
        if payload.get("window"):
            lines.append(f"  - 覆盖最近 {payload.get('window')} 条消息。")
        lines.append(
            "- 值得接话就直接回复；决定不回复时调用 `room_noop` 说明原因，不要空转这一轮。"
        )
        return lines
    lines = [f"- owner 在群聊「{where}」里说：{content or '（空消息）'}"]
    if payload.get("room_context"):
        lines.append("  - 群里前文在 `room_context` 里（只读，不要整段复述）。")
    lines.append("- 你的回复会发到群里；需要某个成员接话就在正文里 @ 他。")
    return lines


def _directive_lines(ctx: WakeContext) -> list[str]:
    """把「这一轮要处理的指令」写成 prompt 片段。

    离线队列合并时 payload 里有 `directives`（>1 条）：按发送时间逐条列出，并明确要求
    一起回答。否则沿用旧格式（整段 payload 打出来），保持对存量唤醒的字节级兼容。
    """
    payload = ctx.event_payload or {}
    if ctx.event_receipts:
        return batch_lines(payload)
    if ctx.event_type == "market.minute":
        return market_lines(payload.get("modules", {}))
    if ctx.event_type == "market.news_flash" and isinstance(payload.get("events"), list):
        news = payload["events"]
        lines = [f"- 本批有 {len(news)} 条资讯。请一并研判，处理完本批后调用一次 `wake_done`。"]
        for item in news:
            if not isinstance(item, dict):
                continue
            lines.append(
                f"  - #{item.get('event_id')} [{item.get('published_at')}] "
                f"{item.get('source', '')} {item.get('title', '')}（{item.get('news_id', '')}）"
            )
            if item.get("summary"):
                lines.append(f"    {item['summary']}")
        return lines
    if ctx.event_type in CONTEST_AUTONOMY_EVENT_TYPES:
        return contest_autonomy_lines(ctx.event_type, payload)
    if ctx.event_type in ROOM_WAKE_EVENT_TYPES and payload.get("room_id"):
        room_lines = _room_event_lines(ctx)
        if room_lines:
            return room_lines
    directives = payload.get("directives")
    if isinstance(directives, list) and len(directives) > 1:
        lines = [
            (
                f"- owner 离线期间累计了 {len(directives)} 条指令，已合并成这一轮处理"
                "（按发送时间从早到晚）："
            )
        ]
        for index, item in enumerate(directives, start=1):
            if not isinstance(item, dict):
                continue
            lines.append(
                f"  {index}. [{item.get('sent_at') or '时间未知'}] {item.get('content') or ''}"
            )
        lines.append(
            "  这些消息要**一起回答**：先归并相关的问题，再给一份完整回复，不要逐条重复客套。"
        )
        return lines
    if ctx.event_type == AUCTION_SETTLED_EVENT_TYPE:
        return _auction_settled_lines(payload)
    if ctx.event_type in DELTA_BLOCK_EVENT_TYPES:
        # 配置/资金事件已经渲染成结构化增量块（`config_delta` / `capital_delta`）：
        # 再把原始 payload 按 dict repr 贴一遍，既是重复又是机器话（§5.5 / §5.8.4）。
        return ["- 本次变更的细节见下方增量块（不要照抄字段名，读结论）。"]
    if ctx.event_type == TRADING_REVIEW_EVENT_TYPE:
        # 成绩包很长、且已渲染成「本轮任务」段：这里只给一句指引，不贴 dict repr。
        return ["- 今天有成交，平台带了当日成绩包；复盘任务见下方「本轮任务：复盘今天的交易」段。"]
    if ctx.event_payload:
        return [f"- 事件内容：`{ctx.event_payload}`"]
    return []


#: 09:25 开盘集合竞价结算事件（`trading.auction_settled`）：payload 已带开盘价/竞价量额，
#: 唤醒时直接说结论，省一次 `auction_get`（S3）。
AUCTION_SETTLED_EVENT_TYPE = "trading.auction_settled"


def _auction_settled_lines(payload: dict[str, Any]) -> list[str]:
    """竞价结算唤醒的事件行：开盘价、竞价量额、本人成交。"""
    code = payload.get("code") or "—"
    if payload.get("status") == "gap":
        return [
            (
                f"- 09:25 开盘集合竞价结算：{code} 没能取到开盘价，你的竞价单 9:30 转连续竞价；"
                "不要把成交价当 0，也不用再调 `auction_get`。"
            ),
        ]
    source = payload.get("source") or "未知来源"
    lines = [
        (
            f"- 09:25 开盘集合竞价已结算：{code} 开盘价 `{_fmt_price(payload.get('open_price'))}` 元"
            f"（来源 `{source}`）。"
        ),
    ]
    parts: list[str] = []
    if payload.get("auction_volume") is not None:
        parts.append(f"竞价量 {_fmt_count(payload['auction_volume'])} 股")
    if payload.get("auction_amount") is not None:
        parts.append(f"竞价额 {_fmt_amount(payload['auction_amount'])} 元")
    filled_orders = int(payload.get("filled_orders") or 0)
    if filled_orders:
        parts.append(
            f"你的竞价单成交 {filled_orders} 笔 / {_fmt_count(payload.get('filled_qty'))} 股"
        )
    else:
        parts.append("本轮没有你的竞价成交")
    lines.append("- " + " · ".join(parts) + "。")
    lines.append("- 开盘价与量额就是这里给的，不用再调 `auction_get`；盘中现价看 `quote_get`。")
    return lines


#: held 授权的「自动执行」限制（item 243 S1a 从 `_tools` 挪出来的那句）。
#: 全量 prompt 走 `_situation`、续用 prompt 走 `build_resume_sections`——两条路都得带上，
#: 否则续用轮里 agent 会照旧去撞 `risk.autoexec_disabled`（Codex review on #67）。
HELD_AUTOEXEC_LIMIT = (
    "**本次 held 说明**：`order_place` 只在 owner 开了「自动执行」时才放行；"
    "没开会被拒 `risk.autoexec_disabled`，这种情况只能提醒 owner，不要重试。"
)


#: 事件增量提示（`docs/design/agent-context-management.md` §4 O1）：只给计数和入口，
#: 不贴事件内容。`None` = 本轮没拿到计数（拉取失败），只说入口、不编「0 条」。
EVENT_INCREMENT_WINDOW = 10

#: 事件增量段的标题（item 273-S3）：独立顶层段，只发「自上次唤醒新增了什么」。
#: 没有新增时整段不出现（`_event_delta_text` 返回空串），不占 prompt 一行。
EVENT_DELTA_TITLE = "## 事件增量"


@dataclass(frozen=True, slots=True)
class EventDelta:
    """最近事件窗口里的增量事实（S4）。

    只报「最近窗口里有几条是上次唤醒之后新增的」——窗口本身不是增量：没有游标时
    `len(recent)` 是历史条数，把它说成「新增」会让 agent 去处理早就看过的事件。
    """

    #: 窗口里拿到的事件条数（<= `EVENT_INCREMENT_WINDOW`）
    window: int
    #: 其中在上次唤醒之后新增的条数
    new: int
    #: 有没有上次唤醒的游标；listener 重启后的第一轮为 False（此时 `new` 不可信）
    since_last_wake: bool


def _event_hint(delta: EventDelta | None) -> str:
    """「自上次唤醒新增 N 条事件」那一行；**没有新增时返回空串**（整段省略）。

    `window` 顶到上限（= `EVENT_INCREMENT_WINDOW`）时才写「至少」——更早的位置可能还有
    新增；没有游标（重启第一轮）只给入口，不把窗口条数冒充新增。

    三态保留：拿不到计数（`None`）/ 没有游标 / 有新增。只有「有游标且没有新增」这一态
    返回空串——增量段只发「新东西」，没有新东西就不占 prompt（item 273-S3）。
    """
    if delta is None:
        return (
            "- 事件增量用 `event_list` 查（`since` 传上次的时间、"
            "`after_id` 传上次看到的最大事件 id）"
        )
    if not delta.since_last_wake:
        return (
            "- 事件增量用 `event_list` 查（`after_id` 传上次看到的最大事件 id；"
            "本轮是重启后第一轮，没有上次的游标）"
        )
    if delta.new <= 0:
        return ""
    if delta.window >= EVENT_INCREMENT_WINDOW:
        # 窗口顶到上限：更早的位置可能还有新增，条数只能给下界。
        return (
            f"- 自上次唤醒新增至少 {delta.new} 条事件"
            f"（最近 {delta.window} 条里 {delta.new} 条是新的），用 `event_list` 查"
        )
    return f"- 自上次唤醒新增 {delta.new} 条事件，用 `event_list` 查"


#: 行情流增量段的标题（item 273-S3）。这一段的**口径是「自上次唤醒以来的行情流条目」**
#: （指数 / 自选命中 / 持仓异动 / 板块 / 缺口），不是全市场快照——每轮重发也不会撑爆 prompt。
MARKET_STREAM_TITLE = "## 本轮行情流（增量）"
#: 行情流段的字符上限。超了说明有人往这里塞全市场——这一段的目标是「几百 token」，
#: 到 1KB 就该回去砍字段，而不是让 prompt 变胖（需求 2）。
QUOTE_SNAPSHOT_MAX_CHARS = 1024
#: 唤醒行情流摘要（item 630）默认上限：只是入口快照，不是 agent 看市场的边界
#: （更多标的/更长窗口/原始短窗走 `stream_read`）。服务端可按配置放宽，但 listener
#: 侧设硬上限防止畸形回执把 prompt 撑爆。
QUOTE_STREAM_SUMMARY_MAX_CHARS = 800
QUOTE_STREAM_SUMMARY_HARD_MAX_CHARS = 2000

#: 自选命中的触发来源中文标签（与 `app/shared/events/domain/render.py` 同义）
WATCH_TRIGGER_LABELS: dict[str, str] = {
    "limit_up": "涨停",
    "limit_down": "跌停",
    "custom": "自定义阈值",
}


def _fmt_price(value: Any) -> str:
    """点位 / 价格：两位小数；拿不到给 `—`（**不写 0**，缺数据不当 0）。"""
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return "—"


def _fmt_pct(value: Any, *, signed: bool = True) -> str:
    """比例（`0.0312` = 3.12%）→ `+3.12%`；拿不到给 `—`。

    `RATIO` 列存的是比例不是百分数，展示层统一走这里，别各自 ×100。
    `signed=False` 用于「炸板率」这类没有方向的比率。
    """
    try:
        return f"{float(value) * 100:{'+' if signed else ''}.2f}%"
    except (TypeError, ValueError):
        return "—"


def _fmt_amount(value: Any, *, signed: bool = False) -> str:
    """金额：≥1 万用「万」（`12.35万`），否则按元（`+2340.50`）。"""
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return "—"
    sign = "+" if signed else ""
    return f"{amount / 10000:{sign}.2f}万" if abs(amount) >= 10000 else f"{amount:{sign}.2f}"


def _fmt_weight(value: Any) -> str:
    """净值占比（`0.624` → `62.4%`）；拿不到给 `—`。"""
    try:
        return f"{float(value) * 100:.1f}%"
    except (TypeError, ValueError):
        return "—"


def _fmt_clock(value: Any) -> str:
    """ISO 时间串 → `HH:MM`（秒没有信息量，快照只到分钟）。"""
    text = str(value or "")
    return text[11:16] if len(text) >= 16 else "—"


def _fmt_day(value: Any) -> str:
    """`2026-11-26` → `11-26`（同年不重复年份，跨年也不会歧义到「哪天」。）"""
    text = str(value or "")
    return text[5:10] if len(text) >= 10 else text


#: 静默期资讯摘要段（owner 2026-11-30）。**只在有待补资讯时出现**：没有待补资讯时
#: `_quiet_news_text` 返回空串，唤醒上下文与改造前逐字节一致，不多花一个 token。
QUIET_NEWS_DIGEST_TITLE = "## 静默期资讯摘要（历史，非实时）"

#: 单条标题上限：再长就是正文了，截断让 agent 用 `news_get` 按编号拉全文。
QUIET_NEWS_TITLE_MAX_CHARS = 60


def _quiet_range(digest: dict[str, Any]) -> str:
    """摘要覆盖的时间范围：`（11-30 15:00 – 11-30 16:05）`；拿不到就给空串。"""
    start = str(digest.get("range_start") or "")
    end = str(digest.get("range_end") or "")
    if len(start) < 16 or len(end) < 16:
        return ""
    return f"（{_fmt_day(start)} {_fmt_clock(start)} – {_fmt_day(end)} {_fmt_clock(end)}）"


def _quiet_news_text(ctx: WakeContext) -> str:
    """「静默期累计的资讯」摘要：时间范围 + 总条数 + 重要度前 N 条。

    静默期内被跳过、没进任何资讯批的新闻（`subscription_skip.reason=quiet_hours`）只在
    窗口结束后**第一次**唤醒出现一次——服务端认领时预置 `quiet_news_digest`，之后查不到
    待补行，这里就没有内容。必须写明「历史、非实时」：这些是昨晚的新闻，拿它追单就是拿
    旧消息做决策；细节让 agent 用 `news_get` 按编号拉全文，别把正文塞进 prompt。
    """
    digest = ctx.quiet_news_digest or {}
    items = [item for item in (digest.get("items") or []) if isinstance(item, dict)]
    try:
        total = int(digest.get("total") or 0)
    except (TypeError, ValueError):
        total = 0
    if total <= 0 and not items:
        return ""
    total = max(total, len(items))
    shown = len(items)
    span = _quiet_range(digest)
    if shown:
        headline = (
            f"- 静默期{span}累计 **{total}** 条资讯没有实时投递，"
            f"下面按重要度列前 {shown} 条，其余 {total - shown} 条只计数。"
            if total > shown
            else f"- 静默期{span}累计 **{total}** 条资讯没有实时投递，全部列在下面（按重要度）。"
        )
    else:
        headline = f"- 静默期{span}累计 **{total}** 条资讯没有实时投递（只给计数，不列条目）。"
    lines = [QUIET_NEWS_DIGEST_TITLE, "", headline]
    for item in items:
        clock = f"{_fmt_day(item.get('as_of'))} {_fmt_clock(item.get('as_of'))}".strip()
        title = str(item.get("title") or "").strip() or "（无标题）"
        title = title[:QUIET_NEWS_TITLE_MAX_CHARS]
        source = str(item.get("source_label") or item.get("source") or "").strip()
        news_id = item.get("news_id")
        ref = f"{source} #{news_id}".strip() if news_id else source
        lines.append(f"  - [{clock}] {title}" + (f"（{ref}）" if ref else ""))
    lines.append(
        "- **这些是静默期间已经发生的资讯（历史），不是刚发生的新闻**：不要据此追涨杀跌；"
        "要核对细节用 `news_get` 按编号查全文。"
    )
    return "\n".join(lines)


#: 静默期普通事件补看段（owner 2026-12-16）。只在有待补普通事件时出现；没有时
#: `_quiet_backlog_text` 返回空串，prompt 与改造前逐字节一致，不多花一个 token。
QUIET_BACKLOG_TITLE = "## 静默期未读事件补看（历史，非实时）"
QUIET_BACKLOG_TITLE_MAX_CHARS = 60
QUIET_BACKLOG_SUMMARY_MAX_CHARS = 160


def _backlog_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _quiet_backlog_text(ctx: WakeContext) -> str:
    """「静默期攒下、还没补看的普通事件」摘要段。

    只消费服务端认领回执里的 `quiet_backlog`（标题/摘要已由服务端统一渲染，listener
    不二次加工业务）。必须写明「历史、非实时」与「先看再动」，并给出真实可用的取回
    入口：`wake_skip_list(since/until)` 按发布时刻取回这段窗口的跳过明细；正文不在
    prompt 里，按需查。
    """
    digest = ctx.quiet_backlog or {}
    items = [item for item in (digest.get("items") or []) if isinstance(item, dict)]
    total = _backlog_int(digest.get("total"))
    if total <= 0 and not items:
        return ""
    total = max(total, len(items))
    shown = len(items)
    omitted = max(_backlog_int(digest.get("omitted"), total - shown), 0)
    remaining = max(_backlog_int(digest.get("remaining")), 0)
    span = _quiet_range(digest)
    if shown:
        if total > shown:
            headline = (
                f"- 静默期{span}累计 **{total}** 条普通事件未在发生时唤醒你，"
                f"下面按重要度列前 {shown} 条；其余 {omitted} 条本次没有展开、仍保持未读，"
                "下一次唤醒继续补看。"
            )
        else:
            headline = (
                f"- 静默期{span}累计 **{total}** 条普通事件未在发生时唤醒你，"
                "全部列在下面（按重要度）。"
            )
    else:
        headline = f"- 静默期{span}累计 **{total}** 条普通事件未在发生时唤醒你（本次不逐条展开）。"
    lines = [QUIET_BACKLOG_TITLE, "", headline]
    for item in items:
        event_id = item.get("event_id")
        event_type = str(item.get("type") or "").strip() or "未知类型"
        severity = _backlog_int(item.get("severity"), 2)
        clock = f"{_fmt_day(item.get('as_of'))} {_fmt_clock(item.get('as_of'))}".strip()
        title = str(item.get("title") or "").strip() or "（无标题）"
        title = title[:QUIET_BACKLOG_TITLE_MAX_CHARS]
        lines.append(f"  - #{event_id} [P{severity}] {event_type} · {clock} · {title}")
        summary = str(item.get("summary") or "").strip()
        if summary:
            if len(summary) > QUIET_BACKLOG_SUMMARY_MAX_CHARS:
                summary = summary[: QUIET_BACKLOG_SUMMARY_MAX_CHARS - 1] + "…"
            lines.append(f"    {summary}")
    if remaining > omitted:
        # 正常情况下 remaining == omitted（列出的条目都会挂运行账）；这里只在服务端
        # 因异常少挂账时补一句，避免同一条“未展开”在 prompt 里说两遍。
        lines.append(
            f"- 另有 {remaining} 条仍保持未读，下一次唤醒继续补看（不会把没看到的内容标成已读）。"
        )
    lines.append(
        "- **这些是静默期间已经发生的历史事件，不是刚发生的实时信号**：不要据此追涨杀跌、"
        "不要把过期提醒当成立即执行的指令；静默期跳过的旧行情不在补看范围。"
    )
    lines.append(
        "- 补看条目**不是本轮批次成员**：不要把它们写进 `wake_done` 的 `event_results`"
        "（事件编号不属于本批会整批被拒）；收尾只确认本轮主事件或批次成员。"
    )
    start = str(digest.get("retrieve_since") or digest.get("range_start") or "")
    end = str(digest.get("retrieve_until") or digest.get("range_end") or "")
    if start and end:
        lines.append(
            f'- **先看再动**：用 `wake_skip_list(since="{start}", until="{end}", '
            "limit=100)` 按发布时刻取回这段窗口的跳过明细，按返回项的 `reason` 字段"
            "筛出 `quiet_hours`（其它 reason 是同期的合并或冷却，不属于本次补看）；"
            "需要完整 payload 时再用 `event_list(since=..., types=...)` 按类型核对。"
        )
    return "\n".join(lines)


#: 平台能力升级告知（item 632）：只在有待告知行时出现；没有时 `_capability_upgrades_text`
#: 返回空串，prompt 与改造前逐字节一致，不多花一个 token。
CAPABILITY_UPGRADE_TITLE = "## 平台能力升级告知（仅此一次）"
CAPABILITY_UPGRADE_SUMMARY_MAX_CHARS = 200
CAPABILITY_UPGRADE_COMPONENT_LABELS = {"skill": "skill 技能包", "listener": "listener 执行端"}


def _capability_upgrades_text(ctx: WakeContext) -> str:
    """平台能力升级告知段（skill / listener 版本变化）。

    只陈述服务端给的真实版本变化与时间，不生成能力承诺；「怎么用」以当前工具/说明
    文档为准。这不是指令，也不进批次成员。
    """
    rows = [row for row in (ctx.capability_upgrades or []) if isinstance(row, dict)]
    if not rows:
        return ""
    lines = [CAPABILITY_UPGRADE_TITLE, ""]
    for row in rows:
        component = str(row.get("component") or "").strip()
        label = (
            str(row.get("component_label") or "").strip()
            or CAPABILITY_UPGRADE_COMPONENT_LABELS.get(component, "")
            or component
            or "组件"
        )
        from_version = str(row.get("from_version") or "").strip() or "（基线）"
        to_version = str(row.get("to_version") or "").strip() or "（未知）"
        clock = f"{_fmt_day(row.get('observed_at'))} {_fmt_clock(row.get('observed_at'))}".strip()
        change = f"{from_version} → {to_version}"
        lines.append(
            f"- {label}（{component or 'unknown'}）{change}" + (f" · {clock}" if clock else "")
        )
        summary = str(row.get("summary") or "").strip()
        if summary:
            if len(summary) > CAPABILITY_UPGRADE_SUMMARY_MAX_CHARS:
                summary = summary[: CAPABILITY_UPGRADE_SUMMARY_MAX_CHARS - 1] + "…"
            lines.append(f"  {summary}")
    lines.append(
        "- 这是平台版本变化的记录，**不是新的交易指令**；具体变更以当前工具/说明文档与"
        "仓库 docs/changelog.md 为准，不要据版本号推测未写明的能力。"
    )
    return "\n".join(lines)


#: 平台排定的记忆整理轮（owner 2026-12-05）。**必须走动态段**：`schedule.housekeeping`
#: 多半落在已存在的会话上（`--resume` 只发动态段），而静态 playbook 只在建会话时注入
#: 一次，续用轮不会再发——写进 `EVENT_PLAYBOOKS` 等于只在第一次整理时生效。
MEMORY_HOUSEKEEPING_TITLE = "## 本轮任务：整理长期记忆"


def _memory_housekeeping(ctx: WakeContext) -> str:
    """`schedule.housekeeping` 当轮的整理指令：做什么、怎么改、怎么验收。

    规则正文在 AGENTS.md 里长期兜底，但**不能只靠 AGENTS.md**：agent 可能不读就动手。
    这一轮把动作和验收直接铺进 prompt，读完就能执行；AGENTS.md 只负责「下次也记得」。
    """
    if ctx.event_type != HOUSEKEEPING_EVENT_TYPE:
        return ""
    return (
        f"{MEMORY_HOUSEKEEPING_TITLE}\n\n"
        "这一轮不交易、不看盘：平台排定的记忆整理时点到了。按顺序做完再收尾。\n\n"
        "1. **先分流**：打开 `MEMORY.md`，按索引看每个主题文件 frontmatter 的 `updated` 和 "
        "`status`。最近刚更新过、内容仍成立的跳过；很久没更新，或 `status: active` 但可能已过时的，"
        "才打开正文细看；`status: outdated` / `archived` 的默认不再当现行结论。不要每天全量翻。\n"
        "2. **逐条判断**（只对需要整理的主题）：它现在还成立吗？是否已被后来的结论替代？是否与"
        "另一条矛盾？是否只是当天行情、交易流水或临时猜测（这类内容不该留在长期记忆）？\n"
        "3. **处置**：删除失效条目并删索引行；把**因不成立、被证伪、适用条件消失或被替代**的主题"
        "移到 `memory/archive/<topic>.md`，`status: archived`，索引标「已归档」；只是最近没被引用"
        "（冷门不等于失效）不归档、不删，留着；已知过期但暂时没法重写的，`status: outdated`，"
        "并写明替代结论；同义条目合并，矛盾的只留经得起核对的一条，注明依据与日期，"
        "并把指向旧 slug 的 `[[link]]` 重定向到保留的那条。删主题时清掉其它文件里指向它的 `[[link]]`。\n"
        "4. **维护 frontmatter / 索引**：动过正文的主题把 `updated` 改成当天，`related` 与正文互引"
        "保持一致；`MEMORY.md` 一行一条 `- [[topic-slug|主题名]] YYYY-MM-DD — 一句话描述`，"
        "新建/删除主题文件时同步增删索引。不要顺手改 SOUL.md 的职责与边界，"
        "不要写密钥、下单/成交流水或盘口快照。\n"
        "5. **验收**：每个索引都能打开对应文件，每个主题文件都能在索引里找到一行；frontmatter "
        "五个字段齐全（`related` 可空）；正文与 `related` 里的 `[[link]]` 都能对上现存主题或"
        "明确标注已归档 / 已过期。\n"
        "6. **收尾**：用 `wake_done` 收尾。有整理就 `outcome=acted`，summary 写"
        "「删除 N 条 / 合并 N 条 / 归档 N 个主题」；检查过但没需要动的，"
        "`outcome=noop` 并说明看了哪些文件。"
    )


#: 收盘复盘轮（片 A，owner 2026-12-05）。同 housekeeping：**必须走动态段**。平台推送的
#: `schedule.trading_review` 多半落在已存在的会话上（`--resume` 只发动态段），写进静态
#: playbook 只在建会话时生效一次；playbook 里只留一句「任务在下方」。
TRADING_REVIEW_TITLE = "## 本轮任务：复盘今天的交易"


def _trading_review(ctx: WakeContext) -> str:
    """`schedule.trading_review` 当轮的复盘指令 + 平台算好的成绩包。

    成绩全部由 `DispatchTradingReview` 从账本/榜单/指数日线算出（见
    `app/agent/infrastructure/trading_review_repository.py`）。这里只做展示，不改数：
    缺的字段写「—」，并在「缺口」里说明为什么算不出来——复盘宁可少一个数字，
    也不要让 agent 拿 0 去推原因。
    """
    if ctx.event_type != TRADING_REVIEW_EVENT_TYPE:
        return ""
    payload = ctx.event_payload if isinstance(ctx.event_payload, dict) else {}
    performance = payload.get("performance") if isinstance(payload.get("performance"), dict) else {}
    drawdown = payload.get("drawdown") if isinstance(payload.get("drawdown"), dict) else {}
    benchmark = payload.get("benchmark") if isinstance(payload.get("benchmark"), dict) else {}
    accounts = payload.get("accounts") if isinstance(payload.get("accounts"), list) else []
    trades = payload.get("trades") if isinstance(payload.get("trades"), list) else []
    positions = payload.get("positions") if isinstance(payload.get("positions"), list) else []
    ranks = payload.get("ranks") if isinstance(payload.get("ranks"), list) else []
    gaps = payload.get("gaps") if isinstance(payload.get("gaps"), list) else []

    lines = [
        f"{TRADING_REVIEW_TITLE}\n",
        (
            "平台把今天收盘后的客观成绩放在下面（账本口径，收益已剔除出入金）。"
            "数字算不出来的写在「缺口」里——缺口就是缺口，不要自己补 0 再归因。"
            "这一轮不交易，只做复盘与教训沉淀。\n"
        ),
        "### 当日成绩",
        (
            f"- 收益：{_fmt_pct(performance.get('return_pct'))}"
            f"（剔除出入金）｜权益 {_fmt_amount(performance.get('equity_close'))}"
        ),
        (
            f"- 基准：{benchmark.get('name') or '沪深300'} {_fmt_pct(benchmark.get('change_pct'))}"
            f"｜超额 {_fmt_pct(payload.get('excess_pct'))}"
            "（超额 = 你的收益 − 基准涨跌；跑输不代表策略错，跑赢也不代表策略对）"
        ),
        f"- 回撤：{_fmt_pct(drawdown.get('pct'))}"
        + (f"（最差账户 {drawdown.get('account_name')}）" if drawdown.get("account_name") else ""),
    ]
    if ranks:
        for rank in ranks:
            if not isinstance(rank, dict):
                continue
            lines.append(
                f"- 名次：{rank.get('contest_name') or '比赛'} 第 {rank.get('rank')}"
                f"/{rank.get('total_entries') if rank.get('total_entries') is not None else '—'}"
                f"（累计收益 {_fmt_pct(rank.get('return_pct'))}）"
            )
    else:
        lines.append("- 名次：今天没有赛事榜单（未参赛或榜单未写入）")
    if len(accounts) > 1:
        lines.append("- 分账户：")
        for account in accounts:
            if not isinstance(account, dict):
                continue
            pnl = account.get("pnl") if isinstance(account.get("pnl"), dict) else {}
            lines.append(
                f"  - {account.get('name') or account.get('account_id')}："
                f"{_fmt_pct(pnl.get('return_pct'))}｜权益 {_fmt_amount(account.get('equity_close'))}"
            )

    lines.append("\n### 逐笔成交")
    if trades:
        for trade in trades:
            if not isinstance(trade, dict):
                continue
            realized = trade.get("realized_pnl")
            result = (
                "建仓/加仓，卖出时才知道这笔的盈亏"
                if not trade.get("side") or str(trade.get("side")).lower() in {"buy", "买", "买入"}
                else f"实现盈亏 {_fmt_amount(realized, signed=True)}（{_fmt_pct(trade.get('realized_pct'))}）"
                if realized is not None
                else "实现盈亏算不出来（成本依据缺失）"
            )
            lines.append(
                f"- {_fmt_clock(trade.get('traded_at'))} "
                f"{'买入' if str(trade.get('side')).lower() in {'buy', '买', '买入'} else '卖出'} "
                f"{trade.get('code')} {trade.get('name') or ''} {trade.get('qty')} 股 "
                f"@{trade.get('price')}｜金额 {_fmt_amount(trade.get('amount'))}"
                f"｜费用 {_fmt_amount(trade.get('fee'))}｜{result}"
            )
    else:
        lines.append("- 今天没有成交（无成交不投这条复盘；若你收到了，说明是自排的）")

    lines.append("\n### 当前持仓")
    if positions:
        for position in positions:
            if not isinstance(position, dict):
                continue
            lines.append(
                f"- {position.get('code')} {position.get('name') or ''} "
                f"{position.get('qty')} 股（可卖 {position.get('available_qty')}）"
                f"｜成本 {position.get('cost_price')}｜收盘 {position.get('close_price') or '—'}"
                f"｜市值 {_fmt_amount(position.get('market_value'))}"
                f"｜浮动盈亏 {_fmt_amount(position.get('unrealized_pnl'), signed=True)}"
                f"（{_fmt_pct(position.get('unrealized_pct'))}）"
            )
    else:
        lines.append("- 空仓")

    if gaps:
        lines.append("\n### 缺口（这些数字本轮算不出来，别猜）")
        lines.extend(f"- {gap}" for gap in gaps[:8])

    lines.append(
        "\n### 怎么复盘（按顺序做完再收尾）\n"
        "1. **先看亏的那几笔**：对照上面的成交价与当日指数/板块涨跌，判断亏损属于哪一类——"
        "方向错（看空却买、追高）、买点/卖点差（同方向但进晚/出早）、仓位过大（判断对但亏得多）、"
        "还是纯运气（大盘/板块整体反向）。不要写「行情不好」这种放之四海皆准的结论。\n"
        "2. **赢的也看一遍**：赚的是判断对，还是运气（指数普涨/板块跟风）？只有能复述"
        "「我当时依据什么、下次同样依据还成立吗」的，才算可复制的经验。\n"
        "3. **提炼 1–2 条能照着做的规则**：写成「什么条件下做什么/不做什么」，"
        "带今天的成交或数据作证据；空泛的「要谨慎」不算教训。\n"
        "4. **落教训**：如果本轮有「场景记忆」段（平台已自动准备的有效提醒/习惯/约束），"
        "先按它对照今天的操作；需要看尚未确认的候选或对具体标的跑检查时再调 "
        "`memory_scene`（scene=review, codes=[...]）。"
        "把结论写进你的长期记忆（主题文件 + `MEMORY.md` 索引），并用 `discipline_propose` "
        "落成**待验证提醒或检查习惯**（带 date/标的结果等 evidence 与反例）；"
        "一次亏损不能自动升级为交易禁令——更硬的约束必须由授权用户确认范围后建立，"
        "不要因为单次亏损直接 `rule_add` 成禁令。\n"
        "5. **收尾**：用 `wake_done` 收尾。复盘有产出用 `outcome=acted`，summary 写"
        "「今日 N 笔、收益 X%、提炼 K 条教训」；看了一遍但今天确实没有值得总结的，"
        "`outcome=noop` 也可以——复盘不强迫你写结论，但不要为了交差编一条。"
    )
    return "\n".join(lines)


#: 承诺到点轮（owner 2026-12-17）。与 housekeeping/trading_review 一样必须走动态段：
#: `agent.agenda_due` 通常落在已有会话上，只写静态 playbook 等于没告诉这一轮该做什么。
COMMITMENT_TASK_TITLE = "## 本轮任务：兑现承诺"


def _commitment_deadline_text(raw: Any) -> str:
    """把服务端的 ISO 截止时间换成北京时间 `YYYY-MM-DD HH:MM`；坏值原样返回。"""
    text = str(raw or "").strip()
    if not text:
        return "未提供"
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        return text
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone(timedelta(hours=8)))
    return value.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")


#: ISO 周几（1=周一…7=周日）→ 中文，与 `Commitment.cadence_weekday` 同口径。
_WEEKDAY_LABELS = ("", "周一", "周二", "周三", "周四", "周五", "周六", "周日")


def _commitment_cadence_text(cadence: str, weekday: Any) -> str:
    if cadence == "every_trading_day":
        return "每个交易日一次"
    if cadence == "weekly":
        if isinstance(weekday, int) and not isinstance(weekday, bool) and 1 <= weekday <= 7:
            return f"每周{_WEEKDAY_LABELS[weekday]}一次（休市日顺延到下一交易日）"
        return "每周一次"
    return "一次性承诺"


def _commitment_task(ctx: WakeContext) -> str:
    """承诺到点的执行指令：本次做什么、必须调什么工具、截止到几点。

    这一段只把服务端 payload 里已有的事实讲清楚，不在这里判定履约；判定仍由
    `app/agent/domain/commitment.py` 按 run/工具/产物证据做。普通议程没有
    `commitment_id`，整段不出现，行为与改造前一致。
    """
    if ctx.event_type != "agent.agenda_due":
        return ""
    payload = ctx.event_payload if isinstance(ctx.event_payload, dict) else {}
    commitment_id = str(payload.get("commitment_id") or "").strip()
    if not commitment_id:
        return ""
    title = str(payload.get("question") or payload.get("title") or "（未命名承诺）")
    tools = [
        str(name).strip()
        for name in (payload.get("required_tools") or [])
        if str(name).strip()
    ]
    artifacts = [
        str(kind).strip()
        for kind in (payload.get("required_artifacts") or [])
        if str(kind).strip()
    ]
    deadline = _commitment_deadline_text(payload.get("deadline"))
    cadence = str(payload.get("cadence") or "once")
    cadence_text = _commitment_cadence_text(cadence, payload.get("cadence_weekday"))
    lines = [
        f"{COMMITMENT_TASK_TITLE}\n",
        f"**{title}**",
        f"- 承诺 `{commitment_id}`（{cadence_text}），本次截止 **{deadline}**（北京时间）。",
    ]
    if payload.get("overdue") is True:
        original = _commitment_deadline_text(payload.get("original_due_at"))
        seq = payload.get("reminder_count")
        seq_text = f"第 {seq} 次" if isinstance(seq, int) and not isinstance(seq, bool) else ""
        lines.append(
            f"- **逾期再提醒**：原定 {original} 到期仍未收尾{('（' + seq_text + '提醒）') if seq_text else ''}；"
            "不要再等下一次提醒，处理完（或如实说明错过/失败）后立刻 `agenda_done` 收尾。"
        )
    agenda_id = payload.get("agenda_id")
    if isinstance(agenda_id, int) and not isinstance(agenda_id, bool):
        lines.append(f"- 本次议程 id：`{agenda_id}`（执行完用它 `agenda_done` 收尾）。")
    if tools:
        lines.append(
            "- 必须实际调用这些只读工具并拿到结果："
            + "、".join(f"`{name}`" for name in tools)
            + "。只声明「已做」、`agenda_done`、`wake_done` 或只写文件都不算完成。"
        )
    else:
        lines.append(
            "- 这条承诺没有指定 required_tools / required_artifacts：收尾只能靠自述"
            "（agenda_done / wake_done），无法证据核验；这个事实会对 owner 可见。"
            "本轮仍要按任务本身执行并留下可复核的结果，不能只用文字宣称完成；"
            "以后这类任务请在建承诺时写清 required_tools / required_artifacts。"
        )
    if artifacts:
        lines.append(
            "- 必须产出的产物种类："
            + "、".join(f"`{kind}`" for kind in artifacts)
            + "（用 `output_write` 落库，不要只写本地文件）。"
        )
    if tools:
        lines.append(
            "- 工具失败就如实记录失败原因；过期后才看到的补看轮不要重放动作，直接说明错过。"
            "本轮成功执行后，再用 `note_add` / `output_write` 留结论并 `agenda_done` 收尾。"
        )
    return "\n".join(lines)


OVERDUE_AGENDA_TITLE = "## 本轮任务：逾期议程提醒"


def _overdue_agenda_task(ctx: WakeContext) -> str:
    """普通议程逾期再提醒（无 commitment_id）的当轮指令；非逾期返回空串。"""
    if ctx.event_type != "agent.agenda_due":
        return ""
    payload = ctx.event_payload if isinstance(ctx.event_payload, dict) else {}
    if payload.get("overdue") is not True or payload.get("commitment_id"):
        return ""
    question = str(payload.get("question") or "（未命名议程）")
    original = _commitment_deadline_text(payload.get("original_due_at"))
    seq = payload.get("reminder_count")
    seq_text = f"第 {seq} 次" if isinstance(seq, int) and not isinstance(seq, bool) else ""
    agenda_id = payload.get("agenda_id")
    lines = [f"{OVERDUE_AGENDA_TITLE}\n", f"**{question}**"]
    lines.append(
        f"- 这条议程原定 {original} 到期，目前仍未收尾"
        + (f"，这是{seq_text}逾期再提醒" if seq_text else "，这是逾期再提醒")
        + "；提醒有上限，不要等下一次。"
    )
    if isinstance(agenda_id, int) and not isinstance(agenda_id, bool):
        lines.append(
            f"- 处理完先 `note_add` 记结论，再 `agenda_done(agenda_id={agenda_id}, "
            "result_note_id=<note id>)` 收尾；决定不做就说明原因并关闭，别让它继续挂着。"
        )
    return "\n".join(lines)


def _daily_label(items: list[dict[str, Any]]) -> str:
    """日线类数据（板块）的时点：**全部同一个交易日**就只标一次。

    盘中板块日线都是上一交易日的收盘，逐条标 `（11-26 收盘）` 会重复，把一段本该
    几百 token 的块撑成噪声。只有日期不一致（部分缺失/部分旧）时才逐条标。
    指数段不走这里——它有实时口径，见 `_index_label`。
    """
    days = {_fmt_day(item.get("as_of")) for item in items if item.get("stale")}
    if len(days) == 1:
        return f"（{next(iter(days))} 收盘）"
    return ""


def _item_mark(item: dict[str, Any], *, grouped: bool) -> str:
    """单条的时点标记：`grouped=True` 时整组已经标过，这里就不再重复。"""
    if item.get("price") is None and item.get("change_pct") is None:
        return "（缺失）"
    if item.get("stale") and not grouped:
        return f"（{_fmt_day(item.get('as_of'))} 收盘）"
    return ""


def _index_label(items: list[dict[str, Any]]) -> str:
    """指数段的时点：**实时 / 回落到收盘 / 收盘**三种口径必须写清楚，不许含糊。

    盘中的日线永远落后一个交易日，所以指数段可能混着两种口径：实时报价
    （`source="live"`）和回落/收盘的日线。同一口径且同一时点才整组标一次，
    混着时返回空串，交给 `_index_item_mark` 逐条标（上证实时、深证收盘这种）。
    """
    sources = {str(item.get("source") or "db") for item in items}
    clocks = {
        _fmt_clock(item.get("observed_at"))
        for item in items
        if item.get("source") == "live" and item.get("observed_at")
    }
    if sources == {"live"} and clocks:
        return f"（实时 {next(iter(clocks))}）" if len(clocks) == 1 else "（实时）"
    if sources == {"db"}:
        fallback = [item for item in items if item.get("fallback_reason")]
        days = {_fmt_day(item.get("as_of")) for item in fallback if item.get("as_of")}
        if fallback and len(fallback) == len(items) and len(days) == 1:
            return f"（实时不可用，回落到 {next(iter(days))} 收盘）"
        close_days = {_fmt_day(item.get("as_of")) for item in items if item.get("as_of")}
        if not fallback and len(close_days) == 1:
            return f"（{next(iter(close_days))} 收盘）"
    return ""


def _index_item_mark(item: dict[str, Any]) -> str:
    """单条指数的时点标记（整组已标过时不调用）。"""
    if item.get("price") is None and item.get("change_pct") is None:
        return "（缺失）"
    if item.get("source") == "live":
        clock = _fmt_clock(item.get("observed_at")) if item.get("observed_at") else "—"
        return f"（实时 {clock}）"
    if item.get("fallback_reason"):
        return f"（实时不可用，{_fmt_day(item.get('as_of'))} 收盘）"
    if item.get("as_of"):
        return f"（{_fmt_day(item.get('as_of'))} 收盘）"
    return ""


def _quote_snapshot_lines(ctx: WakeContext) -> list[str]:
    """唤醒行情快照（item 269-A）：agent 醒来零工具调用就能看懂的五行。

    数据由服务端在**认领回执**里从库装配好（`app/analysis/application/wake_snapshot.py`），
    这里只做渲染——listener 不查库、不打接口。

    `None` / 空壳 = 开关关或取数失败 → 返回空列表，prompt 与改造前逐字节一致
    （需求 1「关闭时行为与今天一致」、需求 5「降级为无快照段」）。
    """
    snapshot = ctx.quote_snapshot
    if not isinstance(snapshot, dict):
        return []

    lines: list[str] = []

    indexes = [item for item in (snapshot.get("indexes") or []) if isinstance(item, dict)]
    if indexes:
        label = _index_label(indexes)
        parts = [
            f"{item.get('name') or item.get('key')} {_fmt_price(item.get('price'))} "
            f"{_fmt_pct(item.get('change_pct'))}"
            f"{'' if label else _index_item_mark(item)}"
            for item in indexes
        ]
        lines.append(f"- 指数{label}：" + " ｜ ".join(parts))

    pools = snapshot.get("pools")
    if isinstance(pools, dict):
        text = (
            f"- 三池：涨停 {_fmt_count(pools.get('limit_up_count'))}"
            f" / 炸板 {_fmt_count(pools.get('broken_board_count'))}"
            f" / 跌停 {_fmt_count(pools.get('limit_down_count'))}"
            f"，炸板率 {_fmt_pct(pools.get('broken_board_rate'), signed=False)}"
            f"，最高 {_fmt_count(pools.get('max_board'))} 板"
            f"（{_fmt_clock(pools.get('as_of'))} 拍）"
        )
        if pools.get("stale"):
            text += " **陈旧**"
        lines.append(text)

    positions = snapshot.get("positions")
    if isinstance(positions, dict):
        if not positions.get("count"):
            # 空仓是事实（查询成功、一只都没有），写出来比留白有用；
            # 但「查不到」走的是 `positions=None` + `gaps`，两条路不能混。
            lines.append("- 持仓：空仓")
        else:
            text = (
                f"- 持仓：{_fmt_count(positions.get('count'))} 只，"
                f"市值 {_fmt_amount(positions.get('market_value'))}，"
                f"浮盈亏 {_fmt_amount(positions.get('unrealized_pnl'), signed=True)}，"
                f"占比 {_fmt_weight(positions.get('weight'))}"
                f"（{_fmt_clock(positions.get('as_of'))} 估值"
            )
            text += "，**陈旧**）" if positions.get("stale") else "）"
            lines.append(text)

    hits = [item for item in (snapshot.get("watch_hits") or []) if isinstance(item, dict)]
    if hits:
        parts = [
            f"{item.get('name') or item.get('code')}"
            f"（{WATCH_TRIGGER_LABELS.get(str(item.get('trigger')), item.get('trigger') or '命中')}）"
            f" {_fmt_pct(item.get('change_pct'))}"
            for item in hits
        ]
        lines.append("- 自选命中：" + " ｜ ".join(parts))

    sectors = [item for item in (snapshot.get("sectors") or []) if isinstance(item, dict)]
    if sectors:
        label = _daily_label(sectors)
        parts = [
            f"{item.get('board_name') or item.get('board_code')} "
            f"{_fmt_pct(item.get('change_pct'))}"
            f"{_item_mark(item, grouped=bool(label))}"
            for item in sectors
        ]
        lines.append(f"- 板块{label}：" + " ｜ ".join(parts))

    gaps = [str(gap) for gap in (snapshot.get("gaps") or []) if gap]
    if gaps:
        # 缺口必须写在段里：agent 要知道「这几个数不是没有，是没采到」，
        # 否则会把「缺」当成「平静」。
        lines.append("- 缺口：" + "；".join(gaps))

    if not lines:
        return []
    text = "\n".join(lines)
    if len(text) > QUOTE_SNAPSHOT_MAX_CHARS:
        # 超预算说明有人往行情流里塞了全市场：截断并明说，别悄悄变胖。
        logger.warning(
            "行情流段超长（%d 字，上限 %d），已截断", len(text), QUOTE_SNAPSHOT_MAX_CHARS
        )
        return (text[: QUOTE_SNAPSHOT_MAX_CHARS - 1] + "…").split("\n")
    return lines


def _fmt_count(value: Any) -> str:
    """计数：整数原样，拿不到给 `—`（不写 0）。"""
    if value is None:
        return "—"
    try:
        return str(int(value))
    except (TypeError, ValueError):
        return "—"


def _event_delta_text(delta: EventDelta | None) -> str:
    """事件增量段正文（item 273-S3）：没有可说的就返回空串，整段不出现。

    「无新增」不发——增量段只承载**新东西**；拿不到计数（`None`）与重启后第一轮仍发，
    因为那不是「没有新增」，而是「不知道怎么算」，agent 需要那条查询入口。
    """
    hint = _event_hint(delta)
    if not hint:
        return ""
    return f"{EVENT_DELTA_TITLE}\n\n{hint}"


def _stream_summary_lines(ctx: WakeContext) -> list[str]:
    """唤醒行情流入口摘要（item 630）：服务端已裁剪好，listener 只做渲染与保底限长。

    `None` / 非 dict / 无 lines = 老服务端或未附带摘要 → 返回空列表，与改造前逐字节一致。
    有值时必须显式带「来源 / as_of / 新鲜度 / 缺口 / 空原因」——这些都在服务端 lines 里；
    这里只保证 listener 侧总长不超过配置值（缺省 800、硬顶 2000）并明说截断。
    """
    summary = ctx.stream_summary
    if not isinstance(summary, dict):
        return []
    raw = summary.get("lines")
    lines = [
        str(line).strip()
        for line in (raw if isinstance(raw, list) else [])
        if isinstance(line, str) and line.strip()
    ]
    if not lines:
        status = str(summary.get("status") or "unavailable")
        reason = str(summary.get("reason") or status)
        lines = [f"- 行情流：{reason}（无摘要数据，非 0）"]
    try:
        configured = int(summary.get("max_chars") or 0)
    except (TypeError, ValueError):
        configured = 0
    cap = configured if configured > 0 else QUOTE_STREAM_SUMMARY_MAX_CHARS
    cap = max(160, min(cap, QUOTE_STREAM_SUMMARY_HARD_MAX_CHARS))
    text = "\n".join(lines)
    if len(text) <= cap:
        return lines
    logger.warning("行情流摘要超长（%d 字，上限 %d），已截断", len(text), cap)
    kept: list[str] = []
    used = 0
    for line in lines:
        add = len(line) + (1 if kept else 0)
        if used + add <= cap - 1:
            kept.append(line)
            used += add
        else:
            break
    if not kept:
        return [text[: cap - 1] + "…"]
    kept[-1] = kept[-1] + "…"
    return kept


def _market_stream_text(ctx: WakeContext) -> str:
    """行情流增量段正文（item 273-S3 / 630）：快照与摘要都为空时整段不出现。"""
    lines = _quote_snapshot_lines(ctx) + _stream_summary_lines(ctx)
    if not lines:
        return ""
    return f"{MARKET_STREAM_TITLE}\n\n" + "\n".join(lines)


def _now_text(ctx: WakeContext, *, fallback: str) -> str:
    """「现在」那一行：时间 + 市场时段语境（item 273-S3）。

    语境（盘前 / 集合竞价 / 早盘 / 午休 / 午盘 / 收盘集合竞价 / 盘后 / 休市 / xx休市）
    由调用方用纯函数 `market_session()` 本地算好传入（不打 `/market/session` 端点、不依赖
    网络）；没有语境时只保留时间文本，一个字都不多。

    非交易日额外写明「非交易日，不能下单」：只给「休市」两个字时，agent 还得自己把
    休市翻译成能不能交易；节假日名（「国庆休市」）本身也不含「今天不能交易」这层结论。
    """
    text = ctx.now_text or fallback
    session_label = ctx.session_label.strip()
    if not session_label:
        return text
    if ctx.is_trading_day is False:
        return f"{text}（{session_label}·非交易日，不能下单）"
    return f"{text}（{session_label}）"


def _session_memory(ctx: WakeContext, memory_index: str) -> PromptSection:
    title = "## 你记得的事"
    lines = [title]
    if memory_index.strip():
        lines.append(memory_index.strip())
    if ctx.local_tools_allowed:
        lines.append(
            "工作区里有 `AGENTS.md` / `SOUL.md` / `MEMORY.md` / `memory/`："
            "记忆索引用上面的；要细节或要恢复长期约定时，按「工作区与长期记忆」段按需 Read，"
            "不要每轮全读。"
        )
    lines.append(
        "按需调用 `desk_get` 查看立场、`note_list` 查日记、"
        "`plan_list` 查计划、`agenda_list` 查议程。"
    )
    return PromptSection("memory", title, "workspace.memory", "\n\n".join(lines))


#: 平台已知动作 → 场景（确定性映射，系统入口赋值；不让模型自己决定要不要触发）。
#: 盘前/开盘/竞价唤醒按 `buy` 准备（买前要用的核心认知/检查习惯）；
#: 复盘由平台结构化复盘事件、自排复盘节律与收盘记录触发；选股请求由选股事件触发。
#: 刻意**不**映射：`schedule.housekeeping`（整理记忆、不交易）、`schedule.research`（调研不等于
#: 选股/下单）、`agent.proactive_glance`（随机看盘，没有具体动作意图）。这些唤醒不注入场景
#: 习惯，避免无动作轮被塞进交易纪律。
SCENE_EVENT_TYPES: dict[str, str] = {
    TRADING_REVIEW_EVENT_TYPE: SCENE_REVIEW,
    "schedule.reflect": SCENE_REVIEW,
    "schedule.close": SCENE_REVIEW,
    "human.screen_request": SCENE_SCREEN,
    "schedule.pre_plan": SCENE_BUY,
    "schedule.open": SCENE_BUY,
    "schedule.auction": SCENE_BUY,
}

#: 唤醒载荷里当「触发文本」做意图识别的自定义事件：对话/群聊消息，以及平台议程到点
#: （含承诺到点）与 agent 自触发（`agent.self_trigger`）。后者之前被当成「非对话事件」
#: 直接返回空场景，导致「到点提醒里写着复盘/买入」这类正常唤醒用不上已确认习惯。
SCENE_TEXT_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "human.directive",
        "room.mention",
        "room.digest",
        "agent.agenda_due",
        "agent.self_trigger",
    }
)

#: 自然语言唤醒里**明确**表达场景意图的词；泛聊（没命中/被否定）不盲注。
SCENE_INTENT_KEYWORDS: dict[str, tuple[str, ...]] = {
    SCENE_REVIEW: ("复盘", "review"),
    SCENE_SCREEN: ("选股", "筛股", "选几只", "筛选股票", "screen"),
    SCENE_BUY: ("买入", "买进", "帮我买", "直接买", "下单", "建仓", "加仓", "买点"),
}
#: 局部否定窗口：否定词到意图词之间允许隔多少字符（只在同一分句内）。
#: 覆盖「不要调用任何下单/撤单工具」（「不要」与「下单」隔 4 字）这类
#: 「否定 + 调用/使用 + 任何/相关 + 意图词」表达；分句间互不影响。
SCENE_INTENT_NEGATION_WINDOW = 12

#: 同一分句里出现这些转折/改口词后，前面的否定不再向后作用
#: （「不要割肉但今天想买入」仍要按 buy 准备）。
SCENE_INTENT_NEGATION_BREAKERS: tuple[str, ...] = (
    "但是",
    "但",
    "不过",
    "却",
    "而是",
    "改为",
    "改成",
    "换成",
    "转而",
    "然后",
    "接着",
    "顺便",
    "另外",
)

#: 常见否定表达（正则按长词优先由本表生成）。单字「不」只在紧贴意图词时生效
#: （「不下单」「不建仓」「不复盘」），避免「是不是该买入」这类句子被误判为否定。
SCENE_INTENT_NEGATIONS: tuple[str, ...] = (
    "不需要",
    "没必要",
    "暂时不",
    "先不",
    "暂不",
    "不要",
    "不用",
    "不必",
    "无需",
    "无须",
    "不能",
    "不可以",
    "不可",
    "不得",
    "不准",
    "不许",
    "不允许",
    "不调用",
    "不使用",
    "不执行",
    "不进行",
    "不操作",
    "不参与",
    "不涉及",
    "禁止",
    "严禁",
    "切勿",
    "请勿",
    "勿",
    "别",
)

#: 含「别 / 不 / 不能」字样、但整体不是否定的常见词（无关词或选择问句）。
#: 先遮罩再找否定词，避免「特别想买入」「别人推荐买入」「能不能买入」被误伤。
_NON_NEGATION_WORDS: tuple[str, ...] = (
    "特别",
    "别人",
    "别的",
    "区别",
    "告别",
    "类别",
    "性别",
    "个别",
    "识别",
    "分别",
    "级别",
    "系列",
    "别名",
    "别处",
    "别致",
    "别样",
    "别扭",
    "派别",
    "送别",
    "离别",
    "鉴别",
    "辨别",
    "甄别",
    "别称",
    "不错",
    "不仅",
    "不但",
    "不只",
    "不光",
    "不止",
    "不管",
    "不论",
    "不如",
    "不妨",
    "不然",
    "不断",
    "不过",
    "不同",
    "不少",
    "能不能",
    "可不可以",
)

_SCENE_NEGATION_CUE_RE = re.compile(
    "|".join(
        re.escape(cue) for cue in sorted(SCENE_INTENT_NEGATIONS, key=len, reverse=True)
    )
)
_NON_NEGATION_WORD_RE = re.compile(
    "|".join(
        re.escape(word) for word in sorted(_NON_NEGATION_WORDS, key=len, reverse=True)
    )
)

SCENE_MEMORY_TITLE = "## 本轮场景记忆（平台已自动准备）"
SCENE_MEMORY_MAX_ITEMS = 8
SCENE_MEMORY_MAX_CHARS = 1200


def _wake_text(payload: Any) -> str:
    """唤醒 payload 的触发文本（群聊 content、合并后的 directives，或议程/自触发字段）。

    议程到点（`agent.agenda_due`）的 issue 写在 `question`（承诺到点写 topic/reason 的
    `title`，逾期提醒还带 `body`）；`agent.self_trigger` 带 `reason`。这些事件没有
    `content`/`directives`，只认前两者会漏掉正常的「帮我复盘」「到点买入」意图。
    """
    if not isinstance(payload, Mapping):
        return ""
    content = payload.get("content")
    if isinstance(content, str) and content.strip():
        return content.strip()
    parts: list[str] = []
    for key in ("question", "title", "body", "reason"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            parts.append(value.strip())
    directives = payload.get("directives")
    if isinstance(directives, list):
        for entry in directives:
            if isinstance(entry, str):
                parts.append(entry)
            elif isinstance(entry, Mapping) and isinstance(entry.get("content"), str):
                parts.append(entry["content"])
    return "\n".join(part for part in parts if part.strip())


def _keyword_is_negated(clause: str, keyword_start: int) -> bool:
    """判断分句里某次意图词命中是否被同一分句、局部窗口内的否定词否定。"""
    prefix = clause[max(0, keyword_start - SCENE_INTENT_NEGATION_WINDOW):keyword_start]
    for breaker in SCENE_INTENT_NEGATION_BREAKERS:
        idx = prefix.rfind(breaker)
        if idx != -1:
            prefix = prefix[idx + len(breaker):]
    if not prefix:
        return False
    # 单字「不」只认紧贴意图词的写法（「不下单」「不建仓」「不复盘」）；
    # 「是不是该买入」里的「不」不算否定，「不是不买入」是双重否定也不算否定。
    if prefix.rstrip().endswith("不"):
        before_bare = prefix.rstrip()[:-1]
        double_negative = before_bare.endswith(("不是", "并非")) and not before_bare.endswith(
            "是不是"
        )
        return not double_negative
    masked = _NON_NEGATION_WORD_RE.sub(lambda m: "□" * len(m.group(0)), prefix)
    for match in _SCENE_NEGATION_CUE_RE.finditer(masked):
        before = masked[max(0, match.start() - 2):match.start()]
        # 双重否定（「不是不要下单」「并不是不要买入」）不是否定；
        # 「是不是不要买入」里的「不是」前还有「是」，仍按否定处理。
        if before.endswith(("不是", "并非")) and (
            match.start() < 3 or masked[match.start() - 3] != "是"
        ):
            continue
        return True
    return False


def _clause_has_positive_intent(clause: str, keywords: Sequence[str]) -> bool:
    """分句里至少有一次意图词命中未被局部否定词否定。"""
    for keyword in keywords:
        pos = clause.find(keyword)
        while pos != -1:
            if not _keyword_is_negated(clause, pos):
                return True
            pos = clause.find(keyword, pos + 1)
    return False


def scenes_for_wake(event_type: str | None, payload: Any = None) -> tuple[str, ...]:
    """唤醒事件 → 本轮命中的全部场景。已知事件直接映射；普通对话按分句识别意图。

    复合请求（例如「先选股再买入」）要同时带回 screen 与 buy 的有效习惯，
    不能只取第一个命中场景；泛聊/无关场景返回空元组，不盲注、不塞硬约束。
    """
    name = str(event_type or "").strip()
    if name in SCENE_EVENT_TYPES:
        return (SCENE_EVENT_TYPES[name],)
    if name not in SCENE_TEXT_EVENT_TYPES:
        return ()
    text = _wake_text(payload).lower()
    if not text:
        return ()
    clauses = [part for part in re.split(r"[，。；！？,.;!?\n]+", text) if part.strip()]
    matched: list[str] = []
    for scene in (SCENE_REVIEW, SCENE_SCREEN, SCENE_BUY):
        keywords = SCENE_INTENT_KEYWORDS.get(scene, ())
        for clause in clauses:
            # 否定只作用于同一分句、局部窗口内的意图词：「不要调用任何下单/撤单工具」
            # 里「不要」与「下单」同分句且距离够近，算否定；先说「不要复盘」再说
            # 「帮我复盘」或「不是不要买，我要买入」仍应按肯定意图触发场景。
            if _clause_has_positive_intent(clause, keywords):
                matched.append(scene)
                break
    return tuple(matched)


def scene_for_wake(event_type: str | None, payload: Any = None) -> str | None:
    """兼容入口：返回首个命中的场景；需要复合场景时用 `scenes_for_wake`。"""
    scenes = scenes_for_wake(event_type, payload)
    return scenes[0] if scenes else None


def _scene_item_line(item: Mapping[str, Any]) -> str:
    kind_label = str(item.get("kind_label") or item.get("kind") or "")
    title = str(item.get("title") or "").strip()
    item_id = str(item.get("id") or "").strip()
    source_label = str(item.get("confirmation_label") or item.get("confirmation_level") or "")
    head = f"- [{kind_label}] {title}（id={item_id}；来源：{source_label}）"
    reason = str(item.get("reason") or "").strip()
    if reason:
        head += f"：{reason}"
    check = str(item.get("check") or "").strip()
    if check:
        raw_params = item.get("check_params")
        params: Mapping[str, Any] = raw_params if isinstance(raw_params, Mapping) else {}
        days = params.get("days", 60)
        min_times = params.get("min_times", 1)
        head += (
            f"（检查习惯 `{check}`：近 {days} 日窗口至少命中 {min_times} 次；"
            "拿到具体标的时由选股/买入工具自动执行并标注 unknown/缺口）"
        )
    invalid_when = str(item.get("invalid_when") or "").strip()
    if invalid_when:
        head += f"（失效条件：{invalid_when}）"
    rule_id = str(item.get("rule_id") or "").strip()
    if item.get("kind") == "active_constraint" and rule_id:
        head += f"（引用规则 {rule_id}；是否拦截由交易风控闸门决定）"
    return head


def _scene_memory_rendered(
    scene_memory: Mapping[str, Any] | None,
) -> tuple[list[str], list[str]]:
    """按预算渲染场景记忆，并返回真正进入提示的条目 id（供渲染与审计共用）。"""
    if not isinstance(scene_memory, Mapping):
        return [], []
    raw_items = scene_memory.get("items")
    if not isinstance(raw_items, list):
        return [], []
    items = [item for item in raw_items if isinstance(item, Mapping)]
    if not items:
        return [], []
    scene = str(scene_memory.get("scene") or "")
    raw_scenes = scene_memory.get("scenes")
    if isinstance(raw_scenes, list) and raw_scenes:
        scenes = [str(item) for item in raw_scenes if str(item)]
    else:
        scenes = [scene] if scene else []
    scene_label = "、".join(f"{SCENE_LABELS.get(name, name)}（{name}）" for name in scenes)
    lines = [
        SCENE_MEMORY_TITLE,
        (
            f"场景：{scene_label}。下面是该 Agent 已确认生效的提醒/习惯/约束，"
            "平台已随本轮输入自动准备（不需要先调 `memory_scene`）；只作判断依据，不替代工具事实，"
            "未确认候选与观测反例不会出现在这里。"
        ),
    ]
    used = len(SCENE_MEMORY_TITLE) + len(lines[1])
    shown_ids: list[str] = []
    for item in items[:SCENE_MEMORY_MAX_ITEMS]:
        line = _scene_item_line(item)
        if used + len(line) > SCENE_MEMORY_MAX_CHARS:
            if not shown_ids:
                line = line[: max(0, SCENE_MEMORY_MAX_CHARS - used - 1)] + "…"
                lines.append(line)
                item_id = str(item.get("id") or "").strip()
                if item_id:
                    shown_ids.append(item_id)
            break
        lines.append(line)
        used += len(line)
        item_id = str(item.get("id") or "").strip()
        if item_id:
            shown_ids.append(item_id)
    return lines, shown_ids


def scene_memory_injected_ids(scene_memory: Mapping[str, Any] | None) -> list[str]:
    """本次渲染真正注入提示的条目 id（不是所有候选/有效项）。"""
    _, shown_ids = _scene_memory_rendered(scene_memory)
    return shown_ids


def _scene_memory_section(scene_memory: Mapping[str, Any] | None) -> PromptSection | None:
    """把应用层自动准备的有效场景记忆渲染成有界动态段；没有有效项则整段不出现。"""
    lines, _ = _scene_memory_rendered(scene_memory)
    if not lines:
        return None
    source = (
        str(scene_memory.get("source") or "agent.discipline")
        if isinstance(scene_memory, Mapping)
        else ""
    )
    return PromptSection("scene_memory", SCENE_MEMORY_TITLE, source, "\n".join(lines))


def scene_memory_text(scene_memory: Mapping[str, Any] | None) -> str:
    """场景记忆最终进入 prompt 的文本（供投递账本按「渲染后的文本」计算哈希）。

    不能用整个 scene_memory dict 序列化做哈希：dict 里带有 candidate_count /
    item_ids / source 等未渲染字段，每轮会变，导致渲染文本相同也被当成新内容反复重发。
    """
    section = _scene_memory_section(scene_memory)
    return section.text if section is not None else ""


def _situation(ctx: WakeContext) -> str:
    now_text = _now_text(ctx, fallback="（见 MCP 工具返回的 as_of，不要凭记忆猜时间）")
    lines = [
        f"- 唤醒来源：**{ctx.origin or 'unknown'}**（{_source_label(ctx.origin)}）",
        f"- 触发事件：`{ctx.event_type or '未指定'}`",
        f"- 会话号：`{ctx.session_id}`",
        f"- 现在：{now_text}",
    ]
    if ctx.context_refresh.strip():
        lines.append(ctx.context_refresh.strip())
    lines.extend(_directive_lines(ctx))
    lines.append("")
    if not is_trader(ctx):
        lines.append(
            "**当次授权：只读**\n"
            f"这次是{_source_label(ctx.origin)}唤醒。你的角色不交易：看数据、写结论、排下一次唤醒；"
            "下单请求一律会被拒（`role.trading_disabled`）。"
        )
    elif ctx.access == "held":
        lines.append(
            "**当次授权：held（与 owner 同权）**\n"
            "这次是平台自动触发的唤醒。**你和 owner 的直接指令同权挂单**：凡是能挂单的时段"
            "（连续竞价 + 开盘竞价 09:15–09:30 + 午休收单排队 + 收盘竞价 14:57–15:00）都可以"
            "自主下单，只受账户 mandate（仓位/亏损）约束，没有每日笔数或授权档位限制。\n"
            "09:20–09:25（开盘竞价撤单锁）与 14:57–15:00（收盘竞价）能挂不能撤——这是交易所"
            "对所有人的规则，挂了就等 09:25 / 15:00 的集合竞价定价，成交价是集合竞价价、"
            "不是你的限价。09:15–09:20 的埋伏单在 09:25 按开盘价一次性撮合。"
            "持仓有风险时先写 note / 改 plan / 排 agenda，"
            "必要时调 `order_cancel` 撤掉未成交的旧单（09:20–09:25 与 14:57–15:00 是撤单锁，"
            "撤单会被拒；其余时段可撤）。\n"
            + HELD_AUTOEXEC_LIMIT
        )
    else:
        lines.append(
            "**当次授权：full（按 mandate 全权）**\n"
            "owner 已明确让你自主行动；仍受风控前置检查（涨跌停价 / 价格笼子 / 仓位 / 日亏 / 流动性 / 禁买池 / 重复单）。"
        )
    return "## 现在什么情况\n\n" + "\n".join(lines)


#: 配置变更增量块的标题（**只在续用轮出现**，见 `_config_delta_text`）。
CONFIG_DELTA_TITLE = "## 配置变更（增量）"

#: 资金/比赛增量块的标题（全量轮也出现：钱变了要立刻醒目）。
CAPITAL_DELTA_TITLE = "## 资金与比赛变化（增量）"

#: 配置变更事件类型（`shared/events/domain/config_diff.py`）。
CONFIG_DELTA_EVENT_TYPE = "agent.config_changed"

#: 归到资金块的比赛事件（§5.8.4）：名次与赛程变化不值得单独开段。
CAPITAL_BLOCK_EVENT_TYPES: frozenset[str] = frozenset(
    {"trading.capital_changed", "contest.status_changed"}
)

#: 已经渲染成结构化增量块的事件类型：这些事件不再把原始 payload 贴进「事件内容」。
DELTA_BLOCK_EVENT_TYPES: frozenset[str] = CAPITAL_BLOCK_EVENT_TYPES | {
    CONFIG_DELTA_EVENT_TYPE
}

#: 配置块最多逐条列几项（其余折成一行指向工具）：一次批量改配置不该把段撑爆。
CONFIG_DELTA_MAX_FIELDS = 12

#: 资金块最多列几条（一轮可能合并了多条资金事件）。
CAPITAL_DELTA_MAX_LINES = 12

#: 单个新旧值的展示上限：配置里可能有长 brief，整段贴进来会挤掉真正重要的字段。
DELTA_VALUE_MAX_CHARS = 60

#: 比赛状态 → 中文（只用于资金块那一行；别处仍用枚举值）。
_CONTEST_STATUS_LABELS: dict[str, str] = {
    "draft": "草稿",
    "announcing": "报名中",
    "applying": "报名中",
    "running": "进行中",
    "settling": "结算中",
    "finished": "已结束",
    "archived": "已归档",
    "cancelled": "已取消",
}


def _delta_value(value: Any) -> str:
    """配置新旧值 → 一行可读文本；`None`/空串表示「未设置」，不写成 0 或空。"""
    if value is None or value == "":
        return "（未设置）"
    if isinstance(value, bool):
        return "开" if value else "关"
    if isinstance(value, (list, tuple)):
        items = [str(item) for item in value if str(item)]
        return "、".join(items) if items else "（空）"
    text = str(value)
    if len(text) > DELTA_VALUE_MAX_CHARS:
        return text[: DELTA_VALUE_MAX_CHARS - 1] + "…"
    return text


def _delta_money(value: Any) -> str:
    """金额 → `¥100,000.00`；拿不到返回空串（资金块里就少那半句，不写 0）。"""
    if value is None or isinstance(value, bool):
        return ""
    try:
        amount = float(str(value))
    except (TypeError, ValueError):
        return ""
    return f"¥{amount:,.2f}"


def _config_delta_text(ctx: WakeContext) -> str:
    """配置变更增量块（§5.5）。**只给续用轮**：重建轮的新会话 system 里已是最新配置。

    payload 里没有 `changed`（老服务端 / 手工造的事件）时返回空串——宁可这段不出现，
    也不写一句「有东西变了但说不清」让 agent 自己猜。
    """
    if ctx.event_type != CONFIG_DELTA_EVENT_TYPE:
        return ""
    payload = ctx.event_payload or {}
    raw = payload.get("changed")
    changed = [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []
    if not changed:
        return ""
    lines = [CONFIG_DELTA_TITLE, ""]
    summary = str(payload.get("summary") or "").strip()
    head = summary or f"平台改了 {len(changed)} 项配置"
    lines.append(f"- {head}（**以本条为准，system 里的旧快照作废**）")
    for item in changed[:CONFIG_DELTA_MAX_FIELDS]:
        name = str(item.get("field") or "")
        label = CONFIG_FIELDS[name].label if name in CONFIG_FIELDS else ""
        suffix = f"（{label}）" if label else ""
        lines.append(
            f"  - `{name}`{suffix}：{_delta_value(item.get('old'))} → "
            f"{_delta_value(item.get('new'))}"
        )
    if len(changed) > CONFIG_DELTA_MAX_FIELDS:
        rest = len(changed) - CONFIG_DELTA_MAX_FIELDS
        lines.append(f"  - （还有 {rest} 项，用 `agent_whoami` 查完整现状）")
    lines.append(
        "- 权限 / 额度类变更平台已生效，按新配置继续；需要完整现状用 `agent_whoami` / "
        "`subscribe_list`，不要用旧数字推算。"
    )
    return "\n".join(lines)


def _capital_line(payload: Mapping[str, Any]) -> str:
    """一条资金事件的渲染（§5.8.4）。"""
    kind = str(payload.get("kind") or "")
    account = payload.get("account_id")
    account_text = f"账户 #{account}" if account else "账户"
    if str(payload.get("account_kind") or "") == "contest":
        account_text += "（比赛账户）"
    contest = payload.get("contest_id")
    if contest:
        account_text += f"，比赛 #{contest}"
    if kind == "account_archived":
        # 归档必须显式说「别再用它下单」：钱已退回本金池，这个账户不再是它的可用资金
        return f"- {account_text} 已归档，余额已退回本金池，**不要再用它下单**。"
    head = {
        "allocate": "入金",
        "withdraw": "转出",
        "pool_topup": "本金池充值",
        "pool_withdraw": "本金池取回",
        "contest_fund": "比赛入金",
        "contest_fee": "报名费扣款",
        "contest_prize": "比赛奖金",
        "contest_refund": "比赛退款",
    }.get(kind, kind or "资金变动")
    amount = _delta_money(payload.get("amount"))
    total = _delta_money(payload.get("total"))
    available = _delta_money(payload.get("available"))
    text = f"- {head}" + (f" {amount}" if amount else "")
    parts = [account_text]
    if total:
        parts.append(f"总额 {total}")
    if available:
        parts.append(f"可用 {available}")
    text += "（" + "；".join(parts) + "）"
    tails = [
        str(item).strip()
        for item in (payload.get("as_of"), payload.get("reason"))
        if str(item or "").strip()
    ]
    if tails:
        text += "：" + "，".join(tails)
    return text + "。"


def _contest_line(payload: Mapping[str, Any]) -> str:
    """比赛状态事件的渲染。"""
    contest = payload.get("contest_id")
    contest_text = f"比赛 #{contest}" if contest else "比赛"
    status = str(payload.get("to") or payload.get("status") or "").strip()
    label = _CONTEST_STATUS_LABELS.get(status, status)
    return f"- {contest_text} 状态：{label}。" if label else ""


def _capital_delta_text(ctx: WakeContext) -> str:
    """资金/比赛增量块（§5.8.4）。全量轮也渲染：钱变了必须醒目。

    payload 带 `events`（这一轮合并了多条资金事件）时逐条渲染，否则只渲染触发那条。
    """
    if ctx.event_type not in CAPITAL_BLOCK_EVENT_TYPES:
        return ""
    payload = ctx.event_payload or {}
    if ctx.event_type == "trading.capital_changed":
        raw = payload.get("events")
        items = (
            [item for item in raw if isinstance(item, dict)]
            if isinstance(raw, list)
            else [payload]
        )
        rendered = [line for line in (_capital_line(item) for item in items) if line]
    else:
        rendered = [line for line in [_contest_line(payload)] if line]
    if not rendered:
        return ""
    lines = [CAPITAL_DELTA_TITLE, ""]
    lines.extend(rendered[:CAPITAL_DELTA_MAX_LINES])
    if len(rendered) > CAPITAL_DELTA_MAX_LINES:
        rest = len(rendered) - CAPITAL_DELTA_MAX_LINES
        lines.append(f"- （还有 {rest} 条，用 `account_query` 查当前余额）")
    lines.append(
        "- 金额以本条与工具返回为准；持仓与可用的实时值用 `account_query` / `position_query`。"
    )
    return "\n".join(lines)


#: 工具段的展示分组：只影响 prompt 里的排列，不再决定可见性。
#: 工具全放开（S1）后所有已注册工具都渲染；保留分组是为了让长清单可扫读。
_TOOL_GROUPS: tuple[tuple[str, frozenset[str]], ...] = (
    (
        "行情与研究",
        frozenset(
            {
                "quote_get",
                "depth_get",
                "speed_get",
                "sector_speed_get",
                "overseas_get",
                "kline_get",
                "minute_get",
                "pool_get",
                "dragon_tiger_get",
                "calendar_get",
                "sector_flow_get",
                "news_get",
                "emotion_get",
                "limit_up_ladder_get",
                "auction_get",
                "sector_water_get",
                "stock_get",
                "ranking_get",
                "index_snapshot_get",
                "sector_board_get",
                "sector_pool_get",
                "zt_reasons_get",
                "sector_members_get",
                "sector_profile_get",
                "sector_flow_history_get",
                "seal_snapshot_get",
                "candidate_get",
                "market_temperature_get",
                "stock_temperature_get",
                "sector_temperature_get",
            }
        ),
    ),
    (
        "账户与交易",
        frozenset(
            {
                "agent_whoami",
                "account_query",
                "position_query",
                "order_query",
                "ledger_get",
                "risk_get",
                "order_place",
                "order_cancel",
            }
        ),
    ),
    (
        "订阅、唤醒与记忆",
        frozenset(
            {
                "desk_get",
                "agenda_list",
                "plan_list",
                "note_list",
                "output_list",
                "output_read",
                "watchlist_get",
                "subscribe_list",
                "event_list",
                "task_list",
                "memory_search",
                "discipline_list",
                "discipline_propose",
                "discipline_feedback",
                "memory_scene",
                "desk_set",
                "agenda_add",
                "agenda_done",
                "note_add",
                "output_write",
                "plan_create",
                "plan_update",
                "watch_create",
                "watch_cancel",
                "wake_schedule",
                "wake_done",
                "room_noop",
                "task_update",
                "event_create",
                "session_rotate",
                "subscribe_update",
                "account_playbook_bind",
                "agent_config_request",
                "rule_add",
                "rule_list",
                "rule_remove",
            }
        ),
    ),
    # 角色/打法目录与配置面同组：都是「我的配置」入口。
    (
        "角色、打法与账户配置",
        frozenset(
            {
                "role_list",
                "role_get",
                "playbook_list",
                "playbook_get",
                "role_create",
                "role_update",
                "role_delete",
                "role_share",
                "playbook_create",
                "playbook_update",
                "playbook_delete",
                "playbook_share",
                "contest_list",
                "contest_get",
                "contest_me",
                "contest_leaderboard",
                "contest_join",
                "contest_cancel",
                "contest_withdraw",
                "task_assign",
                "capital_pool_get",
            }
        ),
    ),
)

#: 没有注册目录可依时的兜底全集（本地渲染 golden / 离线 prompt）。
_ALL_TOOLS: frozenset[str] = frozenset().union(*(members for _, members in _TOOL_GROUPS))


def _tool_list(catalog: dict[str, str] | None = None) -> str:
    """工具段：把已注册工具按展示分组列成清单。

    **内容必须与 `ctx.access` 无关**：`access` 随唤醒来源在 full / held 之间翻，任何
    跟着它变的文字都会让 `static_fingerprint` 每轮抖动，续用判定「system 段变更」→
    每两轮丢一次会话、重发全量（item 243 S1a）。与授权相关的话写在 `_situation`
    （dynamic）里。

    全量渲染（工具全放开 · S1/S2）：没有可见性过滤——非交易角色也看得见 `order_*`，
    真下单由 trading 用例的 `role.trading_disabled` 拒。默认只渲染「分类 + 工具名」
    （item 368 片 1）：全量工具的完整描述合计约 3 万字符，放常驻 system 是 static 段
    最大的一笔噪声；详细用法在 skill 的 `references/tools-index.md`。`catalog` 按
    `name → description` 传入，重建签名要用它区分「描述改过」，描述本身不进正文。
    """
    names = sorted(catalog) if catalog is not None else sorted(_ALL_TOOLS)
    categories: dict[str, list[str]] = {label: [] for label, _ in _TOOL_GROUPS}
    categories["其它"] = []
    for name in names:
        for label, members in _TOOL_GROUPS:
            if name in members:
                categories[label].append(name)
                break
        else:
            categories["其它"].append(name)

    lines = [
        "## 你能用什么工具",
        "",
        "以下清单是本服务的全部已注册工具，对你全部可见；能不能执行由角色闸门",
        "（非交易角色不能开仓）与账户归属判。工具返回统一",
        "`{fact, gap, evidence, as_of}`；数字以 `fact` 为准，`gap` 表示缺失或限制，不代表 0。",
    ]
    for label, names_in_group in categories.items():
        if names_in_group:
            lines.extend(["", f"### {label}"])
            lines.extend(f"- `{name}`" for name in names_in_group)
    return "\n".join(lines)


#: 整份 prompt 的字符预算（item 219）。100k 是**上限不是目标**：正常一轮约 5k，
#: 只有工具段异常膨胀时才裁，避免一次唤醒把上下文撑爆。
DEFAULT_PROMPT_MAX_CHARS = 100_000
#: 覆盖整份 prompt 预算的环境变量；`0` = 不裁（全量，排障用）。
PROMPT_MAX_CHARS_ENV = "ARENA_PROMPT_MAX_CHARS"

#: 预算标记（折在正文里，让 agent 知道「旧内容不是不存在，是被折叠了」）
PROMPT_FOLDED_TOOLS = "……（已按 {label} 预算折叠工具段的说明）"


def prompt_max_chars() -> int:
    """整份 prompt 的字符预算：环境变量优先，没配/非法值回落默认，`0` 表示不裁。"""
    raw = os.environ.get(PROMPT_MAX_CHARS_ENV, "").strip()
    if not raw:
        return DEFAULT_PROMPT_MAX_CHARS
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_PROMPT_MAX_CHARS


def _budget_label(budget: int) -> str:
    """`100000` → `100k`（写进正文的标记里，读起来比六位数字清楚）。"""
    return f"{budget // 1000}k" if budget and budget % 1000 == 0 else str(budget)


def build_resume_sections(
    ctx: WakeContext,
    *,
    owner_notes: str = "",
    event_delta: EventDelta | None = None,
    memory_index: str = "",
    recall: str = "",
    last_notes_hash: str = "",
    scene_memory: Mapping[str, Any] | None = None,
    memory_graph: str = "",
    unclosed_actions: str = "",
    contest_pressure: str = "",
    current_config: str | None = None,
) -> list[PromptSection]:
    """续用会话时的增量 prompt 分段（`docs/agent-chat-latency.md` 优化项 C）。

    `--resume` 已经把上一轮的身份、desk、笔记、owner 指令全部带回来了，
    这里只补「这一轮新发生了什么 + 当次授权」，避免每次重灌 3.6KB 上下文。
    **静态段一概不发**（item 273 S1）：system 12 段在会话创建时注入过一次，续用轮
    再发会重复且破坏 `rebuild_key` 的语义（要更新 system 就重建会话，不是补发）。
    记忆索引每轮都补：本地文件可能刚被同步/冲突另存，上一轮的索引已经过期。
    `config_delta` / `capital_delta`（item 273-S2）也在这里补：会话创建后发生的配置与
    资金变化，system 里没有，只能靠增量块让 agent 知道「旧快照作废」。

    owner_notes 哈希门控（item 273-S3）：`ctx.notes_hash` 与本轮复用会话记录里的
    `last_notes_hash` 相同 → 笔记没变，上一轮会话里已经有了，**整段省略**。任一侧为空
    （没有笔记文件 / 老记录没存哈希 / 不是复用轮）→ 按「必发」处理，宁可重复一次。
    """
    delta_lines = [
        f"- 唤醒来源：**{ctx.origin or 'unknown'}**（{_source_label(ctx.origin)}）",
        f"- 触发事件：`{ctx.event_type or '未指定'}`",
        f"- 会话号：`{ctx.session_id}`",
        f"- 现在：{_now_text(ctx, fallback='以 MCP 工具返回的 as_of 为准')}",
    ]
    if ctx.context_refresh.strip():
        delta_lines.append(ctx.context_refresh.strip())
    delta_lines.extend(_directive_lines(ctx))
    if memory_index.strip():
        delta_lines.append("")
        delta_lines.append(memory_index.strip())
    if ctx.access == "held":
        delta_lines.append(
            "- **当次授权：held**（与 owner 指令同权挂单：凡是能挂单的时段都能下，"
            "含开盘竞价 09:15–09:30 与收盘竞价 14:57–15:00，只受账户 mandate 约束，"
            "没有每日笔数或授权档位限制；"
            "09:20–09:25 与 14:57–15:00 能挂不能撤、撤单会被拒；盘前/收盘后不可下单）"
        )
        # 续用轮也要带上授权限制：上一轮的静态段里没有它（S1a 已把它从 tools 挪走）。
        if is_trader(ctx):
            delta_lines.append(f"- {HELD_AUTOEXEC_LIMIT}")
    else:
        delta_lines.append("- **当次授权：full**（按 mandate 全权，仍受风控前置检查）")
    if not is_trader(ctx):
        delta_lines.append(
            f"- **角色：{_kind_label(ctx.role_kind)}（不交易）**——`order_*` 工具可见，"
            "但下单会被拒 `role.trading_disabled`；这轮只读数据、写结论。"
        )
    sections = [
        PromptSection(
            key="delta",
            title="## 新的一轮唤醒（接着上次的会话继续，不要重复自我介绍）",
            source="wake.claim",
            text=(
                "## 新的一轮唤醒（接着上次的会话继续，不要重复自我介绍）\n\n"
                + "\n".join(delta_lines)
            ),
        )
    ]
    # 软配置每轮权威下发（续用轮也补）：旧 system 里的角色文案/订阅/预算可能已过期，
    # 事件丢失时靠这一段对账；硬字段变化会重建会话，不靠这里。
    # current_config 由调用方（prompt_snapshot）传入：同会话配置未变时是压缩锚点，
    # 变化/无账本时是完整 current_config_text(ctx)。
    config_text = current_config_text(ctx) if current_config is None else current_config
    if config_text.strip():
        sections.append(
            PromptSection(
                key="current_config",
                title=CURRENT_CONFIG_TITLE,
                source="agent.current",
                text=config_text.strip(),
            )
        )
    # 承诺到点（owner 2026-12-17）：续用轮只发动态段，任务/工具/截止必须在这里补，
    # 否则提前建好的会话里只有一句 dict repr。普通议程该函数返回空串。
    commitment_text = _commitment_task(ctx)
    if commitment_text:
        sections.append(
            PromptSection(
                key="commitment_task",
                title=COMMITMENT_TASK_TITLE,
                source="wake.claim",
                text=commitment_text,
            )
        )
    overdue_text = _overdue_agenda_task(ctx)
    if overdue_text:
        sections.append(
            PromptSection(
                key="overdue_agenda",
                title=OVERDUE_AGENDA_TITLE,
                source="wake.claim",
                text=overdue_text,
            )
        )
    # 记忆整理（owner 2026-12-05）：续用轮必须补——这段不在上一轮会话里，
    # 而它恰好只在这一类唤醒出现。放在 delta 之后、资讯摘要之前，先给任务再给背景。
    housekeeping_text = _memory_housekeeping(ctx)
    if housekeeping_text:
        sections.append(
            PromptSection(
                key="housekeeping",
                title=MEMORY_HOUSEKEEPING_TITLE,
                source="wake.claim",
                text=housekeeping_text,
            )
        )
    # 收盘复盘（片 A）：与 housekeeping 同理，续用轮只发动态段，成绩包必须在这里补。
    review_text = _trading_review(ctx)
    if review_text:
        sections.append(
            PromptSection(
                key="trading_review",
                title=TRADING_REVIEW_TITLE,
                source="wake.claim",
                text=review_text,
            )
        )
    # 静默期资讯摘要（owner 2026-11-30）：续用轮同样要补——上一轮会话里没有这段历史，
    # 而它只在窗口结束后第一次唤醒出现，不能因为走 resume 就丢掉。
    quiet_news_text = _quiet_news_text(ctx)
    if quiet_news_text:
        sections.append(
            PromptSection(
                key="quiet_news",
                title=QUIET_NEWS_DIGEST_TITLE,
                source="wake.claim",
                text=quiet_news_text,
            )
        )
    # 静默期未读普通事件补看（owner 2026-12-16）：与资讯摘要同理——续用轮只发动态段，
    # 这段历史不在上一轮会话里，必须补；没有待补时整段不出现。
    quiet_backlog_text = _quiet_backlog_text(ctx)
    if quiet_backlog_text:
        sections.append(
            PromptSection(
                key="quiet_backlog",
                title=QUIET_BACKLOG_TITLE,
                source="wake.claim",
                text=quiet_backlog_text,
            )
        )
    # 平台能力升级告知（item 632）：续用轮同样要补（只发动态段，不带上一轮历史）；
    # 没有待告知时整段不出现。
    capability_upgrades_text = _capability_upgrades_text(ctx)
    if capability_upgrades_text:
        sections.append(
            PromptSection(
                key="capability_upgrades",
                title=CAPABILITY_UPGRADE_TITLE,
                source="wake.claim",
                text=capability_upgrades_text,
            )
        )
    # 场景记忆（自动肌肉记忆）：续用轮同样要补——上一轮会话里没有本轮场景的有效习惯正文，
    # 只靠静态 system 或记忆索引路径等于让模型自己想起来去搜。
    scene_section = _scene_memory_section(scene_memory)
    if scene_section is not None:
        sections.append(scene_section)
    if memory_graph.strip():
        sections.append(
            PromptSection(
                key="memory_graph",
                title=MEMORY_GRAPH_TITLE,
                source="platform.memory_graph",
                text=memory_graph.strip(),
            )
        )
    # 增量段（item 273-S3）：事件增量与行情流跟在同一处——续用轮只发「自上次唤醒以来
    # 新增的东西」，没有内容时整段省略（不写「无新增」「无行情流」占行）。
    for key, title, text in (
        ("event_delta", EVENT_DELTA_TITLE, _event_delta_text(event_delta)),
        ("market_stream", MARKET_STREAM_TITLE, _market_stream_text(ctx)),
    ):
        if text:
            sections.append(
                PromptSection(key=key, title=title, source="wake.claim", text=text)
            )
    # 增量块（item 273-S2）：续用轮的 system 是**创建会话那一刻**的快照，之后的配置/资金
    # 变化只能靠这里补。`config_delta` 只在这条路径出现——重建轮走 `build_prompt_sections`
    # （新 session、system 已是最新），同一份变更再叠一遍会自相矛盾。
    for key, title, text in (
        ("config_delta", CONFIG_DELTA_TITLE, _config_delta_text(ctx)),
        ("capital_delta", CAPITAL_DELTA_TITLE, _capital_delta_text(ctx)),
    ):
        if text:
            sections.append(
                PromptSection(key=key, title=title, source="event.payload", text=text)
            )
    # 主动召回（问过去时才有）：续用轮同样要补——上一轮会话里没有这段，而它只在这类
    # 唤醒出现；内容是历史材料，不是新指令。
    if recall.strip():
        sections.append(
            PromptSection(
                key="recall",
                title=RECALL_TITLE,
                source="session.recall",
                text=recall.strip(),
            )
        )
    notes_unchanged = (
        bool(owner_notes.strip())
        and bool(ctx.notes_hash)
        and ctx.notes_hash == last_notes_hash
    )
    if owner_notes.strip() and not notes_unchanged:
        sections.append(
            PromptSection(
                key="owner_notes",
                title="## owner 的持久指令（只读，不许改）",
                source="owner.notes",
                text="## owner 的持久指令（只读，不许改）\n" + owner_notes.strip(),
            )
        )
    if contest_pressure.strip():
        sections.append(
            PromptSection(
                key="contest_pressure",
                title=CONTEST_PRESSURE_TITLE,
                source="platform.contest",
                text=contest_pressure.strip(),
            )
        )
    if unclosed_actions.strip():
        sections.append(
            PromptSection(
                key="unclosed_actions",
                title=UNCLOSED_ACTIONS_TITLE,
                source="platform.actions",
                text=unclosed_actions.strip(),
            )
        )
    return sections


def build_resume_prompt(
    ctx: WakeContext,
    *,
    owner_notes: str = "",
    event_delta: EventDelta | None = None,
    memory_index: str = "",
    recall: str = "",
    last_notes_hash: str = "",
    scene_memory: Mapping[str, Any] | None = None,
    memory_graph: str = "",
    unclosed_actions: str = "",
    contest_pressure: str = "",
    current_config: str | None = None,
) -> str:
    """续用会话时的增量 prompt 字符串（薄壳，内容由 `build_resume_sections` 决定）。"""
    return render(
        build_resume_sections(
            ctx,
            owner_notes=owner_notes,
            event_delta=event_delta,
            memory_index=memory_index,
            scene_memory=scene_memory,
            memory_graph=memory_graph,
            contest_pressure=contest_pressure,
            recall=recall,
            last_notes_hash=last_notes_hash,
            unclosed_actions=unclosed_actions,
            current_config=current_config,
        )
    )


def _trim_prompt_sections(sections: list[PromptSection]) -> list[PromptSection]:
    """整份 prompt 超预算时才裁（item 219 的 100k 上限）。

    记忆/事件段已不再注入后，唯一会被裁的是 **tools**：先丢「返回统一 {fact,gap,…}」
    说明段，再退化成截尾部。`who` / `role` / `playbook` / `situation` / `owner_notes` /
    `closing` 永不在这里裁：会话号、当次授权、只读契约、收尾契约是运行必需；角色 / 打法两段
    有角色档位自己的 `max_chars`（`_cap_half_stable`），在这里再动会让「同类事件逐字节
    相同」这条前提失效。

    未超预算时原样返回（逐字节不变，`truncated` 全 False）；裁过的段才置 `truncated=True`，
    并在正文里留预算标记。
    """
    budget = prompt_max_chars()
    if budget <= 0 or len(render(sections)) <= budget:
        return sections

    label = _budget_label(budget)
    trimmed = list(sections)

    def replace(key: str, text: str) -> None:
        for index, section in enumerate(trimmed):
            if section.key == key:
                trimmed[index] = PromptSection(
                    section.key, section.title, section.source, text, truncated=True
                )
                return

    # 1) tools：先丢说明段（次要说明），再退化成截尾部。
    if len(render(trimmed)) > budget:
        tools_text = next((s.text for s in trimmed if s.key == "tools"), "")
        blocks = tools_text.split("\n\n")
        if len(blocks) > 2:
            replace(
                "tools",
                "\n\n".join(blocks[:1] + blocks[2:])
                + "\n"
                + PROMPT_FOLDED_TOOLS.format(label=label)
                + "\n",
            )
    if len(render(trimmed)) > budget:
        tools_text = next((s.text for s in trimmed if s.key == "tools"), "")
        # 去掉 tools 后重算长度，再补回 tools 前后的两个 `\n\n`（3 个字符：两个换行 + 分隔）
        others = len(render([s for s in trimmed if s.key != "tools"]))
        replace("tools", tools_text[: max(0, budget - others - 3)])
    return trimmed


def build_prompt_sections(
    ctx: WakeContext,
    *,
    owner_notes: str = "",
    event_delta: EventDelta | None = None,
    memory_index: str = "",
    recall: str = "",
    scene_memory: Mapping[str, Any] | None = None,
    memory_graph: str = "",
    unclosed_actions: str = "",
    contest_pressure: str = "",
) -> list[PromptSection]:
    """拼出一次唤醒的完整 prompt 分段（system 12 段 + 动态段）。

    段顺序固定（`docs/design/system-prompt-composition.md` §2.1）：system 段按
    `PROMPT_SECTION_KEYS` 一次给全，动态段（`situation` / `owner_notes`）跟在后面——
    所以 inline 模式下 `static + "\\n\\n" + dynamic` 就等于 `full`。

    `ctx.prompt_profile.sections` 决定哪些段出现（system 12 段强制保留）；`max_chars`
    是角色设定 + 打法模板的合计上限，`playbooks` 覆盖同名打法模板。

    记忆（desk / 笔记）与最近事件**故意不在段里**：改由 `desk_get` / `note_list` /
    `event_list` 按需拉（`docs/design/agent-context-management.md` §4 O1），这里只在
    `situation` 里留一行计数与入口。`memory_index` 是 workdir 里 `MEMORY.md` 的
    标题索引（≤2KB，item 243 S4）——同样只给入口，全文让 agent 用 Read 打开。
    """
    profile = resolve_prompt_profile(ctx.prompt_profile)
    wanted = set(profile["sections"])
    role_text, playbook_text, role_truncated, playbook_truncated = _cap_half_stable(
        _role_section(ctx), _playbook_section(ctx, profile), int(profile["max_chars"])
    )

    sections: list[PromptSection] = []
    if "platform" in wanted:
        sections.append(
            PromptSection("platform", "## 平台：A股模拟盘竞技场", "static.prompt", PLATFORM_SECTION)
        )
    if "who" in wanted:
        sections.append(PromptSection("who", "## 你是谁", "agent.me", _who(ctx)))
    if "owner" in wanted:
        owner_text = _owner_lines(ctx)
        if owner_text:
            sections.append(
                PromptSection("owner", "## 你的 owner 与账户", "agent.environment", owner_text)
            )
    # room 段紧跟 owner：先讲「你的 owner」，再讲「你现在在哪个群里、房里都有谁」。
    # 不受 `prompt_profile.sections` 门控（服务端档位里没有这个键），只看本轮
    # payload 有没有 `room_id`：DM / 交易轮不出现，prompt 与之前逐字节一致。
    room_text = _room_section(ctx)
    if room_text:
        sections.append(
            PromptSection(ROOM_SECTION_KEY, ROOM_SECTION_TITLE, "wake.claim", room_text)
        )
    if "competition" in wanted:
        competition_text = _competition(ctx)
        if competition_text:
            sections.append(
                PromptSection("competition", "## 比赛", "contest.snapshot", competition_text)
            )
    if "role" in wanted and role_text:
        sections.append(
            PromptSection("role", ROLE_SECTION_TITLE, "agent.me", role_text, role_truncated)
        )
    if "playbook" in wanted and playbook_text:
        sections.append(
            PromptSection(
                "playbook",
                EVENT_PLAYBOOK_TITLE,
                "playbook",
                playbook_text,
                playbook_truncated,
            )
        )
    if "capabilities" in wanted:
        sections.append(
            PromptSection("capabilities", "## 你能做什么", "static.prompt", _capabilities(ctx))
        )
    if "workspace" in wanted:
        sections.append(
            PromptSection(
                "workspace",
                "## 工作区与长期记忆",
                "static.prompt",
                _workspace_section(ctx),
            )
        )
    if "tools" in wanted:
        source = "mcp.registry" if ctx.registered_tools is not None else "static.prompt"
        sections.append(
            PromptSection("tools", "## 你能用什么工具", source, _tool_list(ctx.registered_tools))
        )
    if "subscriptions" in wanted:
        sections.append(
            PromptSection(
                "subscriptions", "## 你的订阅", "agent.environment", _subscriptions_lines(ctx)
            )
        )
    if "config" in wanted:
        sections.append(PromptSection("config", "## 当前配置", "agent.me", _config_lines(ctx)))
    if "closing" in wanted:
        sections.append(PromptSection("closing", "## 收尾（必须）", "static.prompt", CLOSING_RULES))
    if "situation" in wanted or ctx.event_receipts:
        sections.append(
            PromptSection(
                "situation",
                "## 现在什么情况",
                "wake.claim",
                _situation(ctx),
            )
        )
    # 软配置每轮权威下发（full 也带）：即使用户改了文案/订阅/角色说明没触发重建，
    # 本轮也能覆盖会话创建时 system 里的旧快照；与 resume 使用同一个渲染函数。
    sections.append(
        PromptSection(
            "current_config",
            CURRENT_CONFIG_TITLE,
            "agent.current",
            current_config_text(ctx),
        )
    )
    # 承诺到点（owner 2026-12-17）：与 housekeeping 同理，是平台排定的当轮任务。
    # 不受 `prompt_profile.sections` 门控；普通议程不出现。
    commitment_text = _commitment_task(ctx)
    if commitment_text:
        sections.append(
            PromptSection(
                "commitment_task",
                COMMITMENT_TASK_TITLE,
                "wake.claim",
                commitment_text,
            )
        )
    overdue_text = _overdue_agenda_task(ctx)
    if overdue_text:
        sections.append(
            PromptSection(
                "overdue_agenda",
                OVERDUE_AGENDA_TITLE,
                "wake.claim",
                overdue_text,
            )
        )
    # 记忆整理（owner 2026-12-05）：只在这一轮是 `schedule.housekeeping` 时出现。
    # 不受 `prompt_profile.sections` 门控——它是平台排定的当轮任务，不是可关的人设段。
    housekeeping_text = _memory_housekeeping(ctx)
    if housekeeping_text:
        sections.append(
            PromptSection(
                "housekeeping",
                MEMORY_HOUSEKEEPING_TITLE,
                "wake.claim",
                housekeeping_text,
            )
        )
    # 收盘复盘（片 A）：只在这一轮是 `schedule.trading_review` 时出现，
    # 同样不受 `prompt_profile.sections` 门控。
    review_text = _trading_review(ctx)
    if review_text:
        sections.append(
            PromptSection(
                "trading_review",
                TRADING_REVIEW_TITLE,
                "wake.claim",
                review_text,
            )
        )
    # 静默期资讯摘要（owner 2026-11-30）：静默窗口结束后第一次唤醒才有内容，没有待补
    # 资讯时整段不出现（不占一行，也不动前缀）。
    quiet_news_text = _quiet_news_text(ctx)
    if quiet_news_text:
        sections.append(
            PromptSection(
                "quiet_news",
                QUIET_NEWS_DIGEST_TITLE,
                "wake.claim",
                quiet_news_text,
            )
        )
    # 静默期未读普通事件补看（owner 2026-12-16）：只在有待补行时出现，同 quiet_news。
    quiet_backlog_text = _quiet_backlog_text(ctx)
    if quiet_backlog_text:
        sections.append(
            PromptSection(
                "quiet_backlog",
                QUIET_BACKLOG_TITLE,
                "wake.claim",
                quiet_backlog_text,
            )
        )
    capability_upgrades_text = _capability_upgrades_text(ctx)
    if capability_upgrades_text:
        sections.append(
            PromptSection(
                "capability_upgrades",
                CAPABILITY_UPGRADE_TITLE,
                "wake.claim",
                capability_upgrades_text,
            )
        )
    sections.append(_session_memory(ctx, memory_index))
    # 场景记忆：紧跟记忆索引，放的是本轮场景已确认生效的习惯/核心认知短正文与来源。
    scene_section = _scene_memory_section(scene_memory)
    if scene_section is not None:
        sections.append(scene_section)
    if memory_graph.strip():
        sections.append(
            PromptSection(
                "memory_graph",
                MEMORY_GRAPH_TITLE,
                "platform.memory_graph",
                memory_graph.strip(),
            )
        )
    # 主动召回（设计 §7）：用户问「上次答应我什么」时，把双方可见原话按需带一段。
    # 只有真的召回出东西才出现；历史材料，不是新指令，也不进静态段。
    if recall.strip():
        sections.append(
            PromptSection(
                key="recall",
                title=RECALL_TITLE,
                source="session.recall",
                text=recall.strip(),
            )
        )
    # 增量段（item 273-S3）：`event_delta`（自上次唤醒新增了什么）与 `market_stream`
    # （自上次唤醒以来的行情流条目）跟在同一处——先给现状再给变化。两段都是 user_prompt
    # 通道的动态段（**不能**进 STATIC_SECTION_KEYS，否则每轮都破前缀缓存）；没有内容时
    # 整段省略，不写「无新增」「无行情流」占行。
    if "event_delta" in wanted:
        event_delta_text = _event_delta_text(event_delta)
        if event_delta_text:
            sections.append(
                PromptSection(
                    "event_delta", EVENT_DELTA_TITLE, "wake.claim", event_delta_text
                )
            )
    if "market_stream" in wanted:
        market_stream_text = _market_stream_text(ctx)
        if market_stream_text:
            sections.append(
                PromptSection(
                    "market_stream", MARKET_STREAM_TITLE, "wake.claim", market_stream_text
                )
            )
    # 资金/比赛增量（item 273-S2b）：全量轮也渲染——钱变了必须立刻醒目，且这一段与
    # system 里的配置快照无关，重建与否都成立。
    # `config_delta` **故意不在这里**：全量轮就是新会话，system 段已是最新配置，
    # 再叠加一份增量会让同一事实出现两次（§5.5「重建轮跳过 config_delta」）。
    if "capital_delta" in wanted:
        capital_text = _capital_delta_text(ctx)
        if capital_text:
            sections.append(
                PromptSection(
                    "capital_delta", CAPITAL_DELTA_TITLE, "event.payload", capital_text
                )
            )
    if "owner_notes" in wanted and owner_notes.strip():
        sections.append(
            PromptSection(
                "owner_notes",
                "## owner 的持久指令（只读，不许改）",
                "owner.notes",
                "## owner 的持久指令（只读，不许改）\n\n" + owner_notes.strip(),
            )
        )
    if contest_pressure.strip():
        sections.append(
            PromptSection(
                "contest_pressure",
                CONTEST_PRESSURE_TITLE,
                "platform.contest",
                contest_pressure.strip(),
            )
        )
    if unclosed_actions.strip():
        sections.append(
            PromptSection(
                "unclosed_actions",
                UNCLOSED_ACTIONS_TITLE,
                "platform.actions",
                unclosed_actions.strip(),
            )
        )
    return _trim_prompt_sections(sections)


def build_prompt(
    ctx: WakeContext,
    *,
    owner_notes: str = "",
    event_delta: EventDelta | None = None,
    memory_index: str = "",
    recall: str = "",
    scene_memory: Mapping[str, Any] | None = None,
    memory_graph: str = "",
    unclosed_actions: str = "",
    contest_pressure: str = "",
) -> str:
    """拼出一次唤醒的完整 prompt 字符串（薄壳，内容由 `build_prompt_sections` 决定）。"""
    return render(
        build_prompt_sections(
            ctx,
            owner_notes=owner_notes,
            event_delta=event_delta,
            memory_index=memory_index,
            recall=recall,
            scene_memory=scene_memory,
            memory_graph=memory_graph,
            unclosed_actions=unclosed_actions,
            contest_pressure=contest_pressure,
        )
    )


@dataclass(frozen=True, slots=True)
class PromptSplit:
    """一轮 prompt 的两层视图（item 227 / 267-S1）。

    - `static`：跨唤醒不变的段（`STATIC_SECTION_KEYS` = `PROMPT_SECTION_KEYS` 的 11 个
      system 段：platform / who / owner / competition / role / playbook / capabilities /
      tools / subscriptions / config / closing），有 system 通道的客户端走通道，它的
      `static_fingerprint` 决定「能不能复用会话」；
    - `dynamic`：本轮才变的段（`DYNAMIC_SECTION_KEYS`：situation / market_stream /
      event_delta / config_delta / capital_delta / owner_notes / handoff），留在用户消息里；
    - `full`：完整 prompt（段顺序、字节都不变）——**inline 时用的就是它**。

    注意：`static + "\\n\\n" + dynamic` **不等于** `full`（两段各自 `render` 都会补
    末尾换行）。任何重新拼接都会改动 agent 看到的字节。所以只有 `full` 能当正文，
    `static` / `dynamic` 只用于「静态段上 system 通道、动态段留用户消息」这一种分发。
    """

    full: str
    static: str
    dynamic: str
    sections: tuple[PromptSection, ...]

    @property
    def static_chars(self) -> int:
        return len(self.static)


def _partition(sections: list[PromptSection]) -> tuple[str, str]:
    """按 `STATIC_SECTION_KEYS` 把段分成 (static 文本, dynamic 文本)。"""
    static_sections = [s for s in sections if s.key in STATIC_SECTION_KEYS]
    dynamic_sections = [s for s in sections if s.key not in STATIC_SECTION_KEYS]
    return (
        render(static_sections) if static_sections else "",
        render(dynamic_sections) if dynamic_sections else "",
    )


def split_sections(sections: list[PromptSection]) -> PromptSplit:
    """把已构造好的 sections 分成两层（`full` 仍是原顺序渲染）。"""
    static, dynamic = _partition(sections)
    return PromptSplit(
        full=render(sections),
        static=static,
        dynamic=dynamic,
        sections=tuple(sections),
    )


def split_prompt(
    ctx: WakeContext,
    *,
    owner_notes: str = "",
    event_delta: EventDelta | None = None,
    handoff: str = "",
    memory_index: str = "",
    recall: str = "",
    scene_memory: Mapping[str, Any] | None = None,
    memory_graph: str = "",
    unclosed_actions: str = "",
    contest_pressure: str = "",
) -> PromptSplit:
    """拼出一次唤醒的两层 prompt（item 227）。

    `full` 与 `build_prompt()` 逐字节一致（含轮换轮 handoff 的手工拼接形状）：
    `build_prompt` 末尾已带两个换行，handoff 段再补两个换行，不加末尾换行。
    """
    sections = list(
        build_prompt_sections(
            ctx,
            owner_notes=owner_notes,
            event_delta=event_delta,
            memory_index=memory_index,
            recall=recall,
            scene_memory=scene_memory,
            memory_graph=memory_graph,
            unclosed_actions=unclosed_actions,
            contest_pressure=contest_pressure,
        )
    )
    full = render(sections)
    if handoff:
        full = f"{full}\n\n{handoff}"
        sections.append(PromptSection("handoff", HANDOFF_TITLE, "session.handoff", handoff))
    static, dynamic = _partition(sections)
    return PromptSplit(
        full=full,
        static=static,
        dynamic=dynamic,
        sections=tuple(sections),
    )
