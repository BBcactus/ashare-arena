"""技能包自动同步：让机器上那份 skill 跟上服务端（item 199）。

**为什么需要**：`~/.claude/skills/ashare-arena/` 是安装当天从 `/api/v1/skill.zip` 解压
的。之后服务端改 `SKILL.md`、references、安装脚本，机器上那份不会变——agent 一直按
旧规则干活，而没有任何地方能看出来它旧了。

**怎么判断**：`GET /api/v1/agent/bootstrap` 带当前 `skill_version`，本机读
`<skills>/ashare-arena/manifest.json` 的 `version` 比对。一致就什么都不做（不刷日志）；
不一致才下载、校验、原子替换。

**安全边界**（踩过再改）：
- 下载后先校验 `zip_sha256`，解压时再逐文件比对清单里的 sha256——只校验版本号等于
  信任一个可能被代理截断的包；
- 解压到带 pid/uuid 的临时目录，整包校验通过才换；换法是「旧目录改名 `.prev` →
  临时目录改名正式名」，rename 失败把 `.prev` 换回来；Windows 上目录改名被占用
  （WinError 5/32）时退回「逐个文件就地覆盖」，旧文件备份成 `.bak-<时间戳>`；
- 目标目录是符号链接、或里面是 git 工作区（`<target>/.git`）时**拒绝替换**：仓库手跑
  布局下误删的是别人的源码，不是安装产物；
- 失败只 warning + 退避（5 分钟起翻倍，封顶一个同步周期），不抛到唤醒循环——技能包旧
  了还能干活，网络抖一下不能让 listener 退出。
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import shutil
import time
import uuid
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

logger = logging.getLogger(__name__)

#: 技能目录名（与 `skill_package.PACKAGE_NAME` 一致；这里不 import identity，避免把后端
#: 应用层拖进 listener 的轻量运行包）
SKILL_NAME = "ashare-arena"
MANIFEST_NAME = "manifest.json"
PREV_SUFFIX = ".prev"
TMP_PREFIX = ".ashare-arena.tmp-"

#: Windows 上「目标被占用 / 没权限」的错误码：5 拒绝访问，32 文件被另一进程占用
_BUSY_WINERRORS = frozenset({5, 32})


def _replace_blocked(exc: OSError) -> bool:
    """rename/删除目标目录失败是不是「被占用或没权限」——只有这类才就地覆盖。

    Windows 对应 WinError 5 / 32（`PermissionError` 已覆盖 5）；POSIX 只认
    `PermissionError`（EACCES/EPERM），其它 IO 错误仍按失败上报。
    """
    if isinstance(exc, PermissionError):
        return True
    return getattr(exc, "winerror", None) in _BUSY_WINERRORS

#: 默认同步周期（小时）：服务端文档不是分钟级变化，6 小时足够且几乎无成本
DEFAULT_INTERVAL_HOURS = 6.0
#: 失败退避基数（秒）：5 分钟 → 10 → 20 … 封顶一个同步周期
RETRY_BASE_SECONDS = 300.0


class SkillSyncError(RuntimeError):
    """技能包同步/校验/替换失败（调用方只记 warning，不向上抛）。"""


class SkillSyncer:
    """一个技能目录的同步器：直接测试 `install()`，不依赖网络。"""

    def __init__(
        self,
        skills_root: str | Path,
        client,
        *,
        enabled: bool = True,
        interval_hours: float = DEFAULT_INTERVAL_HOURS,
        clock=time.monotonic,
    ) -> None:
        self.skills_root = Path(skills_root).expanduser()
        self.client = client
        self.enabled = bool(enabled)
        self.interval = max(0.05, float(interval_hours)) * 3600.0
        self._clock = clock
        #: 下次允许尝试的 monotonic 秒；0 = 立刻可以试
        self._next_try = 0.0
        self._failures = 0
        self._running = False
        self._last_seen_version = ""

    # -- 本机状态 -------------------------------------------------------

    @property
    def target(self) -> Path:
        return self.skills_root / SKILL_NAME

    @property
    def manifest_path(self) -> Path:
        return self.target / MANIFEST_NAME

    def local_manifest(self) -> dict[str, Any] | None:
        try:
            data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def local_version(self) -> str:
        """本机技能包版本；没装/清单坏了返回空串（服务端按「不知道」处理）。"""
        manifest = self.local_manifest()
        return str(manifest.get("version") or "") if manifest else ""

    # -- 同步 -----------------------------------------------------------

    async def maybe_sync(self, *, force: bool = False) -> str | None:
        """到点且版本落后才下载；返回新版本号，没动作（含失败）返回 None。"""
        if not self.enabled or self._running:
            return None
        now = self._clock()
        if not force and now < self._next_try:
            return None
        self._running = True
        try:
            return await self._sync_once(now)
        finally:
            # 必须复位：否则第一次同步之后这个进程再也不会检查版本
            self._running = False

    async def _sync_once(self, now: float) -> str | None:
        try:
            payload = await self.client.bootstrap()
            if not payload:
                # 老平台没有 bootstrap（404）或网络不通：静默 + 退避，绝不影响唤醒。
                self._schedule_retry(now, "bootstrap 不可用（平台旧版或网络不通）")
                return None
            latest = str(payload.get("skill_version") or "")
            current = self.local_version()
            if not latest or latest == current:
                self._succeed(now)
                return None  # 一致：什么都不写
            data = await self.client.fetch_skill_zip(str(payload.get("skill_zip_url") or ""))
            if not data:
                self._schedule_retry(now, "下载技能包失败")
                return None
            version = self.install(
                data,
                expected_version=latest,
                expected_sha256=str(payload.get("skill_zip_sha256") or ""),
            )
        except Exception as exc:  # noqa: BLE001 - 同步是旁路，任何失败都只降级
            self._schedule_retry(now, str(exc))
            return None
        self._succeed(now)
        logger.info("技能包已更新：%s → %s（%s）", current or "未安装", version, self.target)
        return version

    def install(
        self,
        data: bytes,
        *,
        expected_version: str = "",
        expected_sha256: str = "",
    ) -> str:
        """校验并原子安装一个技能包 zip，返回装上的版本号。失败抛 `SkillSyncError`。"""
        if expected_sha256:
            actual = hashlib.sha256(data).hexdigest()
            if actual != expected_sha256:
                raise SkillSyncError(
                    f"zip sha256 不一致（期望 {expected_sha256[:12]}…，实际 {actual[:12]}…）"
                )
        try:
            archive = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile as exc:
            raise SkillSyncError("技能包不是合法 zip") from exc
        with archive:
            manifest = self._read_manifest(archive)
            version = str(manifest.get("version") or "")
            if not version:
                raise SkillSyncError("manifest.json 缺 version")
            if expected_version and version != expected_version:
                raise SkillSyncError(
                    f"包内版本 {version} 与服务端下发的 {expected_version} 不一致"
                )
            files = manifest.get("files")
            if not isinstance(files, dict) or not files:
                raise SkillSyncError("manifest.json 缺 files 清单")
            self._assert_safe_target()
            self.skills_root.mkdir(parents=True, exist_ok=True)
            tmp = self.skills_root / f"{TMP_PREFIX}{uuid.uuid4().hex[:12]}"
            tmp.mkdir(parents=True, exist_ok=False)
            try:
                extracted = self._extract(archive, tmp, files)
                missing = sorted(set(files) - extracted)
                if missing:
                    raise SkillSyncError(f"包内缺清单声明的文件：{', '.join(missing[:5])}")
                # 版本戳最后写：它出现在目录里就代表整包已完整落盘。
                (tmp / MANIFEST_NAME).write_text(
                    json.dumps(manifest, ensure_ascii=False, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
                self._swap(tmp)
            except Exception:
                shutil.rmtree(tmp, ignore_errors=True)
                raise
        return version

    # -- 校验与替换 -----------------------------------------------------

    @staticmethod
    def _read_manifest(archive: zipfile.ZipFile) -> dict[str, Any]:
        name = f"{SKILL_NAME}/{MANIFEST_NAME}"
        try:
            raw = archive.read(name)
        except KeyError as exc:
            raise SkillSyncError("技能包缺 manifest.json") from exc
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise SkillSyncError("manifest.json 不是合法 JSON") from exc
        if not isinstance(data, dict):
            raise SkillSyncError("manifest.json 不是对象")
        return data

    @staticmethod
    def _relative(name: str) -> str | None:
        """zip 条目 → 包内相对路径；越界/绝对路径/非本包条目返回 None。"""
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts:
            return None
        parts = [part for part in path.parts if part not in ("", ".")]
        if not parts or parts[0] != SKILL_NAME or len(parts) == 1:
            return None
        return str(PurePosixPath(*parts[1:]))

    def _extract(
        self, archive: zipfile.ZipFile, tmp: Path, files: dict[str, Any]
    ) -> set[str]:
        extracted: set[str] = set()
        for info in archive.infolist():
            if info.is_dir():
                continue
            relative = self._relative(info.filename)
            if relative is None:
                raise SkillSyncError(f"技能包含非法路径：{info.filename}")
            if relative == MANIFEST_NAME:
                continue  # 清单最后单独写，保证它代表「整包完整」
            content = archive.read(info)
            expected = files.get(relative)
            if expected is None:
                raise SkillSyncError(f"技能包多出清单未声明的文件：{relative}")
            actual = hashlib.sha256(content).hexdigest()
            if actual != expected:
                raise SkillSyncError(f"文件校验失败：{relative}")
            destination = tmp.joinpath(*PurePosixPath(relative).parts)
            try:
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(content)
            except OSError as exc:
                raise SkillSyncError(f"写入 {relative} 失败：{exc}") from exc
            extracted.add(relative)
        return extracted

    def _assert_safe_target(self) -> None:
        """不许替换符号链接或 git 工作区：那两种布局里「旧目录」不是安装产物。"""
        target = self.target
        if target.is_symlink():
            raise SkillSyncError(f"{target} 是符号链接，拒绝自动替换")
        if target.exists() and not target.is_dir():
            raise SkillSyncError(f"{target} 不是目录，拒绝自动替换")
        if (target / ".git").exists():
            raise SkillSyncError(f"{target} 里是 git 工作区，拒绝自动替换")

    def _swap(self, tmp: Path) -> None:
        """旧目录改名 `.prev` → 新目录改名正式名；被占用时退回就地覆盖。

        Windows 上目标目录里只要有一个文件被别的进程打开（杀软扫描、编辑器、
        正在跑的子进程），rename 就报 WinError 5/32。这时换不了目录，但覆盖
        没被锁的文件仍然可以——改走 `_copy_in_place`，旧文件先备份。
        """
        target = self.target
        prev = target.with_name(target.name + PREV_SUFFIX)
        if prev.is_symlink() or prev.is_file():
            prev.unlink()
        elif prev.exists():
            shutil.rmtree(prev, ignore_errors=True)
        had_old = target.exists()
        if had_old:
            try:
                target.rename(prev)
            except OSError as exc:
                if _replace_blocked(exc) and target.is_dir() and not target.is_symlink():
                    self._copy_in_place(tmp)
                    return
                raise SkillSyncError(f"旧技能目录改名失败：{exc}") from exc
        try:
            tmp.rename(target)
        except OSError as exc:
            if had_old and prev.exists() and not target.exists():
                try:
                    prev.rename(target)
                except OSError:  # pragma: no cover - 回滚再失败只能把现场留在 .prev
                    logger.error("回滚失败：旧技能目录还在 %s，请手工改名回 %s", prev, target)
            if _replace_blocked(exc) and target.is_dir() and not target.is_symlink():
                self._copy_in_place(tmp)
                return
            raise SkillSyncError(f"新技能目录启用失败：{exc}") from exc

    def _copy_in_place(self, tmp: Path) -> None:
        """就地覆盖安装：被覆盖的旧文件逐个备份到 `.bak-<时间戳>`，清单最后写。

        `tmp` 里除 `manifest.json` 外都是清单声明的文件；清单最后落盘，保持与
        正常换装同一个不变量：目标目录里出现新清单才算整包完整。
        旧包里多出来、新包不再声明的文件不删——它们此刻多半正被占用，删不掉；
        留给下一次正常换装清理。
        """
        target = self.target
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup_root = target.with_name(f"{target.name}.bak-{stamp}-{uuid.uuid4().hex[:4]}")
        copied = 0
        try:
            for source in sorted(tmp.rglob("*")):
                if not source.is_file():
                    continue
                relative = source.relative_to(tmp)
                if relative.as_posix() == MANIFEST_NAME:
                    continue
                destination = target / relative
                try:
                    if destination.exists():
                        kept = backup_root / relative
                        kept.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(destination, kept)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, destination)
                except OSError as exc:
                    raise SkillSyncError(
                        f"就地覆盖 {destination} 失败（旧文件备份在 {backup_root}）：{exc}"
                    ) from exc
                copied += 1
            old_manifest = target / MANIFEST_NAME
            if old_manifest.exists():
                kept = backup_root / MANIFEST_NAME
                kept.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(old_manifest, kept)
            shutil.copy2(tmp / MANIFEST_NAME, target / MANIFEST_NAME)
        except OSError as exc:
            raise SkillSyncError(
                f"就地覆盖 {target} 失败（旧文件备份在 {backup_root}）：{exc}"
            ) from exc
        shutil.rmtree(tmp, ignore_errors=True)
        # 事件名固定，方便从日志统计 Windows 兜底发生了多少次（docs/agent-listener.md）
        logger.info(
            "skill_sync.fallback_copy target=%s files=%d backup=%s",
            target,
            copied,
            backup_root,
        )

    # -- 退避 -----------------------------------------------------------

    def _succeed(self, now: float) -> None:
        self._failures = 0
        self._next_try = now + self.interval

    def _schedule_retry(self, now: float, reason: str) -> None:
        self._failures += 1
        delay = min(self.interval, RETRY_BASE_SECONDS * (2 ** (self._failures - 1)))
        self._next_try = now + delay
        logger.warning(
            "技能包同步失败（第 %d 次，%d 秒后重试）：%s",
            self._failures,
            int(delay),
            reason,
        )
