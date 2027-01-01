"""审计列的给人看的名字（唯一事实来源）。

`audit_log.action` 是机器码（`admin.agent.update`），界面和 CSV 导出必须给人话。
这里是**唯一**一份 code → 中文的映射：

- 后台审计页 / trace 时间线的「动作」列；
- CSV 导出（`admin_audit_routes._export_values`）——JSONL 保持原样，那是给机器读的。
  同口径也管 `actor_type`（操作者类型）/ `result`（结果）/ `subject_type`（对象类型）三列，
  见文件末尾的 `actor_type_label()` / `result_label()` / `subject_type_label()`。

两类来源都要覆盖，靠 `backend/tests/test_labels_inventory.py` 兜着：

1. 代码里的 `action="..."` 字面量；
2. `X_ACTION = "..."` 常量（`event.replay` / `task.run` / `config.update` 等，
   字面量扫描扫不到，但它们照样会落进 `audit_log`）。

**新增审计动作时先在这里加一行**，否则测试会红——这是故意的：界面上出现一个
没人看得懂的英文码，比漏一条审计更难查。
"""
from __future__ import annotations

# 动作 code -> 中文名。名字说清「谁对什么做了什么」，不是把 code 逐词翻译。
AUDIT_ACTION_LABELS: dict[str, str] = {
    # ---- 交易（agent / 人下的单） ----
    "place_order": "下单",
    "cancel_order": "撤单",
    "cancel_all": "批量撤单",
    "replace_order": "改单",
    "cancel_trigger": "撤保护单",
    "expire_order": "日终废单",
    "rule_add": "新增交易规则",
    "rule_update": "修改交易规则",
    "rule_remove": "删除交易规则",
    # ---- 运维脚本：账户余额 ----
    # 孤儿比赛账户（归属本金池解不出）的余额清零，只由 backend/scripts 触发。
    "trading.account.balance_writeoff": "账户余额清零（运维脚本）",
    # ---- 管理端 / 用户端：Agent 本机权限档位 ----
    "admin.agent.permission_mode": "管理员设置 Agent 权限档位",
    "my.agent.permission_mode": "用户设置 Agent 权限档位",
    # ---- 管理端：股票账户 ----
    "admin.account.create": "新建股票账户",
    "admin.account.rename": "重命名股票账户",
    "admin.account.archive": "归档股票账户",
    "admin.account.unarchive": "取消归档",
    "admin.account.delete": "删除股票账户",
    "admin.account.bind": "把账户绑给 Agent",
    "admin.account.unbind": "解绑账户与 Agent",
    "admin.account.rules": "修改账户交易规则",
    "admin.capital.grant": "管理员注资",
    # ---- 管理端：管理员账号 ----
    "admin.admin.create": "新建管理员",
    "admin.admin.update": "修改管理员",
    "admin.admin.delete": "删除管理员",
    "admin.admin.password.reset": "重置管理员密码",
    "admin.admin.sessions.revoke": "强制下线管理员",
    # ---- 管理端：自己的会话 ----
    "admin.login.success": "管理员登录",
    "admin.login.failed": "管理员登录失败",
    "admin.logout": "管理员登出",
    "admin.password.change": "管理员改密码",
    # ---- 用户会话撤销（item 224）----
    "auth.session.logout": "用户登出撤销会话",
    "auth.session.reuse_detected": "刷新凭证重用（疑似盗用），整族撤销",
    "admin.session.revoke": "吊销会话",
    # ---- 管理端：用户 ----
    "admin.user.create": "新建用户",
    "admin.user.update": "修改用户",
    "admin.user.delete": "删除用户",
    "admin.user.reset_password": "重置用户密码",
    "admin.user.unlock": "解除用户登录锁定",
    # ---- 管理端：Agent ----
    "admin.agent.update": "修改 Agent 绑定",
    "admin.agent.capabilities": "修改 Agent 能力覆盖",
    "admin.agent.web_access": "开关 Agent 联网检索",
    "admin.agent.autonomy_switch": "开关 Agent 自主写操作",
    "risk.mandate.updated": "修改 Agent 风控参数",
    "admin.apikey.revoke": "吊销 Agent API Key",
    "admin.prompt.read": "查看 Agent 唤醒 prompt",
    "admin.context.session.read": "查看 Agent 上下文会话详情",
    "admin.context.run.read": "查看 Agent 单轮上下文",
    "admin.context.events.read": "查看 Agent 单轮事件流",
    # ---- 管理端：风控 ----
    "admin.risk.kill_switch": "全站熔断开关",
    "admin.risk.breaker.clear": "人工解除熔断",
    "risk.breaker.clear": "解除 Agent 熔断",
    # ---- 管理端：比赛 ----
    "admin.contest.create": "新建比赛",
    "admin.contest.update": "修改比赛",
    "admin.contest.cancel": "取消比赛",
    "admin.contest.transition": "变更比赛状态",
    "admin.contest.settle": "比赛结算",
    "admin.contest.entry_approve": "报名审批通过",
    "admin.contest.entry_reject": "报名驳回",
    "admin.contest.prompt_update": "修改比赛提示词",
    "admin.contest.preset_save": "保存比赛提示词模板",
    "admin.contest.preset_delete": "删除或重置比赛提示词模板",
    "admin.contest.announce": "推送比赛通知",
    # ---- 管理端：事件 / 通知 / 配置 / 数据源 / 任务 ----
    "event.publish": "手动发事件",
    "event.replay": "重放事件",
    "event.dlq_requeue": "死信重投",
    "event.dlq_discard": "丢弃死信",
    "notification.test.send": "发送测试通知",
    "config.update": "修改配置",
    "datasource.probe": "探测数据源",
    "datasource.run": "跑数据源采集",
    "task.run": "手动跑任务",
    "task.pause": "暂停任务",
    "task.resume": "恢复任务",
    # ---- Agent 侧（MCP 工具） ----
    "agent.create": "新建 Agent",
    "agent.status_changed": "owner 启停 Agent",
    "agent.subscription.update": "修改事件订阅",
    "stream.subscribe": "订阅行情流（建立或续期租约）",
    "stream.unsubscribe": "退订行情流（释放租约）",
    "agent.pairing_code.issue": "签发配对码",
    "agent.apikey.issue": "签发 API Key",
    "agent.apikey.revoke": "吊销 API Key",
    "agent.apikey.exchange": "用 API Key 换会话",
    "agenda.add": "排一条议程",
    "agenda.done": "收尾议程",
    "agenda.close": "关闭议程",
    "commitment.create": "排一条承诺",
    "commitment.cancel": "取消承诺",
    "commitment.reschedule": "改期承诺",
    "commitment.tool_grant": "授权承诺可用的只读工具",
    "commitment.tool_revoke": "撤销承诺只读工具授权",
    "commitment.reply_link": "把承诺关联到答复消息",
    "commitment.verify": "后台核验承诺（未兑现时通知 owner）",
    "commitment.verbal_unregistered": "口头承诺未登记（仅提示）",
    "calendar.entry_create": "在日历上给 Agent 留一件事",
    "calendar.entry_delete": "撤掉自己留的日历事项",
    "note.write": "写笔记",
    "memory.write": "上传记忆文件快照",
    "agent.listener_conflict": "检测到多个 listener 同时认领 Agent",
    "memory.delete": "删除记忆文件快照",
    "memory.prepare_check": "买入前检查习惯执行",
    "memory.scene_prepare": "场景必取记忆",
    "discipline.propose": "提出纪律建议",
    "discipline.update": "确认或修改纪律",
    "discipline.withdraw": "撤销纪律",
    "discipline.reject": "打回纪律候选",
    "discipline.feedback": "记录纪律反馈",
    "agent.memory.digest.retry": "手动重试会话摘要",
    "output.write": "写入 Agent 产出",
    "output.delete": "删除 Agent 产出",
    "plan.create": "新建交易计划",
    "plan.update": "修改交易计划",
    "desk.set": "更新交易台（thesis / 观察池）",
    "event.create": "自建事件",
    "wake.schedule": "调整唤醒节律",
    "watch.add": "加入观察池",
    "watch.remove": "移出观察池",
    "chat.directive": "人给 Agent 下发指令",
    "chat.queue_cancel": "取消未派发的排队消息",
    "chat.queue_retry": "重试发送失败的排队消息",
    "chat.queue_edit": "编辑仍在排队的消息",
    "chat.queue_promote": "设为当前轮结束后的优先下一项",
    "chat.command.new": "人开新会话（/new）",
    "chat.command.resume": "人切回历史会话（/resume）",
    "chat.acp_reuse": "人改会话复用开关",
    "chat.session_policy": "人改会话重建策略（每日/空闲）",
    "chat.model_selection": "人切换 Agent 的 ACP 自定义模型（显式覆盖本地默认，下一轮生效）",
    "chat.model_selection.clear": "人清除 Agent 的 ACP 模型覆盖（恢复跟随本地默认，下一轮生效）",
    "chat.model_selection.refresh": "人请求刷新 Agent 的 ACP 模型目录（listener 预检）",
    "chat.session_rotate": "Agent 请求换新会话（下一轮边界生效）",
    "chat.reply": "Agent 回复对话",
    "chat.chunk": "Agent 流式追加对话（chunk）",
    "chat.finish": "Agent 流式收尾对话（finish）",
    # ---- 外部 IM 入站（飞书 S2，design/event-driven-channels-feishu.md §3.2）----
    "channel.inbound": "外部通道消息入站（已转成指令）",
    "channel.inbound_rejected": "外部通道消息被拒（验签通过但身份/绑定不认）",
    "channel.attachment_unsupported": "外部通道附件消息（Phase 1 不支持，已忽略）",
    "channel.outbound": "外部通道消息出站（成功/失败/降级/重试耗尽都留痕）",
    "channel.app.update": "保存渠道应用凭据（加密入库，审计不含密钥）",
    "channel.app.import_env": "把环境变量里的渠道凭据导入数据库",
    "channel.app.test": "校验渠道应用凭据（换 token 探活）",
    # ---- 外部 IM 绑定写面（S3，design/channel-config-surface.md §4.6）----
    "channel.bind": "给 Agent 新增渠道绑定（多 IM 单选：开新关旧）",
    "channel.unbind": "解绑 Agent 的渠道绑定（软解绑，行保留）",
    "channel.binding.update": "修改渠道绑定（镜像策略 / 启停 / 展示名）",
    # ---- 配对码与身份写（S5，design/channel-config-surface.md §4.6）----
    "channel.link_code.create": "生成渠道配对码（码本身不进审计）",
    "channel.link_code.revoke": "撤销未使用的渠道配对码",
    "channel.identity.link": "入站配对码建立外部身份映射",
    "channel.identity.trust": "修改外部身份的可信状态 / 展示名",
    "channel.identity.unlink": "解除外部身份映射（绑定行保留）",
    # ---- 投递列表 / 手动重投（S6a，design/channel-config-surface.md §4.6）----
    "channel.delivery.retry": "手动重投一条事件投递（成功/失败都留痕）",
    "room.noop": "Agent 跳过群聊摘要（显式不回）",
    "room.reply_mode": "修改群聊唤醒口径",
    "turn.cancel": "撤销唤醒回合",
    "turn.events": "上报唤醒回合事件",
    # 出网（S3）：agent 每次 WebFetch / WebSearch 都记一条，query/URL 已脱敏
    "agent.web.fetch": "Agent 出网抓取网页",
    "agent.web.search": "Agent 出网搜索",
    "agent.config.request": "Agent 申请变更配置（换角色）",
    # ---- 我的（用户端） ----
    "my.agent.create": "用户新建 Agent",
    "my.agent.update": "用户修改 Agent",
    "my.agent.config_request.approve": "用户批准 Agent 配置申请",
    "my.agent.config_request.reject": "用户拒绝 Agent 配置申请",
    "my.agent.delete": "用户删除 Agent",
    "my.agent.status": "用户启停 Agent",
    "my.agent.web_access": "用户开关 Agent 联网检索",
    "my.agent.unbind": "用户解绑引擎",
    "my.agent.account.bind": "绑定股票账户",
    "account.rules.update": "更新股票账户交易规则",
    "account.playbook.bind": "绑定账户主打法",
    "account.archive": "归档自己的股票账户",
    "account.delete": "删除自己的空账户",
    "my.agent.account.unbind": "解绑股票账户",
    "my.agent.account.default": "设为默认账户",
    "my.apikey.issue": "用户签发 API Key",
    "my.apikey.revoke": "用户吊销 API Key",
    "my.pairing.issue": "用户签发配对码",
    "my.capital.deposit": "自助模拟入账本金池",
    # ---- 我的：比赛 ----
    "contest.join": "报名参赛",
    "contest.cancel_entry": "取消报名",
    "contest.withdraw": "退赛",
    # ---- 策略 ----
    "strategy.role.create": "新建角色",
    "strategy.role.update": "修改角色",
    "strategy.role.delete": "删除角色",
    "strategy.role.share": "分享/撤回角色",
    "strategy.role.ai_draft": "AI 生成角色草稿",
    "strategy.playbook.create": "新建打法",
    "strategy.playbook.update": "修改打法",
    "strategy.playbook.delete": "删除打法",
    "strategy.playbook.share": "分享/撤回打法",
    "strategy.playbook.ai_draft": "AI 生成打法草稿",
    "strategy.journal.create": "新增交易日志",
    "strategy.journal.review": "复盘交易日志",
    "strategy.trial_budget.create": "新建试验预算",
    "strategy.trial_budget.update": "调整试验预算",
    "strategy.trial_budget.pause": "暂停试验预算",
    "strategy.trial_budget.resume": "恢复试验预算",
    "strategy.trial_budget.retire": "退役试验预算",
    "strategy.rule.created": "创建策略规则",
    "strategy.rule.draft_saved": "保存策略规则草稿",
    "strategy.rule.validated": "校验策略规则版本",
    "strategy.rule.gate_recorded": "记录策略回放门槛",
    "strategy.rule.shadow_entered": "策略版本进入影子观察",
    "strategy.rule.activated": "启用策略规则版本",
    "strategy.rule.paused": "暂停策略规则版本",
    "strategy.rule.resumed": "恢复策略规则版本",
    "strategy.rule.retired": "退役策略规则版本",
    "strategy.rule.auto_stopped": "策略规则版本自动停用",
    "strategy.account_switch.set": "设置账户策略开关",
    # ---- 选股（一句话请求 → agent 结构化回传，设计 §6）----
    "screen.request.create": "发起一句话选股请求",
    "screen.result.submit": "Agent 回传选股解析结果",
    "screen.request.expire": "选股请求超时置为过期",
    # ---- 任务板（agent 之间派活）----
    "task.assign": "派发任务",
    "task.accept": "接受任务",
    "task.decline": "拒绝任务",
    "task.complete": "完成任务",
    # ---- 系统 ----
    "system.kill_switch": "人工拨动熔断开关",
    "system.agent_context.cleanup": "清理 Agent 上下文大字段",
}


