"""技能包清单与 bootstrap（item 199）：版本口径、确定性与「不回传明文 key」。

版本口径写死在这里，是因为它同时是两个契约：
1. `/skill/manifest` 的 `version` 与 zip 内 `manifest.json` 的 `version` 必须一致；
2. 只有**内容**变了版本才变（构建时间、下载 host 都不该让所有 agent 白刷一遍）。
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile

from app.agent.listener import __version__ as listener_version
from app.agent.listener.acp.mcp_names import BASE_MCP_NAME
from app.agent.listener.acp.transport import arena_mcp_servers
from app.identity.application.bootstrap import CREDENTIAL_HINT, build_bootstrap
from app.identity.application.skill_package import (
    MANIFEST_NAME,
    PACKAGE_NAME,
    build_skill_manifest,
    build_skill_zip,
    current_skill_version,
    package_version,
)


def _zip_names(data: bytes) -> list[str]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return archive.namelist()


def test_manifest_is_deterministic() -> None:
    first = build_skill_manifest()
    second = build_skill_manifest()
    assert first == second
    assert first["zip_sha256"] == hashlib.sha256(build_skill_zip()).hexdigest()
    assert first["size"] == len(build_skill_zip())


def test_manifest_inside_zip_matches_served_manifest() -> None:
    base = "https://arena.test"
    data = build_skill_zip(base)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        inner = json.loads(archive.read(f"{PACKAGE_NAME}/{MANIFEST_NAME}"))

    served = build_skill_manifest(base)
    assert inner["version"] == served["version"]
    assert inner["built_at"] == served["built_at"]
    assert inner["files"] == served["files"]
    # zip 里除了清单本身，每个条目都要在 files 里有哈希（否则清单就是摆设）
    names = {name[len(PACKAGE_NAME) + 1 :] for name in archive.namelist()}
    assert names - {MANIFEST_NAME} == set(served["files"])


def test_manifest_hashes_match_zip_bytes() -> None:
    data = build_skill_zip()
    manifest = build_skill_manifest()
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for name, digest in manifest["files"].items():
            raw = archive.read(f"{PACKAGE_NAME}/{name}")
            assert hashlib.sha256(raw).hexdigest() == digest


def test_version_shape() -> None:
    version = current_skill_version()
    assert version.startswith(f"{listener_version}.")
    assert re.fullmatch(r"\d+\.\d+\.\d+\.[0-9a-f]{8}", version)


def test_version_ignores_host_but_tracks_content() -> None:
    assert build_skill_manifest("https://a.test")["version"] == build_skill_manifest(
        "https://b.test"
    )["version"]

    files = {"SKILL.md": "a" * 64}
    assert package_version(files) != package_version({"SKILL.md": "b" * 64})
    # 只改文件名也算改内容：agent 拿到的是按路径装的
    assert package_version(files) != package_version({"OTHER.md": "a" * 64})


def test_bootstrap_is_self_consistent() -> None:
    base = "https://arena.test"
    payload = build_bootstrap(base)
    manifest = build_skill_manifest(base)

    assert payload["listener_version"] == listener_version
    assert payload["skill_version"] == manifest["version"]
    assert payload["skill_zip_sha256"] == manifest["zip_sha256"]
    assert payload["skill_size"] == manifest["size"]
    assert payload["skill_zip_url"] == f"{base}/api/v1/skill.zip"
    assert payload["skill_manifest_url"] == f"{base}/api/v1/skill/manifest"
    assert payload["docs"]["install"].startswith(base)
    assert payload["docs"]["acp"].startswith(base)


def test_bootstrap_mcp_names_come_from_transport() -> None:
    """bootstrap 里的名字必须是传输层真正挂的那个，否则 agent 会去连一个不存在的 server。"""
    base = "https://arena.test"
    servers = build_bootstrap(base)["mcp_servers"]
    transport = arena_mcp_servers(base)

    assert [s["name"] for s in servers] == [s["name"] for s in transport]
    assert servers[0]["name"] == BASE_MCP_NAME
    assert servers[0]["url"] == transport[0]["url"]
    # 凭据只给占位符 + 说明，真 key 由本机 listener 在 headers 里带入
    assert any("Bearer" in hint for hint in servers[0]["headers_hint"])
    assert "sk-" not in json.dumps(servers, ensure_ascii=False)


def test_bootstrap_never_carries_a_plaintext_key() -> None:
    payload = build_bootstrap("https://arena.test")
    blob = json.dumps(payload, ensure_ascii=False).lower()

    assert "bearer sk-" not in blob
    assert "x-api-key: sk-" not in blob
    # api_key 这个键都不该出现（用 headers_hint/credential_hint 描述「怎么带」，而不是带来）
    assert "api_key" not in blob
    assert payload["credential_hint"] == CREDENTIAL_HINT
    assert "X-API-Key" in CREDENTIAL_HINT
