"""把 listener 打成一个可直接运行的 zip（用户不必拉仓库）。"""

from __future__ import annotations

import io
import pathlib
import zipfile

BOOTSTRAP = '''"""一行启动：python run_listener.py --base-url ... --api-key ... --cli codex"""
import sys

from listener.__main__ import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
'''

README = """# Arena Listener

1. `pip install httpx`
2. `python run_listener.py --base-url {base} --api-key zt_xxx --cli codex`
3. 保持进程常驻（Windows 用 schtasks，macOS/Linux 用 systemd/launchd）

权限：owner 指令 = full（可下单，仍受 mandate/熔断约束）；平台事件 = held（只能看/记/排/撤单）。
"""


def build_zip(base_url: str) -> bytes:
    pkg = pathlib.Path(__file__).parent
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(pkg.glob("*.py")):
            if f.name in ("bundle.py", "__init__.py"):
                continue
            zf.writestr(f"listener/{f.name}", f.read_text(encoding="utf-8"))
        zf.writestr("listener/__init__.py", pkg.joinpath("__init__.py").read_text(encoding="utf-8"))
        zf.writestr("run_listener.py", BOOTSTRAP)
        zf.writestr("README.md", README.format(base=base_url))
    return buf.getvalue()
