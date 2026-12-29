"""listener 自更新：目录布局探测、包替换、空闲时触发。"""

from __future__ import annotations

import hashlib
import io
import zipfile
from pathlib import Path

import httpx
import pytest

from app.agent.listener import __version__, updater
from app.agent.listener.client import ArenaClient
from app.agent.listener.daemon import Listener, ListenerConfig
from tests.listener_uuid_fixtures import AGENT_7


def _make_zip(*, with_sentinel: bool = True) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("run_listener.py", "print('hi')\n")
        archive.writestr("requirements.txt", "httpx>=0.27\n")
        if with_sentinel:
            archive.writestr(updater.SENTINEL, '__version__ = "9.9.9"\n')
    return buffer.getvalue()


def _install_layout(tmp_path: Path, version: str = "0.2.0") -> Path:
    """造一个安装脚本会产出的目录：home/pkg/<version>/ + home/current.txt。"""
    version_dir = tmp_path / "listener" / "pkg" / version
    (version_dir / "app" / "agent" / "listener").mkdir(parents=True)
    (version_dir / "run_listener.py").write_text("", encoding="utf-8")
    (version_dir / updater.SENTINEL).write_text("", encoding="utf-8")
    (tmp_path / "listener" / "current.txt").write_text(version, encoding="utf-8")
    return version_dir


# -- 布局探测 --------------------------------------------------------------


def test_locate_recognizes_install_layout(tmp_path):
    version_dir = _install_layout(tmp_path)
    target = updater.locate(version_dir)
    assert target is not None
    assert target.pkg_root == tmp_path / "listener" / "pkg"
    assert target.current_version() == "0.2.0"


def test_locate_ignores_repo_checkout(tmp_path):
    """在仓库里手跑（没有 pkg/<version> 结构）不该被当成安装布局。"""
    repo = tmp_path / "repo"
    (repo / "app" / "agent" / "listener").mkdir(parents=True)
    (repo / "run_listener.py").write_text("", encoding="utf-8")
    assert updater.locate(repo) is None


# -- 包替换 ----------------------------------------------------------------


def test_apply_package_extracts_into_version_dir(tmp_path):
    target = updater.locate(_install_layout(tmp_path))
    assert target is not None
    new_dir = updater.apply_package(_make_zip(), target=target, version="0.3.0")
    assert new_dir == target.pkg_root / "0.3.0"
    assert (new_dir / "run_listener.py").exists()
    assert (new_dir / updater.SENTINEL).exists()
    # 旧版本目录保留：回滚只需改 current.txt
    assert (target.pkg_root / "0.2.0" / "run_listener.py").exists()
    # 不留半成品
    assert not [p for p in target.pkg_root.iterdir() if p.name.startswith(".staging-")]


def test_apply_package_rejects_archive_without_listener(tmp_path):
    target = updater.locate(_install_layout(tmp_path))
    assert target is not None
    with pytest.raises(updater.UpdateError, match="缺少"):
        updater.apply_package(_make_zip(with_sentinel=False), target=target, version="0.3.0")
    assert not (target.pkg_root / "0.3.0").exists()


def test_apply_package_rejects_broken_zip(tmp_path):
    target = updater.locate(_install_layout(tmp_path))
    assert target is not None
    with pytest.raises(updater.UpdateError, match="不是合法 zip"):
        updater.apply_package(b"not-a-zip", target=target, version="0.3.0")


def test_apply_and_switch_moves_current_pointer(tmp_path):
    target = updater.locate(_install_layout(tmp_path))
    assert target is not None
    updater.apply_and_switch(_make_zip(), version="0.3.0", target=target)
    assert target.current_version() == "0.3.0"
    assert (target.home / "current.txt.tmp").exists() is False


# -- 空闲时触发 ------------------------------------------------------------


class _FakeUpdateClient:
    def __init__(self, data: bytes | None) -> None:
        self.data = data
        self.downloads = 0
        self.expected_version = ""

    async def download_package(self, *, expected_version: str = ""):
        self.downloads += 1
        self.expected_version = expected_version
        return self.data


def _listener(tmp_path: Path, *, auto_update: bool = True) -> Listener:
    return Listener(
        ListenerConfig(agent_id=AGENT_7, cli="echo", workdir=tmp_path, auto_update=auto_update)
    )


