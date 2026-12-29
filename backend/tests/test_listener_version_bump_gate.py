"""check_listener_version_bump 门禁自测（真实 git + 真实退出码）。

覆盖门禁承诺的四件事：
1. 改了 listener 的 .py 但没 bump `__version__` → 非 0 退出；
2. bump 了就通过；
3. 注释/docstring、非 Python 资源变化同样触发；
4. `--staged` 按暂存区判断——工作区 bump 了但没 `git add`，pre-commit 仍要红。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from scripts.check_listener_version_bump import (
    is_comment_only_change,
    parse_version,
    version_key,
)

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_listener_version_bump.py"
INIT = "backend/app/agent/listener/__init__.py"
PROMPT = "backend/app/agent/listener/prompt.py"

INIT_SRC = '''"""listener 运行包。"""

__version__ = "1.2.1"
'''

PROMPT_SRC = '''"""prompt 正文。"""

# 这是一句注释
BASE_PROMPT = "你是交易助手"
'''


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _repo(tmp_path: Path) -> tuple[Path, str]:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "test")
    _git(root, "config", "user.email", "test@example.com")
    (root / INIT).parent.mkdir(parents=True)
    (root / INIT).write_text(INIT_SRC, encoding="utf-8")
    (root / PROMPT).write_text(PROMPT_SRC, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base")
    return root, _git(root, "rev-parse", "HEAD").stdout.strip()


def _run(root: Path, base: str, *extra: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root), "--base", base, *extra],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _bump(root: Path, version: str = "1.2.2") -> None:
    _write(root, INIT, INIT_SRC.replace("1.2.1", version))


def test_code_change_without_bump_is_red(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    _write(root, PROMPT, PROMPT_SRC.replace("你是交易助手", "你是打板助手"))

    result = _run(root, base)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "__version__" in result.stderr
    assert "没有提升" in result.stderr


def test_code_change_with_bump_is_green(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    _write(root, PROMPT, PROMPT_SRC.replace("你是交易助手", "你是打板助手"))
    _bump(root)

    result = _run(root, base)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "1.2.1 → 1.2.2" in result.stdout


def test_comment_only_package_change_requires_bump(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    _write(root, PROMPT, PROMPT_SRC.replace("# 这是一句注释", "# 这是一句新注释\n# 又一行"))

    result = _run(root, base)

    assert result.returncode == 1, result.stdout + result.stderr


def test_docstring_only_package_change_requires_bump(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    _write(root, PROMPT, PROMPT_SRC.replace('"""prompt 正文。"""', '"""prompt 正文（新说明）。"""'))

    result = _run(root, base)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "仅注释/docstring 1" in result.stderr


def test_new_listener_file_requires_bump(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    _write(root, "backend/app/agent/listener/installer.py", "INSTALL = True\n")

    result = _run(root, base)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "installer.py" in result.stderr


def test_deleted_listener_file_requires_bump(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    (root / PROMPT).unlink()

    result = _run(root, base)

    assert result.returncode == 1, result.stdout + result.stderr


def test_version_downgrade_is_red(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    _write(root, PROMPT, PROMPT_SRC.replace("你是交易助手", "你是打板助手"))
    _bump(root, "1.2.0")

    result = _run(root, base)

    assert result.returncode == 1, result.stdout + result.stderr


def test_non_listener_change_is_green(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    _write(root, "backend/app/core/config.py", "DEBUG = True\n")

    result = _run(root, base)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "没有改动 listener" in result.stdout


def test_staged_mode_requires_the_bump_to_be_staged(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    _write(root, PROMPT, PROMPT_SRC.replace("你是交易助手", "你是打板助手"))
    _bump(root)
    _git(root, "add", PROMPT)  # 只暂存代码，版本号留在工作区

    staged = _run(root, base, "--staged")
    working_tree = _run(root, base)

    assert staged.returncode == 1, staged.stdout + staged.stderr
    assert working_tree.returncode == 0, working_tree.stdout + working_tree.stderr


def test_staged_mode_green_when_both_staged(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    _write(root, PROMPT, PROMPT_SRC.replace("你是交易助手", "你是打板助手"))
    _bump(root)
    _git(root, "add", PROMPT, INIT)

    result = _run(root, base, "--staged")

    assert result.returncode == 0, result.stdout + result.stderr


def test_missing_base_is_red(tmp_path: Path) -> None:
    root, _base = _repo(tmp_path)

    result = _run(root, "refs/heads/does-not-exist")

    assert result.returncode == 1
    assert "找不到基线" in result.stderr


def test_parse_version_and_key() -> None:
    assert parse_version(INIT_SRC) == "1.2.1"
    assert parse_version("__version__='2.0.0'") == "2.0.0"
    assert parse_version('VERSION = "1.0.0"') == ""
    assert version_key("1.2.10") == (1, 2, 10)
    assert version_key("1.2.10") > version_key("1.2.9")
    assert version_key("1.3.0") == (1, 3, 0)
    assert version_key("1.2.3rc1") is None


def test_comment_only_fingerprint_ignores_formatting_but_not_prompt_text() -> None:
    reformatted = PROMPT_SRC.replace("# 这是一句注释", "# 换一句注释").replace(
        'BASE_PROMPT = "你是交易助手"', 'BASE_PROMPT   =   "你是交易助手"  # 行尾注释'
    )
    assert is_comment_only_change(PROMPT_SRC, reformatted)

    prompt_changed = PROMPT_SRC.replace("你是交易助手", "你是打板助手")
    assert not is_comment_only_change(PROMPT_SRC, prompt_changed)


def test_non_python_resource_requires_bump(tmp_path: Path) -> None:
    root, base = _repo(tmp_path)
    resource = "backend/app/agent/listener/defaults.json"
    _write(root, resource, '{"enabled": true}')
    _git(root, "add", resource)
    assert _run(root, base).returncode == 1
    _bump(root)
    assert _run(root, base).returncode == 0


def test_deleted_resource_requires_bump(tmp_path: Path) -> None:
    root, _ = _repo(tmp_path)
    resource = "backend/app/agent/listener/config.txt"
    _write(root, resource, "default")
    _git(root, "add", resource)
    _git(root, "commit", "-q", "-m", "resource")
    base = _git(root, "rev-parse", "HEAD").stdout.strip()
    (root / resource).unlink()
    assert _run(root, base).returncode == 1
