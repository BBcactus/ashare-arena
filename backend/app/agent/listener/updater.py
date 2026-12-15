"""listener 自更新：把新运行包放到新目录、改 `current.txt`，然后退出等重启。

三个边界，决定了这里为什么这么写：

1. **不自我 exec**。进程内替换自己正在执行的代码，出问题就是"装了半死"：目录换了、
   进程还跑着旧代码，日志和状态对不上。这里只落文件，让计划任务 / systemd 把新版拉起来。
2. **只在空闲时换**。正在跑唤醒（agent CLI 在改文件、下单）时绝不换代码，否则同一轮里
   前半段旧逻辑后半段新逻辑，排查噩梦。
3. **新版本目录独立**。旧目录留着不删：新版起不来时，把 `current.txt` 改回去就回滚了。
"""

from __future__ import annotations

import io
import os
import shutil
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path

from app.shared.kernel.public_url import is_valid_version

#: 运行包里必须存在这个文件，否则解压出来的东西根本不是 listener
SENTINEL = "app/agent/listener/__init__.py"

#: 退出码：让计划任务（RestartCount）/ systemd（Restart=on-failure）把进程拉起来
EXIT_FOR_RESTART = 75


class UpdateError(RuntimeError):
    """更新失败（下载坏了、包结构不对、目录不可写）。"""


def require_version(value: str) -> str:
    """校验版本号并返回去空白后的值；非法值抛 `UpdateError`，绝不落到路径里。"""
    version = (value or "").strip()
    if not version:
        raise UpdateError("版本号为空")
    if not is_valid_version(version):
        raise UpdateError(f"版本号非法（只允许 x.y.z 三段数字）：{version!r}")
    return version


@dataclass(frozen=True, slots=True)
class UpdateTarget:
    """安装脚本约定的布局：`<home>/pkg/<version>/…` + `<home>/current.txt`。"""

    home: Path
    pkg_root: Path

    @property
    def current_file(self) -> Path:
        return self.home / "current.txt"

    def version_dir(self, version: str) -> Path:
        return self.pkg_root / version

    def current_version(self) -> str:
        try:
            return self.current_file.read_text(encoding="utf-8").strip()
        except OSError:
            return ""


def locate(current_dir: Path | None = None) -> UpdateTarget | None:
    """从当前工作目录推断安装布局；不是安装出来的（比如在仓库里手跑）返回 None。

    安装脚本把每个版本的包解到 `pkg/<version>/`，然后 `cd` 进去跑 `run_listener.py`，
    所以 `cwd` 的父目录就是 `pkg`。用 `run_listener.py` 做探测，避免把任意深度的目录
    误判成安装布局。
    """
    cwd = (current_dir or Path.cwd()).resolve()
    if not (cwd / "run_listener.py").exists():
        return None
    pkg_root = cwd.parent
    if pkg_root.name != "pkg":
        return None
    return UpdateTarget(home=pkg_root.parent, pkg_root=pkg_root)


def apply_package(data: bytes, *, target: UpdateTarget, version: str) -> Path:
    """解压运行包到 `pkg/<version>/`，返回新目录。

    先解到 `.staging-*` 再整体 rename：中途失败不会留下一个"看起来完整"的版本目录，
    也就不会出现 `current.txt` 指向半拉包的情况。
    """
    version = require_version(version)
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise UpdateError(f"运行包不是合法 zip：{exc}") from exc
    names = set(archive.namelist())
    if SENTINEL not in names:
        raise UpdateError(f"运行包缺少 {SENTINEL}")

    target.pkg_root.mkdir(parents=True, exist_ok=True)
    staging = target.pkg_root / f".staging-{uuid.uuid4().hex[:12]}"
    final = target.version_dir(version)
    staging.mkdir(parents=True, exist_ok=False)
    try:
        archive.extractall(staging)
        if final.exists():
            shutil.rmtree(final, ignore_errors=True)
        os.replace(staging, final)
    except Exception as exc:
        shutil.rmtree(staging, ignore_errors=True)
        raise UpdateError(f"解压失败：{exc}") from exc
    return final


def switch_current(target: UpdateTarget, version: str) -> None:
    """原子地改写 `current.txt`（下一次被拉起时 `run.cmd` 就会 cd 到新目录）。"""
    version = require_version(version)
    tmp = target.current_file.with_suffix(".txt.tmp")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(version, encoding="utf-8")
    os.replace(tmp, target.current_file)


def apply_and_switch(data: bytes, *, version: str, target: UpdateTarget) -> Path:
    new_dir = apply_package(data, target=target, version=version)
    switch_current(target, version)
    return new_dir
