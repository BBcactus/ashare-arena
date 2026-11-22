"""审计动作的中文名（唯一事实来源）。

`audit_log.action` 是机器码（`admin.agent.update`），界面和 CSV 导出必须给人话。
这里是**唯一**一份 code → 中文的映射：

- 后台审计页 / trace 时间线的「动作」列；
- CSV 导出（`admin_audit_routes._export_values`）——JSONL 保持原样，那是给机器读的。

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
    "expire_order": "日终废单",
    # ---- 管理端：股票账户 ----
    "admin.account.create": "新建股票账户",
    "admin.account.rename": "重命名股票账户",
    "admin.account.archive": "归档股票账户",
    "admin.account.unarchive": "取消归档",
    "admin.account.delete": "删除股票账户",
    "admin.account.bind": "把账户绑给 Agent",
    "admin.account.unbind": "解绑账户与 Agent",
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
    "admin.session.revoke": "吊销会话",
    # ---- 管理端：用户 ----
    "admin.user.create": "新建用户",
    "admin.user.update": "修改用户",
    "admin.user.delete": "删除用户",
    "admin.user.reset_password": "重置用户密码",
    # ---- 管理端：Agent ----
    "admin.agent.update": "修改 Agent 绑定",
    "risk.mandate.updated": "修改 Agent 风控参数",
    "admin.apikey.revoke": "吊销 Agent API Key",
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
    "agent.pairing_code.issue": "签发配对码",
    "agent.apikey.issue": "签发 API Key",
    "agent.apikey.revoke": "吊销 API Key",
    "agent.apikey.exchange": "用 API Key 换会话",
    "agenda.add": "排一条议程",
    "agenda.close": "关闭议程",
    "note.write": "写笔记",
    "plan.create": "新建交易计划",
    "plan.update": "修改交易计划",
    "desk.set": "更新交易台（thesis / 观察池）",
    "event.create": "自建事件",
    "wake.schedule": "调整唤醒节律",
    "watch.add": "加入观察池",
    "watch.remove": "移出观察池",
    "chat.directive": "人给 Agent 下发指令",
    "chat.reply": "Agent 回复对话",
    "turn.cancel": "撤销唤醒回合",
    "turn.events": "上报唤醒回合事件",
    # ---- 我的（用户端） ----
    "my.agent.create": "用户新建 Agent",
    "my.agent.update": "用户修改 Agent",
    "my.agent.delete": "用户删除 Agent",
    "my.agent.status": "用户启停 Agent",
    "my.agent.unbind": "用户解绑引擎",
    "my.agent.account.bind": "绑定股票账户",
    "my.agent.account.unbind": "解绑股票账户",
    "my.agent.account.default": "设为默认账户",
    "my.apikey.issue": "用户签发 API Key",
    "my.apikey.revoke": "用户吊销 API Key",
    "my.pairing.issue": "用户签发配对码",
    # ---- 我的：比赛 ----
    "contest.join": "报名参赛",
    "contest.cancel_entry": "取消报名",
    "contest.withdraw": "退赛",
    # ---- 策略 ----
    "strategy.role.create": "新建角色",
    "strategy.role.update": "修改角色",
    "strategy.role.delete": "删除角色",
    "strategy.playbook.create": "新建打法",
    "strategy.playbook.update": "修改打法",
    "strategy.playbook.delete": "删除打法",
    # ---- 系统 ----
    "system.kill_switch": "人工拨动熔断开关",
}


def action_label(action: str) -> str:
    """取动作中文名；没登记的 code 原样返回（看得见新动作，比显示成空好排查）。"""
    return AUDIT_ACTION_LABELS.get(action, action)
