"""Listener：平台唤醒的**本地执行端**（`docs/agent-listener.md`）。

平台侧只负责「何时该唤醒谁」（事件中枢 + 调度器），真正把 CLI 拉起来跑一次的动作发生在
agent 自己的机器上。本包就是那个常驻进程：

    SSE 长连接（主）──┐
                      ├─► 认领唤醒 ─► 注入四段 prompt ─► 无头唤起 CLI ─► wake.done
    每 2 分钟 checkin ┘

**不懂业务**：它不知道「炸板」是什么，只知道「收到一条唤醒 → 用什么 prompt、什么权限跑一次
→ 回传产出」。权限来自服务端（`run_record.access`），Listener 只负责把它注入给 CLI。
"""
