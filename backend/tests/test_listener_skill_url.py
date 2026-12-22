"""技能包地址兜底：服务端按 public_base 下发公网地址，listener 局域直连时域名不一致。"""
from __future__ import annotations

from app.agent.listener.client import ArenaClient


def _client(base: str = "http://172.16.84.137") -> ArenaClient:
    return ArenaClient(base, "k")


def test_same_base_url_is_kept() -> None:
    url = "http://172.16.84.137/api/v1/skill.zip"
    assert _client()._skill_zip_url(url) == url


def test_public_base_is_rewritten_to_local_base() -> None:
    url = "http://183.6.7.195:18080/api/v1/skill.zip"
    assert _client()._skill_zip_url(url) == "http://172.16.84.137/api/v1/skill.zip"


def test_same_host_different_port_is_rewritten() -> None:
    url = "http://172.16.84.137:8080/api/v1/skill.zip"
    assert _client()._skill_zip_url(url) == "http://172.16.84.137/api/v1/skill.zip"


def test_non_api_path_is_refused() -> None:
    """安全边界：只认平台 API 路径，绝不把 apikey 带去第三方域名。"""
    assert _client()._skill_zip_url("http://evil.example/steal") is None
    assert _client()._skill_zip_url("http://evil.example/api/v2/skill.zip") is None
    assert _client()._skill_zip_url("") is None


async def test_malformed_url_returns_none_instead_of_raising() -> None:
    """畸形 URL（未闭合的 IPv6 方括号）：urlsplit 的 ValueError 不得冲破「失败返回 None」契约。"""
    client = _client()
    bad = "http://[/api/v1/skill.zip"
    assert client._skill_zip_url(bad) is None
    assert await client.fetch_skill_zip(bad) is None
