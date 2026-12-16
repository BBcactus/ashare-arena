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
        "references/memory-flow.md",
        "references/memory-recall.md",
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


def test_packaged_references_use_full_open_tool_wording() -> None:
    """工具全放开（item 436）：技能包是 agent 的常驻说明书，不能再写「默认不可见」那套旧口径。

    S1 删掉了「按角色能力裁剪工具清单」整层，S2 把 prompt 与技能包的旧口径收口成
    「全部可见、开箱即用」。这条负向断言防止后续改文档/切片时把旧说法带回来——
    agent 在 prompt 里看到全量工具、却在技能包里读到「不可见」会怀疑工具坏了。
    """
    index = _read("references/tools-index.md")
    assert "默认可见" in index, "tools-index.md 应写明「85 个注册工具对所有 agent 默认可见」"

    stale = ("默认不可见", "owner 配置面", "strategy.config", "不在你的工具清单")
    for name in (*TOOL_REF_FILES, "references/playbooks.md"):
        text = _read(name)
        for phrase in stale:
            assert phrase not in text, f"{name} 还残留旧可见性口径：{phrase}"


def test_every_reference_stays_within_the_size_budget() -> None:
    for path in TOOL_REF_FILES + (
        "references/trading-discipline.md",
        "references/wake-flow.md",
        "references/session.md",
        "references/memory.md",
        "references/memory-flow.md",
        "references/memory-recall.md",
        "references/playbooks.md",
    ):
        size = len(_read(path).encode("utf-8"))
        assert size <= REFERENCE_SIZE_BUDGET, f"{path} {size} 字节，超 10KB 预算"


def test_memory_reference_covers_the_four_tables() -> None:
    """§3 的四张表是 agent 自省的前提；docs 改标题时不能让它静默漏掉。"""
    text = _read("references/memory.md")

    for marker in (
        "desk（工作台）",
        "note（笔记）",
        "plan（计划）",
        "agenda_item（议程）",
        "agent_memory_file（文件快照）",
    ):
        assert marker in text, f"references/memory.md 缺 §3 的表：{marker}"
    assert len(text.encode("utf-8")) <= REFERENCE_SIZE_BUDGET


def test_memory_recall_reference_covers_original_quotes_and_digests() -> None:
    text = _read("references/memory-recall.md")
    for marker in (
        "session_search",
        "memory_search",
        "source=session",
        "redacted",
        "本来可见",
        "历史材料",
        "不引向量",
    ):
        assert marker in text, f"references/memory-recall.md 缺：{marker}"
    assert len(text.encode("utf-8")) <= REFERENCE_SIZE_BUDGET


def test_memory_flow_reference_covers_flow_and_loss_boundary() -> None:
    """§4/§5/§6/§7 都要被摘到；缺任一节都会静默变成半份。

    `SKILL.md` 承诺 memory-flow 讲「客户端丢了什么」，所以 §5 的四小节标题与 §7 的
    「保留两份」口径都要在，防止后续改文档标题时静默漏摘。
    """
    text = _read("references/memory-flow.md")

    for marker in (
        "一轮唤醒里记忆怎么流动",
        "换机器、换客户端、换 agent 会丢什么",
        "同一个 agent，换电脑 / 重装 listener",
        "换成一个新 agent",
        "一个用户多个 agent",
        "同一个 agent 换 CLI",
        "记忆的边界",
        "prompt 只有索引",
        "冲突：保留两份，谁也不覆盖",
    ):
        assert marker in text, f"references/memory-flow.md 缺：{marker}"
    assert len(text.encode("utf-8")) <= REFERENCE_SIZE_BUDGET


def test_references_are_not_empty() -> None:
    for name in (
        "trading-discipline.md",
        "wake-flow.md",
        "session.md",
        "memory.md",
        "memory-flow.md",
        "memory-recall.md",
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
