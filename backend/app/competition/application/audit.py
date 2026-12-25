"""结算/取消的审计登记：路由组装内容，用例在事务内落库。

审计必须与业务状态**同事务**提交。旧形态是「用例先 `commit()`，路由再
`audit_record(...)` 并二次 `commit()`」：进程在这两次提交之间崩溃，业务状态已经
落库、审计行却永远没写——操作者身份（谁点的结算/取消、为什么）永久丢失，事后
无法追责（评审 F1）。

这里把落库收进用例事务：路由只负责把 `AuditRecord` 组装好交给用例，用例在
`repo.commit()` 之前写审计，写不进去就整笔业务一起回滚，不留「已落库但无审计」
的窗口。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from app.shared.audit.records import AuditRecord

#: settle 回执里进审计 `detail` 的键。人工豁免必须可审计（F8/G8/N1）：`waiver_reason` 与
#: `end_date` / `expected_trade_date` / `final_date` / `entries` 和 409 detail 同口径；
#: 日历类另带机器判定码 `calendar_code`（P3-4），expected 不可算时带
#: `expected_unavailable_reason`。正常结算不写这些键，避免审计行多出恒为 null 的字段。
_SETTLE_DETAIL_KEYS = (
    "waiver_reason",
    "end_date",
    "expected_trade_date",
    "expected_unavailable_reason",
    "final_date",
    "entries",
    "calendar_code",
    "final_day_waived",
    "calendar_unknown_waived",
    "active_snapshot_waived",
)


#: 取消审计里按存在性带的键：只有补偿（重试取消）路径才知道退费结果。
_CANCEL_DETAIL_KEYS = (
    "refunded",
    "already_refunded",
    "refund_failed",
    "already_cancelled",
)


@dataclass(frozen=True, slots=True)
class AuditRegistrar:
    """把「谁、做了哪个动作、动哪个主体」组装成审计记录。

    只做内容组装，不碰事务：落库由用例在业务事务内完成。
    """

    actor_type: str
    actor_id: str
    action: str
    subject_type: str
    subject_id: str

    def record(self, detail: dict[str, Any]) -> AuditRecord:
        """通用组装：动作与主体由登记员自带，`detail` 由用例给出本次事实。

        流转 / 审批 / 拒绝这类用例的审计内容就是它自己知道的几个字段，没必要为每条
        动作再开一个专用方法；结算与取消另有 `settle` / `cancel`，因为它们要从回执里
        挑键（正常结算不写豁免键，避免审计行多出恒为 null 的字段）。
        """
        return AuditRecord(
            actor_type=self.actor_type,
            actor_id=self.actor_id,
            action=self.action,
            subject_type=self.subject_type,
            subject_id=self.subject_id,
            result="success",
            detail=detail,
        )

    def with_action(self, action: str) -> AuditRegistrar:
        """换动作名的副本：`TransitionContest` 委托取消时要另记一条 `admin.contest.cancel`。"""
        return replace(self, action=action)

    def settle(self, receipt: dict[str, Any]) -> AuditRecord:
        """结算审计：回执里的对账字段原样带出，豁免字段按存在性挑。"""
        detail: dict[str, Any] = {
            "paid": receipt.get("paid"),
            "eliminated": receipt.get("eliminated"),
        }
        for key in _SETTLE_DETAIL_KEYS:
            if key in receipt:
                detail[key] = receipt[key]
        return AuditRecord(
            actor_type=self.actor_type,
            actor_id=self.actor_id,
            action=self.action,
            subject_type=self.subject_type,
            subject_id=self.subject_id,
            result="success",
            detail=detail,
        )

    def cancel(self, context: dict[str, Any]) -> AuditRecord:
        """取消审计：写在「终态 + 清池」提交之前，与不可逆状态同事务。

        `context` 是取消进入终态提交时已知的事实（报名规模与待退费数）。退款笔数
        落在随后的补偿事务与 `contest.cancelled` 事件里，不在这里凑——审计要的是
        「谁在什么时候把这场赛事取消成终态」，这一笔必须与终态同时落库。
        重试取消走补偿路径，此时退费结果已知，按存在性带上。
        """
        detail: dict[str, Any] = {
            "reason": context.get("reason", ""),
            "entries": context.get("entries", 0),
            "cancelled_entries": context.get("cancelled_entries", 0),
            "refund_targets": context.get("refund_targets", 0),
        }
        for key in _CANCEL_DETAIL_KEYS:
            if key in context:
                detail[key] = context[key]
        return AuditRecord(
            actor_type=self.actor_type,
            actor_id=self.actor_id,
            action=self.action,
            subject_type=self.subject_type,
            subject_id=self.subject_id,
            result="success",
            detail=detail,
        )
