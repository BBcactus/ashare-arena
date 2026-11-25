"""Windows 静默运行：起子进程时不要新建控制台窗口。

listener 由计划任务在登录时拉起，屏幕上反复闪的 cmd 窗口就是从子进程漏出来的：
每次唤醒要拉 `claude` / `codex` CLI，ACP 走的是 npm 装出来的 `.cmd` 垫片（还会再经
`cmd /c` 转一手），每个控制台程序默认都分配自己的控制台窗口。

`CREATE_NO_WINDOW` **只压制控制台分配**，不碰 stdin/stdout/stderr 管道，
所以两种传输都不受影响：CLI 传输照常往 stdin 写 prompt、从 stdout 读增量；
ACP 传输的 JSON-RPC 本来就只走管道。

非 Windows 返回空 dict，调用方统一写 `**no_window_kwargs()`——参数形状不变，
平台差异只在这一个函数里。计划任务本身的隐藏见 `installer.render_task_xml`（`<Hidden>`
只隐藏任务计划程序界面里的条目，**不隐藏控制台窗口**，必须靠 wscript 垫片）。
"""
from __future__ import annotations

import os
import subprocess

#: `subprocess.CREATE_NO_WINDOW` 只在 Windows 上存在；值取自 winbase.h
CREATE_NO_WINDOW = 0x08000000


def no_window_kwargs(os_name: str | None = None) -> dict[str, int]:
    """给 `create_subprocess_exec` / `subprocess.run` 用的隐藏窗口参数。

    `os_name` 只为单测注入平台（生产代码不要传，直接读 `os.name`）。
    """
    if (os.name if os_name is None else os_name) != "nt":
        return {}
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", CREATE_NO_WINDOW)}
