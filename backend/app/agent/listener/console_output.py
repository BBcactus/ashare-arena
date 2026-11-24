"""安装器**自己**的控制台输出：能 UTF-8 就 UTF-8，不能就退纯 ASCII 符号。

`win_console.py` 管的是「读外部命令写回来的字节」；这里是另一半——「写我们自己的文本」。
中文 Windows 的控制台默认代码页是 936（GBK），`print("✓ …")` 会抛
`UnicodeEncodeError: 'gbk' codec can't encode character '\\u2713'`，安装器直接以
traceback 退出。用户侧的 agent 照着 `install.md` 跑安装器、拿退出码判断成败，
**崩一次就被读成安装失败并错误降级 cli**，所以这不是「终端难看」而是接入流程不可用。

口径（顺序不可颠倒）：

1. 目标流已经是 UTF-8 → 直接用 `✓` / `✗`，什么都不动；
2. 流支持 `reconfigure` 且换到 UTF-8 后**消费者确实按 UTF-8 解读** → 换成 UTF-8：
   - 重定向到文件/管道：现代终端与编辑器都按 UTF-8，直接换；
   - Windows 真控制台：必须同时把控制台输出代码页切到 65001，否则 UTF-8 字节会被
     936 控制台显示成乱码。切不成就别换（回滚代码页），走第 3 条；
   - 非 Windows：POSIX 终端/管道按 UTF-8 是约定，直接换；
3. 换不了 → 保留原编码，但把 `errors` 设成 `replace`（任何字都不得抛异常），
   符号退化成 `[OK]` / `[!!]`。中文在 GBK 下本来就能写，只有 ✓/✗ 和个别符号会缺。

`emit()` 是输出的最后一道保险：即使遇到连 `reconfigure` 都没有的自定义流，
也把无法编码的字符替换掉再写，绝不让 `UnicodeEncodeError` 冒到 CLI 上。
"""

from __future__ import annotations

import io
import sys
from dataclasses import dataclass
from typing import TextIO

#: 认为「已经是 UTF-8」的编码名（不同平台写法不同）
_UTF8_NAMES = {"utf-8", "utf8", "utf_8", "cp65001", "65001"}
#: 退化符号：任何单字节/双字节代码页都能完整编码
_ASCII_OK = "[OK]"
_ASCII_FAIL = "[!!]"
#: Windows 控制台的 UTF-8 代码页
_WINDOWS_UTF8_CP = 65001


@dataclass(frozen=True)
class ConsoleStyle:
    """一条输出流的最终编码状态，以及该用哪套符号。"""

    encoding: str
    utf8: bool

    def mark(self, ok: bool) -> str:
        """成功/失败标记：UTF-8 用 ✓/✗，其余用纯 ASCII。"""
        if self.utf8:
            return "✓" if ok else "✗"
        return _ASCII_OK if ok else _ASCII_FAIL


def _encoding_of(stream: object) -> str:
    return str(getattr(stream, "encoding", "") or "")


def _is_utf8(encoding: str) -> bool:
    return encoding.lower().replace("_", "-") in _UTF8_NAMES


def _is_windows() -> bool:
    return sys.platform.startswith("win")


def _stream_is_tty(stream: object) -> bool:
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError, OSError):  # 已关闭/伪流：按非终端处理
        return False


def _set_console_cp(cp: int) -> bool:
    """把 Windows 控制台**输出**代码页切成 `cp`；读回确认后才算成功。"""
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        if not kernel32.SetConsoleOutputCP(cp):
            return False
        return int(kernel32.GetConsoleOutputCP()) == cp
    except Exception:  # noqa: BLE001 — 没有控制台 / 非 Windows / ctypes 不可用都只算失败
        return False


def _get_console_cp() -> int | None:
    try:
        import ctypes

        return int(ctypes.windll.kernel32.GetConsoleOutputCP())
    except Exception:  # noqa: BLE001
        return None


def _best_effort_replace(stream: object) -> None:
    """换不了编码时至少让写入不抛异常（中文在 GBK 下仍可读，缺字变 ?）。"""
    reconfigure = getattr(stream, "reconfigure", None)
    if reconfigure is None:
        return
    try:
        reconfigure(errors="replace")
    except (io.UnsupportedOperation, ValueError, LookupError, OSError, TypeError):
        pass


def _can_use_utf8(stream: object) -> bool:
    """UTF-8 是否**安全**：Windows 真控制台要先切代码页，切不动就别换。"""
    if not _is_windows():
        return True
    if not _stream_is_tty(stream):
        return True  # 重定向到文件/管道：按 UTF-8 写是通行做法
    return _set_console_cp(_WINDOWS_UTF8_CP)


def prepare_console(stream: TextIO | None = None) -> ConsoleStyle:
    """把一条输出流调到「不因编码崩」的状态，返回符号风格。

    只切一次编码，不包装流：`print()` 仍然写 `sys.stdout`，调用方零改动。
    `stream` 只给测试注入，默认 `sys.stdout`。
    """
    target = stream if stream is not None else sys.stdout
    if target is None:  # pythonw 等无标准输出的环境：不碰，符号走 ASCII
        return ConsoleStyle(encoding="", utf8=False)

    encoding = _encoding_of(target)
    if _is_utf8(encoding):
        return ConsoleStyle(encoding=encoding, utf8=True)

    reconfigure = getattr(target, "reconfigure", None)
    if reconfigure is None:
        _best_effort_replace(target)
        return ConsoleStyle(encoding=encoding, utf8=False)

    previous_cp = _get_console_cp() if _is_windows() and _stream_is_tty(target) else None
    switched = _can_use_utf8(target)
    if not switched:
        _best_effort_replace(target)
        return ConsoleStyle(encoding=encoding, utf8=False)

    try:
        reconfigure(encoding="utf-8", errors="replace")
    except (io.UnsupportedOperation, ValueError, LookupError, OSError):
        switched = False

    current = _encoding_of(target)
    if not switched or not _is_utf8(current):
        # 代码页已经切了但编码没换成功：回滚，否则 GBK 字节会打进 65001 控制台变乱码
        if previous_cp is not None:
            _set_console_cp(previous_cp)
        _best_effort_replace(target)
        return ConsoleStyle(encoding=_encoding_of(target) or encoding, utf8=False)

    return ConsoleStyle(encoding=current, utf8=True)


def configure_stdout_and_stderr() -> ConsoleStyle:
    """CLI 入口调一次：stdout 决定符号，stderr 同步处理（不抛异常）。"""
    style = prepare_console(sys.stdout)
    prepare_console(sys.stderr)
    return style


def emit(text: str, *, stream: TextIO | None = None) -> None:
    """写一行文本，编码失败时替换不可编码字符而不是抛 `UnicodeEncodeError`。

    正常路径（`prepare_console` 已把流设成 utf-8 + replace）不会走到 except；
    这里兜的是自定义流/被测试替换过的流这类 `reconfigure` 不起作用的场景。
    """
    target = stream if stream is not None else sys.stdout
    if target is None:
        return
    try:
        print(text, file=target)
    except UnicodeEncodeError:
        encoding = _encoding_of(target) or "utf-8"
        try:
            safe = text.encode(encoding, errors="replace").decode(encoding, errors="replace")
        except (LookupError, UnicodeError):
            safe = text.encode("ascii", errors="replace").decode("ascii")
        print(safe, file=target)