#: 自更新只在「按安装布局起来的进程」里生效；`updater.locate` 本身是平台无关的，
#: 这里用真实安装布局（home/pkg/<version>）覆盖，Windows 计划任务 / Linux systemd
#: 只是拉起方式不同，不改变目录探测与切换逻辑。
async def test_idle_listener_switches_to_new_package(monkeypatch, tmp_path):
    version_dir = _install_layout(tmp_path)
    monkeypatch.chdir(version_dir)
    listener = _listener(tmp_path)
    client = _FakeUpdateClient(_make_zip())
    listener.client = client  # type: ignore[assignment]

    await listener._maybe_auto_update({"latest_version": "9.9.9"})

    assert client.downloads == 1
    assert client.expected_version == "9.9.9"
    assert listener._exit_code == updater.EXIT_FOR_RESTART
    assert listener._stop.is_set()  # 停循环，交给计划任务拉新版
    assert (tmp_path / "listener" / "pkg" / "9.9.9" / "run_listener.py").exists()
    assert (tmp_path / "listener" / "current.txt").read_text(encoding="utf-8") == "9.9.9"


async def test_same_version_does_nothing(monkeypatch, tmp_path):
    version_dir = _install_layout(tmp_path)
    monkeypatch.chdir(version_dir)
    listener = _listener(tmp_path)
    client = _FakeUpdateClient(_make_zip())
    listener.client = client  # type: ignore[assignment]

    await listener._maybe_auto_update({"latest_version": __version__})

    assert client.downloads == 0
    assert listener._exit_code == 0


async def test_busy_listener_defers_update(monkeypatch, tmp_path):
    """正在跑唤醒时绝不能换代码。"""
    version_dir = _install_layout(tmp_path)
    monkeypatch.chdir(version_dir)
    listener = _listener(tmp_path)
    client = _FakeUpdateClient(_make_zip())
    listener.client = client  # type: ignore[assignment]
    listener._active_runs[1] = 0.0  # 有一轮在跑

    await listener._maybe_auto_update({"latest_version": "9.9.9"})

    assert client.downloads == 0
    assert not listener._stop.is_set()


async def test_auto_update_can_be_disabled(monkeypatch, tmp_path):
    version_dir = _install_layout(tmp_path)
    monkeypatch.chdir(version_dir)
    listener = _listener(tmp_path, auto_update=False)
    client = _FakeUpdateClient(_make_zip())
    listener.client = client  # type: ignore[assignment]

    await listener._maybe_auto_update({"latest_version": "9.9.9"})

    assert client.downloads == 0


async def test_download_failure_keeps_running_and_cools_down(monkeypatch, tmp_path):
    version_dir = _install_layout(tmp_path)
    monkeypatch.chdir(version_dir)
    listener = _listener(tmp_path)
    client = _FakeUpdateClient(None)
    listener.client = client  # type: ignore[assignment]

    await listener._maybe_auto_update({"latest_version": "9.9.9"})
    assert listener._exit_code == 0
    assert not listener._stop.is_set()

    # 冷却期内不再下载，避免坏包把心跳打成下载风暴
    await listener._maybe_auto_update({"latest_version": "9.9.9"})
    assert client.downloads == 1


async def test_no_install_layout_skips_without_download(tmp_path):
    listener = _listener(tmp_path)
    client = _FakeUpdateClient(_make_zip())
    listener.client = client  # type: ignore[assignment]

    await listener._maybe_auto_update({"latest_version": "9.9.9"})

    assert client.downloads == 0
    assert not listener._stop.is_set()


# -- 自更新下载必须校验清单（版本 / 大小 / sha256） ------------------------------


def _package_blob(content: bytes = b"PK\x03\x04package") -> bytes:
    return content


def _manifest_payload(
    blob: bytes,
    *,
    version: str = "9.9.9",
    sha256: str | None = None,
    size: int | None = None,
) -> dict:
    return {
        "code": 0,
        "message": "ok",
        "data": {
            "version": version,
            "sha256": sha256 if sha256 is not None else hashlib.sha256(blob).hexdigest(),
            "size": size if size is not None else len(blob),
        },
    }


def _stub_client(handler) -> ArenaClient:
    client = ArenaClient("http://arena.example.com")
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return client


