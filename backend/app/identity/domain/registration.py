"""注册失败的统一对外口径与并发冲突信号（VULN-05 / 评审 P2-1）。

重名、邀请码不符、并发撞唯一约束必须返回**同一个** 409 body：不回显用户名、
不区分失败原因，否则「重名」就重新变成用户名枚举通道。常量放 domain，
application 与 infrastructure 都可以引用，避免 infrastructure 反向 import。
"""
from __future__ import annotations

REGISTRATION_FAILED_MESSAGE = "注册失败，请检查填写信息"
REGISTRATION_FAILED_CODE = "user.registration_failed"


class DuplicateUserAccountError(Exception):
    """并发注册撞到 `user_account.username` 唯一约束。

    repository 在抛出前已经回滚掉当前事务（包括同事务里刚插入的 principal），
    调用方只负责映射成与串行重名完全相同的 409。
    """