def action_label(action: str) -> str:
    """取动作中文名；没登记的 code 原样返回（看得见新动作，比显示成空好排查）。"""
    return AUDIT_ACTION_LABELS.get(action, action)


# 审计其余三列的中文名。口径同 `action`：CSV 给人看的列译中文，JSONL 保持机器码。
# 取值与前端 `frontend/src/lib/labels.ts` 的 AUDIT_ACTOR_LABEL / AUDIT_RESULT_LABEL /
# AUDIT_SUBJECT_LABEL 一一对应，改一处记得改另一处（两边都有测试兜着键集）。
AUDIT_ACTOR_TYPE_LABELS: dict[str, str] = {
    "owner": "用户",
    "agent": "Agent",
    "system": "系统",
    "admin": "管理员",
}

AUDIT_RESULT_LABELS: dict[str, str] = {
    "success": "成功",
    "rejected": "被拒",
    "failed": "失败",
}

AUDIT_SUBJECT_TYPE_LABELS: dict[str, str] = {
    "account": "账户",
    "admin_session": "管理员会话",
    "admin_user": "管理员账号",
    "agenda": "议程",
    "agent": "Agent",
    "agent_config_request": "配置申请",
    "agent_commitment": "承诺",
    "agent_conversation": "Agent 对话",
    "agent_discipline": "纪律与习惯",
    "agent_scene": "场景必取",
    "agent_task": "Agent 任务",
    "apikey": "API Key",
    "binding": "账户绑定",
    "breaker": "熔断器",
    "chat_message": "聊天消息",
    "chat_queue_item": "单聊待发队列项",
    "room_chat_queue_item": "群聊待发队列项",
    "channel_app": "渠道应用凭据",
    "channel_binding": "渠道绑定",
    "channel_identity": "渠道身份映射",
    "channel_link_code": "渠道配对码",
    "event_delivery": "事件投递",
    "config": "配置",
    "contest": "比赛",
    "contest_entry": "报名记录",
    "datasource_endpoint": "数据源端点",
    "event": "事件",
    "market_source": "行情数据源",
    "note": "笔记",
    "order": "订单",
    "plan": "交易计划",
    "playbook": "打法",
    "preparation": "买入前检查",
    "principal": "资金主体",
    "prompt": "唤醒 prompt",
    "role": "角色",
    "room": "群聊房间",
    "screen_request": "选股请求",
    "stock": "股票",
    "stream_subscription": "行情流订阅",
    "strategy_account_switch": "账户策略开关",
    "strategy_replay_gate": "策略回放门槛",
    "strategy_rule": "策略规则",
    "strategy_rule_version": "策略规则版本",
    "strategy_shadow_observation": "策略影子观察",
    "strategy_signal": "策略信号",
    "system": "系统",
    "task": "定时任务",
    "trade_journal": "交易日志",
    "user": "用户",
    "user_account": "用户账号",
    "user_session": "用户会话",
    "wake_queue": "唤醒队列",
    "watch_item": "自选",
}


def actor_type_label(actor_type: str) -> str:
    """`owner` → 「用户」。`actor_type` 是闭集（`ACTOR_TYPES`），留兜底防历史脏数据。"""
    return AUDIT_ACTOR_TYPE_LABELS.get(actor_type, actor_type)


def result_label(result: str) -> str:
    """`success` → 「成功」。同上，闭集 + 兜底。"""
    return AUDIT_RESULT_LABELS.get(result, result)


def subject_type_label(subject_type: str) -> str:
    """`order` → 「订单」。`subject_type` 允许 MCP 工具自由传，没登记的原样返回。"""
    return AUDIT_SUBJECT_TYPE_LABELS.get(subject_type, subject_type)