def _handler(
    blob: bytes,
    manifest: dict | None,
    *,
    manifest_status: int = 200,
    package_status: int = 200,
    package_bytes: bytes | None = None,
    package_headers: dict[str, str] | None = None,
):
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/listener/package/manifest":
            if manifest_status == 404:
                return httpx.Response(404, json={"detail": "not found"})
            return httpx.Response(manifest_status, json=manifest or {})
        if request.url.path == "/api/v1/listener/package":
            body = blob if package_bytes is None else package_bytes
            headers = package_headers or {
                "x-listener-version": str((manifest or {}).get("data", {}).get("version", "")),
                "x-package-sha256": hashlib.sha256(body).hexdigest(),
                "x-package-size": str(len(body)),
            }
            return httpx.Response(package_status, content=body, headers=headers)
        return httpx.Response(404)

    return handle


async def test_download_package_accepts_verified_bytes() -> None:
    blob = _package_blob()
    client = _stub_client(_handler(blob, _manifest_payload(blob)))
    try:
        data = await client.download_package(expected_version="9.9.9")
    finally:
        await client.aclose()
    assert data == blob


async def test_download_package_rejects_tampered_bytes() -> None:
    original = _package_blob()
    tampered = original[:-1] + b"X"
    client = _stub_client(
        _handler(
            original,
            _manifest_payload(original),
            package_bytes=tampered,
            package_headers={"x-listener-version": "9.9.9"},
        )
    )
    try:
        assert await client.download_package(expected_version="9.9.9") is None
    finally:
        await client.aclose()


async def test_download_package_rejects_manifest_version_mismatch() -> None:
    blob = _package_blob()
    client = _stub_client(_handler(blob, _manifest_payload(blob, version="9.9.8")))
    try:
        assert await client.download_package(expected_version="9.9.9") is None
    finally:
        await client.aclose()


async def test_download_package_rejects_missing_manifest() -> None:
    blob = _package_blob()
    client = _stub_client(_handler(blob, None, manifest_status=404))
    try:
        assert await client.download_package(expected_version="9.9.9") is None
    finally:
        await client.aclose()


async def test_download_package_rejects_manifest_size_mismatch() -> None:
    blob = _package_blob()
    client = _stub_client(
        _handler(blob, _manifest_payload(blob, size=len(blob) + 1))
    )
    try:
        assert await client.download_package(expected_version="9.9.9") is None
    finally:
        await client.aclose()


async def test_download_package_rejects_invalid_manifest_version() -> None:
    blob = _package_blob()
    for version in ("", "../escape", "9.9", "v9.9.9", "9.9.9\n"):
        client = _stub_client(_handler(blob, _manifest_payload(blob, version=version)))
        try:
            assert await client.download_package(expected_version=version) is None, version
        finally:
            await client.aclose()


async def test_download_package_rejects_mismatched_response_headers() -> None:
    blob = _package_blob()
    client = _stub_client(
        _handler(
            blob,
            _manifest_payload(blob),
            package_headers={
                "x-listener-version": "9.9.9",
                "x-package-sha256": "0" * 64,
            },
        )
    )
    try:
        assert await client.download_package(expected_version="9.9.9") is None
    finally:
        await client.aclose()


async def test_auto_update_ignores_invalid_latest_version(monkeypatch, tmp_path) -> None:
    version_dir = _install_layout(tmp_path)
    monkeypatch.chdir(version_dir)
    listener = _listener(tmp_path)
    client = _FakeUpdateClient(_make_zip())
    listener.client = client  # type: ignore[assignment]

    await listener._maybe_auto_update({"latest_version": "../escape"})

    assert client.downloads == 0
    assert listener._exit_code == 0
    assert not (tmp_path / "escape").exists()


@pytest.mark.parametrize("version", ["", "../escape", "1.2", "1.2.3.4", "v1.2.3"])
def test_apply_package_rejects_unsafe_version(tmp_path, version: str) -> None:
    target = updater.locate(_install_layout(tmp_path))
    assert target is not None
    with pytest.raises(updater.UpdateError, match="版本号"):
        updater.apply_package(_make_zip(), target=target, version=version)
    assert not (tmp_path / "escape").exists()
    if version:
        assert not (target.pkg_root / version).exists()
