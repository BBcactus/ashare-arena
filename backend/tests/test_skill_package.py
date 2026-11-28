"""技能包（zip）：目录结构、frontmatter、钱花在哪（正文行数）、端点真实性。

技能正文每次加载都进上下文，所以 SKILL.md 必须瘦；工具清单放 `references/` 里按需读。
这里把「瘦」和「齐全」同时钉死，防止以后又有人把 75 个工具塞回正文。
"""

from __future__ import annotations

import io
import re
import zipfile
from fnmatch import fnmatchcase

import pytest
from fastapi.routing import APIRoute
from starlette.testclient import TestClient

from app.identity.application import skill_package
from app.identity.application.skill_package import (
    REFERENCE_SIZE_BUDGET,
    TOOL_REF_FILES,
    build_skill_zip,
    render_skill_body,
)
from app.main import app
from tests.test_mcp_tools_inventory import EXPECTED_TOOL_COUNT

ENDPOINT_RE = re.compile(r"/api/v1/[A-Za-z0-9_./{}-]+")
TOOL_ROW_RE = re.compile(r"^\| *\d+ *\| *`([a-z][a-z0-9_]*)`", re.MULTILINE)
BODY_LINE_BUDGET = 60


def _archive() -> zipfile.ZipFile:
    return zipfile.ZipFile(io.BytesIO(build_skill_zip()))


def _read(name: str) -> str:
    return _archive().read(f"ashare-arena/{name}").decode("utf-8")


def _body(markdown: str) -> str:
    """去掉 frontmatter 之后的正文。"""
    if markdown.startswith("---"):
        return markdown.split("---", 2)[2].lstrip("\n")
    return markdown


def _endpoints(text: str) -> set[str]:
    return {
        raw.rstrip("`'\".,;:)，。、")
        for raw in ENDPOINT_RE.findall(text)
        if raw.rstrip("`'\".,;:)，。、") != "/api/v1"
    }


def _walk_paths(routes: object) -> list[str]:
    paths: list[str] = []
    for route in routes:  # type: ignore[union-attr]
        if isinstance(route, APIRoute):
            paths.append(route.path)
            continue
        inner = getattr(route, "original_router", None)
        inner_routes = getattr(inner, "routes", None) or getattr(route, "routes", None)
        if inner_routes:
            paths.extend(_walk_paths(inner_routes))
    return paths


# -- 下载 -----------------------------------------------------------------------


def test_skill_zip_downloads_as_a_zip() -> None:
    response = TestClient(app).get("/api/v1/skill.zip")

    assert response.status_code == 200
    assert "zip" in response.headers["content-type"]
    assert "ashare-arena-skill.zip" in response.headers["content-disposition"]
    assert zipfile.is_zipfile(io.BytesIO(response.content))


# -- 目录结构 --------------------------------------------------------------------


def test_package_top_level_is_the_skill_directory() -> None:
    names = _archive().namelist()

    assert all(name.startswith("ashare-arena/") for name in names)
    assert "ashare-arena/SKILL.md" in names
    for name in (
        "SKILL.md",
        *TOOL_REF_FILES,
        "references/trading-discipline.md",
        "references/wake-flow.md",
        "references/session.md",
        "references/memory.md",
        "references/playbooks.md",
        "scripts/install-listener.ps1",
        "scripts/install-listener.sh",
    ):
        assert f"ashare-arena/{name}" in names, name


# -- SKILL.md -------------------------------------------------------------------


def test_skill_md_has_frontmatter_for_skill_discovery() -> None:
    text = _read("SKILL.md")

    assert text.startswith("---\n")
    header = text.split("---", 2)[1]
    assert "name: ashare-arena" in header
    assert re.search(r"^description: \S", header, re.MULTILINE)


def test_skill_md_body_stays_within_the_context_budget() -> None:
    body = _body(_read("SKILL.md"))

    lines = [line for line in body.splitlines() if line.strip()]
    assert len(lines) <= BODY_LINE_BUDGET, f"SKILL.md 正文 {len(lines)} 行，超预算"


def test_skill_md_only_references_registered_endpoints() -> None:
    registered = set(_walk_paths(app.routes))
    missing = sorted(
        path
        for path in _endpoints(_read("SKILL.md"))
        if not any(
            fnmatchcase(path, re.sub(r"\{[^}]+\}", "*", template)) for template in registered
        )
    )

    assert not missing, f"SKILL.md 里写了未注册的端点：{missing}"


# -- references -----------------------------------------------------------------


def test_tools_refs_together_list_every_registered_tool() -> None:
    names: list[str] = []
    for path in TOOL_REF_FILES:
        if path.endswith("tools-index.md"):
            continue
        names += TOOL_ROW_RE.findall(_read(path))

    assert names, "tools-*.md 里没有工具表"
    assert len(names) == len(set(names)) == EXPECTED_TOOL_COUNT


def test_tools_index_routes_to_files_that_are_in_the_package() -> None:
    names = set(_archive().namelist())
    index = _read("references/tools-index.md")

    assert "我要做 X" in index
    for target in re.findall(r"`references/(tools-[a-z-]+\.md)`", index):
        assert f"ashare-arena/references/{target}" in names, target


def test_packaged_account_instructions_match_owner_tools_and_risk_rules() -> None:
    from app.agent.api.account_mcp import server

    body = _read("SKILL.md")
    assert "references/tools-account-config.md" in body
    guide = _read("references/tools-account-config.md")
    for tool in server._tool_manager.list_tools():
        assert tool.name in guide
    assert "/mcp/account" in guide and "JWT" in guide
    assert "risk.mandate.board" in _read("references/trading-discipline.md")
    assert "角色决定 mandate" not in _read("references/playbooks.md")


def test_every_reference_stays_within_the_size_budget() -> None:
    for path in TOOL_REF_FILES + (
        "references/trading-discipline.md",
        "references/wake-flow.md",
        "references/session.md",
        "references/memory.md",
        "references/playbooks.md",
    ):
        size = len(_read(path).encode("utf-8"))
        assert size <= REFERENCE_SIZE_BUDGET, f"{path} {size} 字节，超 10KB 预算"


def test_references_are_not_empty() -> None:
    for name in (
        "trading-discipline.md",
        "wake-flow.md",
        "session.md",
        "memory.md",
        "playbooks.md",
    ):
        assert len(_read(f"references/{name}").strip()) > 500, name


def test_missing_docs_degrades_without_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(skill_package, "_repo_root", lambda: None)

    names = _archive().namelist()

    assert "ashare-arena/SKILL.md" in names
    assert "ashare-arena/references/playbooks.md" in names
    assert not [name for name in names if name.startswith("ashare-arena/references/tools-")]


# -- 可复现 ---------------------------------------------------------------------


@pytest.mark.parametrize("base", [None, "https://ashare-arena.cn"])
def test_build_is_byte_identical_across_calls(base: str | None) -> None:
    assert build_skill_zip(base) == build_skill_zip(base)


# -- 退回路径 -------------------------------------------------------------------


def test_skill_md_endpoint_matches_the_package_body() -> None:
    response = TestClient(app).get("/api/v1/skill.md")

    assert response.status_code == 200
    assert response.text == render_skill_body() == _body(_read("SKILL.md"))
    assert "<!doctype html" not in response.text.lower()
