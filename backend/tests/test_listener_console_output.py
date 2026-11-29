"""安装器输出编码：GBK 控制台上不得因 ✓/✗ 抛 UnicodeEncodeError。

`win_console.py` 的用例守「读外部命令的字节」，这里守「写我们自己的文本」——
中文 Windows 默认代码页 936，`print("✓ …")` 会直接崩掉安装器，用户侧的 agent 就把
「崩了」读成「装失败」并错误降级 cli（见 `console_output.py` 模块注释）。
"""

from __future__ import annotations

import io
import sys

from app.agent.listener import console_output, installer
from app.agent.listener.acp_probe import STATUS_MISSING, AdapterProbe
from app.agent.listener.console_output import emit, prepare_console
from app.agent.listener.installer import Check, InstallResult
from tests.listener_uuid_fixtures import AGENT_3


def _gbk_stream() -> tuple[io.TextIOWrapper, io.BytesIO]:
    buffer = io.BytesIO()
    return io.TextIOWrapper(buffer, encoding="gbk", errors="strict"), buffer


class _AsciiOnlyStream:
    """既没有 reconfigure、编码又只有 ascii 的最坏情况（伪流/被替换过的流）。"""

    encoding = "ascii"

    def __init__(self) -> None:
        self.chunks: list[str] = []

    def write(self, text: str) -> int:
        text.encode("ascii", errors="strict")  # 真 ascii 流就是在这里抛 UnicodeEncodeError
        self.chunks.append(text)
        return len(text)

    def flush(self) -> None:
        pass


# ------------------------------------------------ 探测：能换 UTF-8 就换


def test_prepare_console_switches_gbk_stream_to_utf8() -> None:
    stream, buffer = _gbk_stream()
    style = prepare_console(stream)
    assert style.utf8 is True
    assert style.mark(True) == "✓"
    assert style.mark(False) == "✗"

    emit("✓ 平台可达", stream=stream)
    stream.flush()
    # 换过之后字节确实是 UTF-8，不是 GBK
    assert "✓ 平台可达" in buffer.getvalue().decode("utf-8")


def test_prepare_console_keeps_utf8_stream_as_is() -> None:
    stream = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    style = prepare_console(stream)
    assert style.utf8 is True
    assert style.mark(True) == "✓"


# ------------------------------------------------ 退化：切不了就纯 ASCII 符号


def test_prepare_console_degrades_to_ascii_when_console_cannot_switch(monkeypatch) -> None:
    # 模拟「Windows 真控制台 + SetConsoleOutputCP 失败」：能写中文（GBK），但必须放弃 ✓/✗
    stream, buffer = _gbk_stream()
    monkeypatch.setattr(console_output, "_is_windows", lambda: True)
    monkeypatch.setattr(console_output, "_stream_is_tty", lambda _stream: True)
    monkeypatch.setattr(console_output, "_set_console_cp", lambda _cp: False)

    style = prepare_console(stream)
    assert style.utf8 is False
    assert style.mark(True) == "[OK]"
    assert style.mark(False) == "[!!]"

    emit(f"{style.mark(True)} 平台可达", stream=stream)
    stream.flush()
    assert buffer.getvalue().decode("gbk").strip() == "[OK] 平台可达"


def test_prepare_console_survives_stream_without_reconfigure() -> None:
    fake = _AsciiOnlyStream()
    style = prepare_console(fake)
    assert style.utf8 is False

    emit("✓ 平台可达", stream=fake)  # 不抛 UnicodeEncodeError 就算过
    written = "".join(fake.chunks)
    assert "?" in written
    assert "✓" not in written


# ------------------------------------------------ 真跑 CLI：check / uninstall


def test_main_check_survives_gbk_stdout(monkeypatch) -> None:
    stream, buffer = _gbk_stream()
    err_stream, _ = _gbk_stream()
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(sys, "stderr", err_stream)
    # 不碰网络与真 adapter：只留体检输出的编码路径
    monkeypatch.setattr(
        installer,
        "resolve_transport",
        lambda spec, **_kw: AdapterProbe(STATUS_MISSING, reason="PATH 上没有 claude-agent-acp"),
    )
    monkeypatch.setattr(
        installer,
        "preflight",
        lambda spec, **_kw: [
            Check("platform", True, "http://127.0.0.1:8700/health"),
            Check("credentials", False, "缺少 apikey（--api-key-file 或 --api-key）"),
        ],
    )

    code = installer.main(["check", "--cli", "claude", "--agent-id", AGENT_3])
    assert code == 1
    stream.flush()
    text = buffer.getvalue().decode("utf-8")
    assert "✓ platform" in text
    assert "✗ credentials: 缺少 apikey" in text
    assert "传输：" in text


def test_main_uninstall_survives_gbk_stdout(monkeypatch) -> None:
    stream, buffer = _gbk_stream()
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(sys, "stderr", _gbk_stream()[0])
    monkeypatch.setattr(installer, "spec_from_config", lambda spec: spec)
    monkeypatch.setattr(
        installer,
        "uninstall",
        lambda spec: InstallResult(ok=True, message="已卸载 agent 3", transport_note="传输走 cli"),
    )

    code = installer.main(["uninstall", "--agent-id", AGENT_3])
    assert code == 0
    stream.flush()
    text = buffer.getvalue().decode("utf-8")
    assert "✓ 已卸载 agent 3" in text
    assert "传输：传输走 cli" in text
