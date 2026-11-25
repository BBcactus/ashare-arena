"""管理端权限点的中文名（唯一事实来源）。

权限码是 `领域:资源:动作`（`docs/admin-console.md` §四），界面上直接显示
`risk:mandate:write` 没人看得懂哪个是「改风控参数」。这里给每个码一个中文名，
后台的角色 / 权限渲染用它，**原始码以小字保留**（排查 403 时要拿它 grep）。

`*` 是超级管理员的通配（`AdminPrincipal.can` 里优先判定），它不是普通权限点，
所以不进这张表——调用方取不到时原样显示 `*`。
"""
from __future__ import annotations

# 权限码 -> 中文动作名。名字说清「能做什么」，不是把三段码逐段翻译。
PERMISSION_LABELS: dict[str, str] = {
    # 股票账户
    "account:account:read": "查看股票账户",
    "account:account:write": "编辑股票账户（新建 / 改名 / 归档 / 绑定）",
    # Agent
    "agent:agent:read": "查看 Agent",
    "agent:agent:write": "编辑 Agent 绑定（角色 / 打法 / 风控参数）",
    "agent:agent:freeze": "冻结 / 解冻 Agent",
    "agent:credential:rotate": "重置 Agent 凭据（API Key / 配对码）",
    "agent:prompt:read": "查看 Agent 的唤醒 prompt（含正文）",
    # 审计
    "audit:log:read": "查看审计日志",
    "audit:log:export": "导出审计日志",
    # 配置
    "config:param:read": "查看配置参数",
    "config:param:write": "修改配置参数",
    "config:param:rollback": "回滚配置参数",
    # 比赛
    "contest:contest:read": "查看比赛",
    "contest:contest:write": "编辑比赛（赛制 / 状态）",
    "contest:settle:write": "结算比赛",
    # 数据源
    "datasource:endpoint:read": "查看数据源端点",
    "datasource:endpoint:write": "编辑数据源端点",
    "datasource:task:run": "手动跑采集任务",
    # 事件
    "event:stream:read": "查看事件流",
    "event:stream:replay": "重放事件",
    "event:dlq:write": "处理死信（重投 / 丢弃）",
    # 用户
    "identity:user:read": "查看用户",
    "identity:user:write": "编辑用户",
    # 通知
    "notification:notification:read": "查看全站通知",
    "notification:notification:write": "发送通知 / 测试消息",
    # 风控
    "risk:killswitch:write": "拨动熔断开关",
    "risk:mandate:write": "编辑 Agent 风控参数",
    "risk:param:write": "编辑全局风控阈值",
    # 定时任务
    "task:job:read": "查看定时任务",
    "task:job:run": "手动跑定时任务",
    "task:job:pause": "暂停 / 恢复定时任务",
}


def permission_label(code: str) -> str:
    """取权限中文名；未登记的码（含通配 `*`、`域:*`）原样返回。"""
    return PERMISSION_LABELS.get(code, code)
