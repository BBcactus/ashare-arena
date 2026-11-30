"""技能包自动同步（item 199）：校验、原子替换、回滚、退避。

这一组用例守的是「服务端换了文档，机器上那份能安全跟上」：
- 版本一致时**一个字节都不写**（不刷日志、不下载）；
- 下载/校验/替换任一步失败都不能把现有安装弄坏（尤其是 `.prev` 回滚）；
- autosync 关掉就是彻底不动（不能偷偷摸网络）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import zipfile
from pathlib import Path

import pytest

from app.agent.listener.skill_sync import (
    MANIFEST_NAME,
    PREV_SUFFIX,
    SKILL_NAME,
    TMP_PREFIX,
    SkillSyncer,
    SkillSyncError,
)

V1 = "0.6.0.aaaa1111"
V2 = "0.6.0.bbbb2222"


def make_zip(files: dict[str, str], *, version: str = V1, extra: dict[str, str] | None = None) -> bytes:
    """造一个技能包 zip：manifest 与文件哈希和真实构建同构。"""
    manifest = {
        "version": version,
        "built_at": "2026-01-01T00:00:00Z",
        "files": {
            name: hashlib.sha256(content.encode("utf-8")).hexdigest()
            for name, content in files.items()
        },
    }
    payload = dict(files)
    payload.update(extra or {})
    payload[MANIFEST_NAME] = json.dumps(manifest, ensure_ascii=False, sort_keys=True)
    import io

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in payload.items():
            archive.writestr(f"{SKILL_NAME}/{name}", content.encode("utf-8"))
    return buffer.getvalue()


def payload_for(data: bytes, *, version: str = V1, base: str = "http://127.0.0.1:8700") -> dict:
    return {
        "skill_version": version,
        "skill_zip_url": f"{base}/api/v1/skill.zip",
        "skill_zip_sha256": hashlib.sha256(data).hexdigest(),
    }


class FakeClient:
    def __init__(self, payload: dict | None, data: bytes = b"") -> None:
        self.payload = payload
        self.data = data
        self.bootstrap_calls = 0
        self.fetch_calls = 0

    async def bootstrap(self):
        self.bootstrap_calls += 1
        return self.payload

    async def fetch_skill_zip(self, url: str):
        self.fetch_calls += 1
        return self.data


def make_syncer(tmp_path: Path, client, **kwargs) -> SkillSyncer:
    return SkillSyncer(tmp_path / "skills", client, interval_hours=6.0, **kwargs)


# ---------------------------------------------------------------- 安装与版本


def test_install_writes_known_version(tmp_path: Path) -> None:
    data = make_zip({"SKILL.md": "# v1\n", "references/a.md": "a\n"})
    syncer = make_syncer(tmp_path, FakeClient(None))

    assert syncer.local_version() == ""
    assert syncer.install(data, expected_version=V1) == V1
    assert syncer.local_version() == V1
    assert (syncer.target / "SKILL.md").read_text(encoding="utf-8") == "# v1\n"
    assert (syncer.target / "references" / "a.md").is_file()
    assert json.loads(syncer.manifest_path.read_text(encoding="utf-8"))["version"] == V1


def test_install_replaces_old_copy_and_keeps_previous(tmp_path: Path) -> None:
    syncer = make_syncer(tmp_path, FakeClient(None))
    syncer.install(make_zip({"SKILL.md": "old\n"}), expected_version=V1)

    syncer.install(make_zip({"SKILL.md": "new\n"}, version=V2), expected_version=V2)

    assert syncer.local_version() == V2
    assert (syncer.target / "SKILL.md").read_text(encoding="utf-8") == "new\n"
    prev = syncer.target.with_name(syncer.target.name + PREV_SUFFIX)
    # `.prev` 留着上一版：换坏了有人能手工改名回去，不用重新下载
    assert (prev / "SKILL.md").read_text(encoding="utf-8") == "old\n"


def test_install_rolls_back_when_new_dir_cannot_be_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    syncer = make_syncer(tmp_path, FakeClient(None))
    syncer.install(make_zip({"SKILL.md": "old\n"}), expected_version=V1)

    real_rename = Path.rename

    def flaky_rename(self: Path, target):
        # 只让「临时目录 → 正式名」这一步失败，模拟 Windows 上杀软/文件占用
        if self.name.startswith(TMP_PREFIX):
            raise OSError("模拟占用")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", flaky_rename)
    with pytest.raises(SkillSyncError):
        syncer.install(make_zip({"SKILL.md": "new\n"}, version=V2), expected_version=V2)
    monkeypatch.setattr(Path, "rename", real_rename)

    assert syncer.local_version() == V1
    assert (syncer.target / "SKILL.md").read_text(encoding="utf-8") == "old\n"
    # 临时目录不能留在技能目录里（否则下次会被当成安装目录扫到）
    assert not any(p.name.startswith(TMP_PREFIX) for p in syncer.skills_root.iterdir())


# ---------------------------------------------------------------- 校验失败不覆写


def test_zip_sha_mismatch_keeps_existing_install(tmp_path: Path) -> None:
    syncer = make_syncer(tmp_path, FakeClient(None))
    syncer.install(make_zip({"SKILL.md": "old\n"}), expected_version=V1)

    data = make_zip({"SKILL.md": "new\n"}, version=V2)
    with pytest.raises(SkillSyncError):
        syncer.install(data, expected_version=V2, expected_sha256="0" * 64)

    assert syncer.local_version() == V1
    assert (syncer.target / "SKILL.md").read_text(encoding="utf-8") == "old\n"


def test_file_hash_mismatch_keeps_existing_install(tmp_path: Path) -> None:
    syncer = make_syncer(tmp_path, FakeClient(None))
    syncer.install(make_zip({"SKILL.md": "old\n"}), expected_version=V1)

    # 清单说 SKILL.md 是 "new\n"，实际给的字节不同 → 解压阶段逐文件校验就该拦住
    data = make_zip({"SKILL.md": "new\n"}, version=V2, extra={"SKILL.md": "tampered\n"})
    with pytest.raises(SkillSyncError):
        syncer.install(data, expected_version=V2)

    assert syncer.local_version() == V1
    assert (syncer.target / "SKILL.md").read_text(encoding="utf-8") == "old\n"


def test_version_mismatch_between_manifest_and_server_rejected(tmp_path: Path) -> None:
    syncer = make_syncer(tmp_path, FakeClient(None))
    with pytest.raises(SkillSyncError):
        syncer.install(make_zip({"SKILL.md": "x\n"}, version=V1), expected_version=V2)
    assert syncer.local_version() == ""


def test_missing_declared_file_rejected(tmp_path: Path) -> None:
    """清单里声明了但 zip 没带的文件：宁可整包不装，也不要半份技能。"""
    files = {"SKILL.md": "x\n", "references/missing.md": "m\n"}
    data = make_zip(files, version=V1)
    # 从 zip 里删掉一个文件但保留清单（重新打包，去掉 references/missing.md）
    import io

    source = zipfile.ZipFile(io.BytesIO(data))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as out:
        for name in source.namelist():
            if name.endswith("references/missing.md"):
                continue
            out.writestr(name, source.read(name))
    with pytest.raises(SkillSyncError):
        make_syncer(tmp_path, FakeClient(None)).install(buffer.getvalue(), expected_version=V1)


def test_path_traversal_rejected(tmp_path: Path) -> None:
    data = make_zip({"SKILL.md": "x\n"})
    import io

    source = zipfile.ZipFile(io.BytesIO(data))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as out:
        for name in source.namelist():
            out.writestr(name, source.read(name))
        out.writestr(f"{SKILL_NAME}/../evil.txt", "boom")
    with pytest.raises(SkillSyncError):
        make_syncer(tmp_path, FakeClient(None)).install(buffer.getvalue())


# ---------------------------------------------------------------- 仓库布局保护


def test_refuses_to_replace_git_workspace(tmp_path: Path) -> None:
    """技能目录里是 git 工作区时不动：那是源码，不是安装产物。"""
    syncer = make_syncer(tmp_path, FakeClient(None))
    syncer.target.mkdir(parents=True)
    (syncer.target / ".git").mkdir()

    with pytest.raises(SkillSyncError):
        syncer.install(make_zip({"SKILL.md": "x\n"}))
    assert (syncer.target / ".git").is_dir()


def test_refuses_to_replace_file(tmp_path: Path) -> None:
    syncer = make_syncer(tmp_path, FakeClient(None))
    syncer.target.parent.mkdir(parents=True)
    syncer.target.write_text("not a dir", encoding="utf-8")

    with pytest.raises(SkillSyncError):
        syncer.install(make_zip({"SKILL.md": "x\n"}))


# ---------------------------------------------------------------- 调度与退避


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def test_autosync_disabled_never_touches_network(tmp_path: Path) -> None:
    data = make_zip({"SKILL.md": "x\n"})
    client = FakeClient(payload_for(data), data)
    syncer = make_syncer(tmp_path, client, enabled=False)

    assert await syncer.maybe_sync(force=True) is None
    assert client.bootstrap_calls == 0
    assert client.fetch_calls == 0
    assert syncer.local_version() == ""


async def test_same_version_writes_nothing(tmp_path: Path) -> None:
    data = make_zip({"SKILL.md": "x\n"})
    syncer = make_syncer(tmp_path, FakeClient(None))
    syncer.install(data, expected_version=V1)
    before = (syncer.target / "SKILL.md").stat().st_mtime_ns

    client = FakeClient(payload_for(data))
    syncer.client = client
    assert await syncer.maybe_sync() is None
    assert client.fetch_calls == 0
    assert (syncer.target / "SKILL.md").stat().st_mtime_ns == before


async def test_new_version_downloaded_and_installed(tmp_path: Path) -> None:
    syncer = make_syncer(tmp_path, FakeClient(None))
    syncer.install(make_zip({"SKILL.md": "old\n"}), expected_version=V1)

    data = make_zip({"SKILL.md": "new\n"}, version=V2)
    syncer.client = FakeClient(payload_for(data, version=V2), data)
    assert await syncer.maybe_sync() == V2
    assert syncer.local_version() == V2
    assert (syncer.target / "SKILL.md").read_text(encoding="utf-8") == "new\n"


async def test_old_platform_without_bootstrap_is_silent(tmp_path: Path) -> None:
    """平台没有 /agent/bootstrap（老服务端）：静默跳过，不报错、不写任何文件。"""
    client = FakeClient(None)
    syncer = make_syncer(tmp_path, client)
    assert await syncer.maybe_sync(force=True) is None
    assert not syncer.target.exists()


async def test_failures_back_off_instead_of_retrying_every_heartbeat(tmp_path: Path) -> None:
    client = FakeClient(None)
    clock = Clock()
    syncer = SkillSyncer(tmp_path / "skills", client, interval_hours=6.0, clock=clock)

    assert await syncer.maybe_sync(force=True) is None
    assert client.bootstrap_calls == 1

    # 失败后立刻再问：退避窗口内，不发请求
    clock.now += 1.0
    assert await syncer.maybe_sync() is None
    assert client.bootstrap_calls == 1

    # 窗口过去才重试
    clock.now += 400.0
    assert await syncer.maybe_sync() is None
    assert client.bootstrap_calls == 2


async def test_download_failure_keeps_install_and_backs_off(tmp_path: Path) -> None:
    syncer = make_syncer(tmp_path, FakeClient(None))
    syncer.install(make_zip({"SKILL.md": "old\n"}), expected_version=V1)

    data = make_zip({"SKILL.md": "new\n"}, version=V2)
    client = FakeClient(payload_for(data, version=V2), b"")  # 下载失败
    syncer.client = client
    assert await syncer.maybe_sync(force=True) is None
    assert syncer.local_version() == V1
    assert (syncer.target / "SKILL.md").read_text(encoding="utf-8") == "old\n"


# ---------------------------------------------------------------- Windows 占用兜底


def test_install_falls_back_to_in_place_copy_when_target_is_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """目标目录被占用（WinError 5/32）时不能整个换装失败：就地覆盖 + 备份旧文件。

    Windows 上目录里任何一个文件被别的进程打开，`target.rename(prev)` 就报
    拒绝访问；但覆盖没被锁的文件仍然可行。旧文件必须留 `.bak-<时间戳>`，
    兜底覆盖坏了才有得回退。
    """
    syncer = make_syncer(tmp_path, FakeClient(None))
    syncer.install(
        make_zip({"SKILL.md": "old\n", "references/a.md": "a\n"}), expected_version=V1
    )

    real_rename = Path.rename

    def locked_rename(self: Path, target):
        if self == syncer.target:  # 只锁「旧目录改名 .prev」这一步
            raise PermissionError(13, "拒绝访问", str(self))
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", locked_rename)
    with caplog.at_level(logging.INFO, logger="app.agent.listener.skill_sync"):
        installed = syncer.install(
            make_zip({"SKILL.md": "new\n"}, version=V2), expected_version=V2
        )
    monkeypatch.setattr(Path, "rename", real_rename)

    assert installed == V2
    assert syncer.local_version() == V2
    assert (syncer.target / "SKILL.md").read_text(encoding="utf-8") == "new\n"
    backups = [p for p in syncer.skills_root.iterdir() if ".bak-" in p.name]
    assert len(backups) == 1
    assert (backups[0] / "SKILL.md").read_text(encoding="utf-8") == "old\n"
    # 临时目录不能留在技能目录里（否则下次会被当成安装目录扫到）
    assert not any(p.name.startswith(TMP_PREFIX) for p in syncer.skills_root.iterdir())
    assert any("skill_sync.fallback_copy" in r.message for r in caplog.records)


def test_install_fallback_error_names_path_and_original_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """兜底也失败时要报清「哪个文件 + 原始异常」，否则 owner 不知道该关哪个进程。"""
    syncer = make_syncer(tmp_path, FakeClient(None))
    syncer.install(make_zip({"SKILL.md": "old\n"}), expected_version=V1)

    real_rename = Path.rename
    real_copy = shutil.copy2
    blocked = syncer.target / "SKILL.md"

    def locked_rename(self: Path, target):
        if self == syncer.target:
            raise PermissionError(13, "拒绝访问", str(self))
        return real_rename(self, target)

    def blocked_copy(src, dst, **kwargs):
        if Path(dst) == blocked:
            raise PermissionError(13, "文件被占用", str(dst))
        return real_copy(src, dst, **kwargs)

    monkeypatch.setattr(Path, "rename", locked_rename)
    monkeypatch.setattr(shutil, "copy2", blocked_copy)
    with pytest.raises(SkillSyncError) as excinfo:
        syncer.install(make_zip({"SKILL.md": "new\n"}, version=V2), expected_version=V2)
    monkeypatch.setattr(Path, "rename", real_rename)
    monkeypatch.setattr(shutil, "copy2", real_copy)

    message = str(excinfo.value)
    assert str(blocked) in message
    assert "文件被占用" in message
    # 覆盖失败不破坏旧安装：目标文件还是老的
    assert (syncer.target / "SKILL.md").read_text(encoding="utf-8") == "old\n"
