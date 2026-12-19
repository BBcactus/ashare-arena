"""Listener：平台唤醒的**本地执行端**（`docs/agent-listener.md`）。

平台侧只负责「何时该唤醒谁」（事件中枢 + 调度器），真正把 CLI 拉起来跑一次的动作发生在
agent 自己的机器上。本包就是那个常驻进程：

    SSE 长连接（主）──┐
                      ├─► 认领唤醒 ─► 注入分段 prompt ─► 无头唤起 CLI ─► wake.done
    每 2 分钟 checkin ┘

**不懂业务**：它不知道「炸板」是什么，只知道「收到一条唤醒 → 用什么 prompt、什么权限跑一次
→ 回传产出」。权限来自服务端（`run_record.access`），Listener 只负责把它注入给 CLI。
"""

# ---------------------------------------------------------------- 版本与能力
#
# 版本只有一个真相：这里。`GET /api/v1/listener/version` 直接读它，安装脚本和心跳都拿它比对，
# 用户因此能在「我的 agent」上看到「跑的是哪一版、比服务器旧多少」。

__version__ = "2.2.12"

#: 本版 listener 具备的能力。服务端据此判断「这个 agent 能不能收 turn 流 / 会不会回群聊」，
#: 也用于前端提示「你的 listener 太旧，缺少 xxx」。
CAPABILITIES: tuple[str, ...] = (
    "event_receipts",  # 混合批次逐项确认
    "turn_stream",   # 对话走 turn 事件流（delta/done 物化）
    "blocks",        # 结构化消息块（thinking / trade / quote）
    "cancel",        # 中断正在跑的这一轮
    "room_chat",     # 群聊：被 @ 后把产出回灌到房间
    "attachments",   # 群聊 / 单聊附件
    "installer",     # 自带安装与更新
    # 心跳自报在跑的 run，服务端据此判活（`docs/agent-bridge.md` §5）：
    # 没有这条能力的老 listener 只走 6 小时硬上限。
    "run_liveness",
    # 收尾上报真实 token 用量（含 cache），预算闸靠它算账（`docs/cost-budget.md`）：
    # 0.4.0 及更早的包收尾不带这些字段，服务端只能按「未计量」估算入账。
    "token_usage",
    # codex 走 `codex exec --json`，才能拿到结构化 usage（人类可读的 `tokens used` 不吃）
    "codex_json",
    # 每轮上报实际 prompt（`docs/prompt-management.md`）：没有这条能力的旧 listener
    # 读侧显示「本轮无 prompt 记录（listener 旧版）」，而不是误判成上报失败。
    "prompt_audit",
    "prompt_snapshot",
    # 2.0 迁移面：安装器把「已上传的 AGENTS/SOUL/MEMORY/合规 memory + 服务端会话摘要」
    # 接回新机，归档备份进 `memory/archive/`，自建资产（tools/、自建 Skill、runs/、
    # outputs/、CLI 原生会话）只给迁移提示、不伪称自动恢复（`docs/agent-listener.md` §工作区迁移）。
    "workspace_migration",
    # gated native ACP transport：官方本地 adapter（dsh --profile acp / claude-agent-acp / codex-acp）
    # 的权限档位、configOptions 校验与 usage_update used/size 上下文快照回传。
    "native_acp",
    "acp_context_usage",
)

#: 需要的最低 Python 版本（安装脚本据此拦一下，省得装完才发现跑不起来）。
MIN_PYTHON = (3, 10)
