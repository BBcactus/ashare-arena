"""把 listener 打成一个可直接运行的 zip（用户不必拉仓库）。

包里保持 `app/agent/listener/` 的原目录结构——listener 内部用的是
`from app.agent.listener.xxx import ...` 绝对导入，改成扁平结构会直接 ImportError
（早期版本就这么错过一次）。
"""

from __future__ import annotations

import io
import pathlib
import zipfile

from app.agent.listener import MIN_PYTHON, __version__
from app.agent.listener.install_scripts import PS1, SH

BOOTSTRAP = '''"""一行启动：python run_listener.py --base-url ... --api-key ... --cli codex"""
import sys

# 计划任务里没有控制台，Windows 会把 stdout 落到 ANSI 代码页，日志就成了乱码。
# 显式钉成 UTF-8，运维照着日志排障时能直接读中文。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from app.agent.listener.__main__ import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
'''

README = """# Arena Listener v{version}

用户机器上不需要本仓库，这个包就是全部。

1. `pip install -r requirements.txt`
2. 把 apikey 写进 `~/.arena-runs/agent-<id>/api-key`（权限 600），再跑
   `python run_listener.py --base-url {base} --api-key-file ~/.arena-runs/agent-<id>/api-key --cli codex`
3. 常驻交给系统（Windows 计划任务 / systemd），**别用 python -m app.agent.listener.installer**
   —— 那是给开发者在本仓库里用的。

同一台机器接多个 agent 时，每个 agent 一份 workdir、一份 key 文件、一个 `--agent-id`；
**不要**把 key 塞进共享环境变量，否则第二个 agent 会把第一个的凭证顶掉。

权限：owner 指令 = full（可下单，仍受 mandate/熔断约束）；平台事件 = held（只能看/记/排/撤单）。
"""

REQUIREMENTS = "httpx>=0.27\n"

#: 不打进包里：本仓库专用的安装器（分发侧由 install.ps1 / install.sh 负责）
EXCLUDED = {"bundle.py", "install_scripts.py", "installer.py"}


def build_zip(base_url: str) -> bytes:
    pkg = pathlib.Path(__file__).parent
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        # 包内保留 app.agent.listener 的层次，绝对导入才不会断
        zf.writestr("app/__init__.py", "")
        zf.writestr("app/agent/__init__.py", pkg.parent.joinpath("__init__.py").read_text(encoding="utf-8"))
        # 递归：listener 下已有子包（acp/ 拆成 detect + transport），只打平级 *.py 会让
        # 运行包里的 `from app.agent.listener.acp import ...` 直接 ImportError。
        for f in sorted(pkg.rglob("*.py")):
            rel = f.relative_to(pkg).as_posix()
            if rel in EXCLUDED:
                continue
            zf.writestr(f"app/agent/listener/{rel}", f.read_text(encoding="utf-8"))
        # listener 与身份域共用同一份命名规则（`app.shared.kernel.agent_naming`），
        # 包里必须带上，否则 `--api-key-file` 的默认值在用户机器上 ImportError。
        app_dir = pkg.parent.parent
        for rel in ("shared/__init__.py", "shared/kernel/__init__.py", "shared/kernel/agent_naming.py"):
            source = app_dir / rel
            zf.writestr(f"app/{rel}", source.read_text(encoding="utf-8"))
        zf.writestr("app/agent/listener/bundle.py", "# 分发侧模块，运行包内不需要\n")
        zf.writestr("app/agent/listener/install_scripts.py", "# 分发侧模块，运行包内不需要\n")
        zf.writestr("run_listener.py", BOOTSTRAP)
        zf.writestr("requirements.txt", REQUIREMENTS)
        zf.writestr("README.md", README.format(base=base_url, version=__version__))
        zf.writestr("VERSION", __version__)
    return buf.getvalue()


def render_install_ps1(base_url: str) -> str:
    return PS1.replace("__BASE_URL__", base_url)


def render_install_sh(base_url: str) -> str:
    return SH.replace("__BASE_URL__", base_url)


def min_python_text() -> str:
    return ".".join(str(part) for part in MIN_PYTHON)
