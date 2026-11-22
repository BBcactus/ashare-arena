"""run 存活判定的业务常量（`docs/agent-bridge.md` §5）。

放在 domain 而不是 application：两处都要用——`ReapTimeouts` 用它算判据，自检探针
（`trading/infrastructure/selfcheck`）用它数「当前该收的 run」。infrastructure 只能
依赖 domain，不能反向依赖 application，所以常量下沉到这里，避免两处各写一份魔数。
"""

from __future__ import annotations

#: listener 自报「我会报活在跑的 run」的能力标记。老 listener 没这条，走硬上限。
RUN_LIVENESS_CAPABILITY = "run_liveness"
#: 心跳宽限：listener 30 秒一次心跳，连续 3 次没报活才算死。
RUN_HEARTBEAT_GRACE_SECONDS = 90
#: 硬上限：listener 活着但一直不报这个 run 的极端情况。
#: 6 小时 = 文档里最长会话（15 分钟）的 24 倍。
RUN_HARD_CAP_SECONDS = 6 * 3600
