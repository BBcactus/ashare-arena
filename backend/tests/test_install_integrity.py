"""客户端安装链路完整性校验（安全扫描 VULN-04）。

- `/api/v1/listener/package` 的运行包必须与 `/api/v1/listener/package/manifest` 的
  `{version, sha256, size}` 字节一致，且响应头带同一摘要；构建必须确定性（同输入同字节）。
- `install.sh` / `install.ps1` 下载运行包后、解压前必须校验 sha256，不匹配或拿不到清单
  一律 fail closed；`--base-url` / `-BaseUrl` 必须做输入校验；明文 http 明确告警，
  `--require-https` / `-RequireHttps` 可强制 HTTPS。
- 技能包 `skill.zip` 与 `/api/v1/skill/manifest` 摘要一致性（已有能力，这里上锁）。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Self

import pytest
from starlette.testclient import TestClient

from app.agent.listener import __version__ as listener_version
from app.agent.listener.bundle import build_zip, render_install_ps1, render_install_sh
from app.core.config import settings
from app.main import app

DOMAIN = "https://ashare-arena.cn"
AGENT_ID = "11111111-1111-1111-1111-111111111111"


# -- 运行包确定性 + 清单/响应头一致性 -------------------------------------------


def test_listener_package_build_is_byte_identical_across_time() -> None:
    """zip 条目时间戳必须固定：否则 manifest 与 package 跨秒调用就哈希不一致。"""
    first = build_zip("https://arena.example.com")
    time.sleep(1.1)
    second = build_zip("https://arena.example.com")
    assert first == second


def test_listener_package_manifest_matches_package_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "public_base_url", DOMAIN)
    client = TestClient(app)

    manifest_response = client.get("/api/v1/listener/package/manifest")
    assert manifest_response.status_code == 200, manifest_response.text
    data = manifest_response.json()["data"]
    assert data["version"] == listener_version
    assert re.fullmatch(r"[0-9a-f]{64}", data["sha256"])
    assert isinstance(data["size"], int) and data["size"] > 0

    package = client.get("/api/v1/listener/package")
    assert package.status_code == 200
    assert package.headers["x-listener-version"] == listener_version
    assert package.headers["x-package-sha256"] == data["sha256"]
    assert package.headers["x-package-size"] == str(data["size"])
    assert data["size"] == len(package.content)
    assert data["sha256"] == hashlib.sha256(package.content).hexdigest()

    # 再取一次 package：跨请求字节一致，摘要仍对得上
    again = client.get("/api/v1/listener/package")
    assert hashlib.sha256(again.content).hexdigest() == data["sha256"]


def test_skill_manifest_matches_skill_zip_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "public_base_url", DOMAIN)
    client = TestClient(app)

    manifest = client.get("/api/v1/skill/manifest")
    assert manifest.status_code == 200
    # /skill/manifest 返回裸对象（不是 api_ok envelope），沿用既有契约
    data = manifest.json()
    blob = client.get("/api/v1/skill.zip").content
    assert data["zip_sha256"] == hashlib.sha256(blob).hexdigest()
    assert data["size"] == len(blob)


# -- install.sh：sha256 校验（真跑 shell） --------------------------------------


def _sh_function(script: str, name: str) -> str:
    match = re.search(rf"^{re.escape(name)}\(\) \{{\n.*?^\}}$", script, re.MULTILINE | re.DOTALL)
    return match.group(0) if match else ""


def _zip_with_comment(content: str = "ok") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("hello.txt", content)
        zf.comment = b"AAAA"
    return buf.getvalue()


def _flip_one_comment_byte(blob: bytes) -> bytes:
    tampered = bytearray(blob)
    tampered[-1] = ord("B")
    assert bytes(tampered) != blob
    return bytes(tampered)


def _manifest_body(
    zip_bytes: bytes,
    *,
    version: str = "9.9.9",
    sha: str | None = None,
    size: int | None = None,
) -> str:
    return json.dumps(
        {
            "code": 0,
            "message": "ok",
            "data": {
                "version": version,
                "sha256": sha if sha is not None else hashlib.sha256(zip_bytes).hexdigest(),
                "size": size if size is not None else len(zip_bytes),
            },
        }
    )


def _base_env() -> dict[str, str]:
    """子进程只继承运行必需环境，不带入 ARENA_* 或用户本机 pytest 配置。"""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("ARENA_")}
    if os.name == "nt":
        env = {k.upper(): v for k, v in env.items()}
    return env


def _host_path() -> str:
    return next((v for k, v in os.environ.items() if k.upper() == "PATH"), "")


def _sh_path(value: Path | str) -> str:
    """把路径转成 Git Bash 可安全使用的形式；反斜杠会让 GNU sha256sum 给摘要加转义前缀。"""
    text = str(value)
    if os.name != "nt":
        return text
    cygpath = shutil.which("cygpath")
    if cygpath:
        try:
            converted = subprocess.run(
                [cygpath, "-u", text],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            if converted:
                return converted
        except (OSError, subprocess.CalledProcessError):
            pass
    return Path(text).as_posix()


def _sh_env(
    tmp_path: Path,
    *,
    path_prefix: Path | None = None,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    env = _base_env()
    home = tmp_path / "sh-home"
    temp = tmp_path / "sh-tmp"
    for directory in (home, temp):
        directory.mkdir(parents=True, exist_ok=True)
    env.update(
        {
            "HOME": _sh_path(home),
            "USERPROFILE": _sh_path(home),
            "TMP": _sh_path(temp),
            "TEMP": _sh_path(temp),
            "TMPDIR": _sh_path(temp),
            "XDG_CONFIG_HOME": _sh_path(home / ".config"),
            "LC_ALL": "C",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    if os.name == "nt":
        # Git Bash 会把传给原生 Python 的参数里的 `\x` 当路径改写；关掉这项转换，
        # 让 SH 模板按 POSIX 语义拿到原始入参（仅测试子进程，不改全局环境）。
        env["MSYS2_ARG_CONV_EXCL"] = "*"
    prefix = _sh_path(path_prefix) if path_prefix is not None else ""
    host = _host_path()
    env["PATH"] = f"{prefix}:{host}" if prefix else host
    if extra:
        env.update(extra)
    return env


def _write_python_shim(bin_dir: Path) -> None:
    """避免 `command -v python3` 在本机 WindowsApps 假别名上静默失败。"""
    bin_dir.mkdir(parents=True, exist_ok=True)
    shim = bin_dir / "python3"
    shim.write_text('#!/bin/sh\nexec "$TEST_PYTHON" "$@"\n', encoding="utf-8", newline="\n")
    shim.chmod(0o755)


def _run_install_package(
    tmp_path: Path,
    *,
    package_bytes: bytes,
    manifest_text: str | None = None,
    manifest_rc: int = 0,
    version: str = "9.9.9",
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    """抽真实 SH 模板里的 install_package 及其校验函数，用 stub curl 真跑一遍。"""
    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("本机没有 sh")
    script = render_install_sh(DOMAIN)
    funcs = "\n\n".join(
        piece
        for piece in (
            _sh_function(script, "validate_version"),
            _sh_function(script, "sha256_file"),
            _sh_function(script, "fetch_package_manifest"),
            _sh_function(script, "verify_package_size"),
            _sh_function(script, "verify_package_sha256"),
            _sh_function(script, "install_package"),
        )
        if piece
    )
    assert "install_package()" in funcs

    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    _write_python_shim(stub_dir)
    curl = stub_dir / "curl"
    curl.write_text(
        "#!/bin/sh\n"
        'prev=""; out=""; url=""\n'
        'for arg in "$@"; do\n'
        '  if [ "$prev" = "-o" ]; then out="$arg"; fi\n'
        '  case "$arg" in http://*|https://*) url="$arg" ;; esac\n'
        '  prev="$arg"\n'
        "done\n"
        'case "$url" in\n'
        '  */api/v1/listener/package/manifest)\n'
        '    if [ "${STUB_MANIFEST_RC:-0}" != "0" ]; then echo "curl: (22) not found" >&2; exit "${STUB_MANIFEST_RC}"; fi\n'
        '    cat "$STUB_MANIFEST_FILE" ;;\n'
        '  */api/v1/listener/package)\n'
        '    cp "$STUB_PACKAGE_FILE" "$out" ;;\n'
        '  *) echo "unexpected url: $url" >&2; exit 2 ;;\n'
        "esac\n",
        encoding="utf-8",
        newline="\n",
    )
    curl.chmod(0o755)

    package_file = tmp_path / "package.zip"
    package_file.write_bytes(package_bytes)
    manifest_file = tmp_path / "manifest.json"
    manifest_file.write_text(manifest_text or "", encoding="utf-8")

    root = tmp_path / "root"
    # 不预先创建 ROOT / PKG_ROOT：真机全新安装时两者都不存在，install_package
    # 必须在下载前自己建目录（2026-12-15 P1：curl -o "$ROOT/pkg.zip" 先于 mkdir → rc=23）。
    code = (
        "set -eu\n"
        'say() { printf \'%s\\n\' "$*"; }\n'
        f"{funcs}\n"
        'PYTHON="$TEST_PYTHON"\n'
        'BASE_URL="$TEST_BASE_URL"\n'
        'ROOT="$TEST_ROOT"\n'
        'PKG_ROOT="$ROOT/pkg"\n'
        'install_package "$TEST_VERSION"\n'
        'printf "DONE\\n"\n'
    )
    env = _sh_env(
        tmp_path,
        path_prefix=stub_dir,
        extra={
            "TEST_PYTHON": sys.executable,
            "TEST_BASE_URL": DOMAIN,
            "TEST_ROOT": _sh_path(root),
            "TEST_VERSION": version,
            "STUB_PACKAGE_FILE": _sh_path(package_file),
            "STUB_MANIFEST_FILE": _sh_path(manifest_file),
            "STUB_MANIFEST_RC": str(manifest_rc),
        },
    )
    result = subprocess.run(
        [sh, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return result, root / "pkg" / version, root


def _combined(result: subprocess.CompletedProcess[str]) -> str:
    return result.stdout + result.stderr


def test_sh_install_package_verifies_and_extracts(tmp_path: Path) -> None:
    blob = _zip_with_comment()
    result, target, _root = _run_install_package(
        tmp_path, package_bytes=blob, manifest_text=_manifest_body(blob)
    )
    assert result.returncode == 0, _combined(result)
    assert (target / "hello.txt").read_text(encoding="utf-8") == "ok"
    assert (tmp_path / "root" / "current.txt").read_text(encoding="utf-8") == "9.9.9"


def test_sh_install_package_creates_missing_root(tmp_path: Path) -> None:
    """全新机器上 ROOT 不存在：必须先 mkdir 再 curl -o，否则 rc=23 直接中断安装。"""
    blob = _zip_with_comment()
    root = tmp_path / "root"
    assert not root.exists()
    result, target, _ = _run_install_package(
        tmp_path, package_bytes=blob, manifest_text=_manifest_body(blob)
    )
    assert result.returncode == 0, _combined(result)
    assert "DONE" in result.stdout
    assert root.is_dir()
    assert (root / "current.txt").read_text(encoding="utf-8") == "9.9.9"
    assert (target / "hello.txt").read_text(encoding="utf-8") == "ok"


def test_sh_install_package_fresh_root_failure_leaves_no_partial_install(tmp_path: Path) -> None:
    """全新 ROOT + 校验失败：不留下 pkg.zip / 版本目录 / current.txt。"""
    original = _zip_with_comment()
    tampered = _flip_one_comment_byte(original)
    result, target, root = _run_install_package(
        tmp_path, package_bytes=tampered, manifest_text=_manifest_body(original)
    )
    assert result.returncode != 0, _combined(result)
    assert "校验和不匹配" in _combined(result)
    assert not (root / "pkg.zip").exists()
    assert not (root / "current.txt").exists()
    assert not target.exists()


def test_sh_install_package_rejects_one_byte_tampered_package(tmp_path: Path) -> None:
    original = _zip_with_comment()
    tampered = _flip_one_comment_byte(original)
    result, target, _root = _run_install_package(
        tmp_path, package_bytes=tampered, manifest_text=_manifest_body(original)
    )
    assert result.returncode != 0, _combined(result)
    assert "校验和不匹配" in _combined(result)
    assert not target.exists() or not (target / "hello.txt").exists()
    assert not (tmp_path / "root" / "current.txt").exists()


def test_sh_install_package_fails_closed_when_manifest_missing(tmp_path: Path) -> None:
    blob = _zip_with_comment()
    result, target, _root = _run_install_package(
        tmp_path, package_bytes=blob, manifest_rc=22
    )
    assert result.returncode != 0, _combined(result)
    assert "校验和" in _combined(result)
    assert not target.exists() or not (target / "hello.txt").exists()


@pytest.mark.parametrize(
    "manifest_text",
    [
        "{not json",
        json.dumps({"code": 0, "message": "ok", "data": {"sha256": "abc", "size": 1}}),
        json.dumps({"code": 0, "message": "ok", "data": None}),
    ],
)
def test_sh_install_package_fails_closed_on_bad_manifest(
    tmp_path: Path, manifest_text: str
) -> None:
    blob = _zip_with_comment()
    result, target, _root = _run_install_package(
        tmp_path, package_bytes=blob, manifest_text=manifest_text
    )
    assert result.returncode != 0, _combined(result)
    assert "校验和" in _combined(result)
    assert not target.exists() or not (target / "hello.txt").exists()


def test_sh_install_package_rejects_size_mismatch(tmp_path: Path) -> None:
    """清单 size 与下载字节数不一致：可能是截断/替换，必须在解压前拒绝。"""
    blob = _zip_with_comment()
    result, target, _root = _run_install_package(
        tmp_path,
        package_bytes=blob,
        manifest_text=_manifest_body(blob, size=len(blob) + 1),
    )
    assert result.returncode != 0, _combined(result)
    assert "大小" in _combined(result)
    assert not target.exists()


@pytest.mark.parametrize(
    "version",
    [
        "",
        "../escape",
        "9.9.9/../../escape",
        "9.9.9;touch /tmp/pwned",
        "9.9.9\nrm -rf /",
        "9.9.9.9",
        "v9.9.9",
        "9.9.9" + "9" * 30,
    ],
)
def test_sh_install_package_rejects_unsafe_version_before_paths(
    tmp_path: Path, version: str
) -> None:
    """版本号来自服务端响应：非法值绝不能进入 `rm -rf "$PKG_ROOT/$version"` 的路径。"""
    blob = _zip_with_comment()
    result, _target, root = _run_install_package(
        tmp_path,
        package_bytes=blob,
        manifest_text=_manifest_body(blob),
        version=version,
    )
    assert result.returncode != 0, _combined(result)
    assert "版本号" in _combined(result)
    assert (root / "current.txt").exists() is False
    assert not list(root.glob("escape*"))
    assert not (tmp_path / "escape").exists()
    assert not (root / "pkg.zip").exists()


def test_sh_install_package_uses_manifest_version_not_caller_value(tmp_path: Path) -> None:
    """目标版本与清单版本必须一致，不能拿调用方给的字符串去覆盖清单。"""
    blob = _zip_with_comment()
    result, _target, root = _run_install_package(
        tmp_path,
        package_bytes=blob,
        manifest_text=_manifest_body(blob, version="9.9.8"),
        version="9.9.9",
    )
    assert result.returncode != 0, _combined(result)
    assert "版本" in _combined(result)
    assert not (root / "current.txt").exists()


def _run_validate_base_url(tmp_path: Path, url: str, *, require_https: bool = False):
    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("本机没有 sh")
    func = _sh_function(render_install_sh(DOMAIN), "validate_base_url")
    assert func, "install.sh 里缺少 validate_base_url()"
    code = (
        "set -eu\n"
        f"{func}\n"
        'PYTHON="$TEST_PYTHON"\n'
        'BASE_URL="$TEST_BASE_URL"\n'
        f"REQUIRE_HTTPS={'1' if require_https else '0'}\n"
        'BASE_URL="$(validate_base_url "$BASE_URL")"\n'
        'printf "%s" "$BASE_URL"\n'
    )
    env = _sh_env(
        tmp_path,
        extra={"TEST_PYTHON": sys.executable, "TEST_BASE_URL": url},
    )
    return subprocess.run(
        [sh, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://arena.example.com", "https://arena.example.com"),
        ("https://arena.example.com/", "https://arena.example.com"),
        ("http://127.0.0.1:8700", "http://127.0.0.1:8700"),
        ("https://arena.example.com/base/", "https://arena.example.com/base"),
        ("http://[::1]:8700", "http://[::1]:8700"),
        # scheme 大小写不能绕过 --require-https：输出统一成小写
        ("HTTP://arena.example.com", "http://arena.example.com"),
        ("HTTPS://Arena.Example.com/", "https://Arena.Example.com"),
    ],
)
def test_sh_validate_base_url_accepts_valid_urls(
    tmp_path: Path, url: str, expected: str
) -> None:
    result = _run_validate_base_url(tmp_path, url)
    assert result.returncode == 0, result.stderr
    assert result.stdout == expected


@pytest.mark.parametrize(
    "url",
    [
        "",
        "arena.example.com",
        "ftp://arena.example.com",
        "http://",
        "http://user:pass@arena.example.com",
        "http://arena.example.com@evil.example.com",
        "http://exa mple.com",
        "http://arena.example.com/../x",
        "http://arena.example.com/a?x=1",
        "http://arena.example.com/a#frag",
        'http://arena.example.com/"x',
        "http://arena.example.com/\\x",
        "javascript:alert(1)",
    ],
)
def test_sh_validate_base_url_rejects_invalid_urls(tmp_path: Path, url: str) -> None:
    result = _run_validate_base_url(tmp_path, url)
    assert result.returncode == 2, f"{url!r}: {result.stdout}{result.stderr}"
    assert "base-url" in result.stderr.lower()


def test_sh_require_https_rejects_plain_http(tmp_path: Path) -> None:
    result = _run_validate_base_url(
        tmp_path, "http://127.0.0.1:8700", require_https=True
    )
    assert result.returncode == 2
    assert "https" in result.stderr.lower()

    # 大写 scheme 不能绕过：HTTP:// 与 http:// 同一条判断
    upper = _run_validate_base_url(
        tmp_path, "HTTP://arena.example.com", require_https=True
    )
    assert upper.returncode == 2, upper.stderr
    assert "https" in upper.stderr.lower()

    # 前导/尾随空白同样不能绕过
    spaced = _run_validate_base_url(
        tmp_path, " http://arena.example.com", require_https=True
    )
    assert spaced.returncode == 2, spaced.stderr

    ok = _run_validate_base_url(
        tmp_path, "https://arena.example.com", require_https=True
    )
    assert ok.returncode == 0
    upper_ok = _run_validate_base_url(
        tmp_path, "HTTPS://arena.example.com", require_https=True
    )
    assert upper_ok.returncode == 0
    assert upper_ok.stdout == "https://arena.example.com"


def test_sh_plain_http_warns_and_rejects_bad_base_url_before_network(tmp_path: Path) -> None:
    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("本机没有 sh")
    script = render_install_sh(DOMAIN)
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    _write_python_shim(stub_dir)
    marker = tmp_path / "curl-called"
    curl = stub_dir / "curl"
    curl.write_text(
        f'#!/bin/sh\ntouch "{_sh_path(marker)}"\nexit 22\n',
        encoding="utf-8",
        newline="\n",
    )
    curl.chmod(0o755)
    env = _sh_env(tmp_path, path_prefix=stub_dir, extra={"TEST_PYTHON": sys.executable})

    bad = subprocess.run(
        [
            sh,
            "-s",
            "--",
            "--action",
            "pair",
            "--pair-code",
            "pair_abc",
            "--base-url",
            "http://user@evil.example.com",
        ],
        input=script,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert bad.returncode == 2, bad.stderr
    assert "base-url" in bad.stderr.lower()
    assert not marker.exists(), "非法 --base-url 必须在发任何网络请求之前拒绝"

    require_https = subprocess.run(
        [
            sh,
            "-s",
            "--",
            "--action",
            "pair",
            "--pair-code",
            "pair_abc",
            "--require-https",
            "--base-url",
            "http://127.0.0.1:1",
        ],
        input=script,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert require_https.returncode == 2
    assert "https" in require_https.stderr.lower()
    assert not marker.exists()

    http_warn = subprocess.run(
        [
            sh,
            "-s",
            "--",
            "--action",
            "pair",
            "--pair-code",
            "pair_abc",
            "--base-url",
            "http://127.0.0.1:1",
        ],
        input=script,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    combined = (http_warn.stdout + http_warn.stderr).lower()
    assert "https" in combined and "警告" in combined, combined


# -- install.ps1：静态契约 + 有 PowerShell 时的真跑 ------------------------------


def _powershell_exe() -> str | None:
    for exe in ("powershell", "pwsh"):
        found = shutil.which(exe)
        if found:
            return found
    return None


def test_install_ps1_has_integrity_checks_and_base_url_validation() -> None:
    script = render_install_ps1(DOMAIN)
    assert "/api/v1/listener/package/manifest" in script
    assert "Get-FileHash" in script
    assert "校验和不匹配" in script
    assert "function Get-ManifestSha256" in script
    assert "function Get-ManifestSize" in script
    assert "function Read-ManifestData" in script
    assert "function Assert-Version" in script
    assert "function Assert-PackageSize" in script
    assert "function Assert-PackageSha256" in script
    assert "function Assert-BaseUrl" in script
    assert "[switch]$RequireHttps" in script
    # 校验必须发生在解压之前
    install_package = script[script.index("function Install-Package") :]
    install_package = install_package.split("\n}", 1)[0]
    assert install_package.index("/api/v1/listener/package/manifest") < install_package.index(
        "Expand-Archive"
    )
    assert install_package.index("Assert-PackageSha256") < install_package.index("Expand-Archive")
    assert install_package.index("Assert-Version") < install_package.index("Join-Path")
    assert install_package.index("Assert-PackageSize") < install_package.index("Expand-Archive")


def _ps_functions(script: str) -> dict[str, str]:
    """按顶层 `function` 声明切出全部生产函数，连同其依赖一次注入测试进程。"""
    starts = list(re.finditer(r"(?m)^function\s+([A-Za-z0-9_-]+)\b", script))
    functions: dict[str, str] = {}
    for index, match in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(script)
        chunk = script[match.start() : end]
        close = chunk.find("\n}")
        if close != -1:
            chunk = chunk[: close + 2]
        functions[match.group(1)] = chunk
    return functions


def _ps_function(script: str, name: str) -> str:
    functions = _ps_functions(script)
    assert name in functions, f"install.ps1 缺少 function {name}"
    return functions[name]


def _ps_all_functions(script: str) -> str:
    functions = _ps_functions(script)
    assert "Wait-Online" in functions or "Invoke-Install" in functions
    return "\n\n".join(functions.values())


def _ps_env(tmp_path: Path, *, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = _base_env()
    home = tmp_path / "ps-home"
    local = home / "AppData" / "Local"
    roaming = home / "AppData" / "Roaming"
    temp = home / "tmp"
    for directory in (home, local, roaming, temp):
        directory.mkdir(parents=True, exist_ok=True)
    env.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "APPDATA": str(roaming),
            "LOCALAPPDATA": str(local),
            "TEMP": str(temp),
            "TMP": str(temp),
            "TEST_TMPDIR": str(tmp_path),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    if extra:
        env.update(extra)
    return env


def _run_ps(
    tmp_path: Path,
    body: str,
    *,
    env: dict[str, str] | None = None,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    ps = _powershell_exe()
    if ps is None:
        pytest.skip("本机没有 PowerShell")
    runner = tmp_path / "run.ps1"
    preamble = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
        "$OutputEncoding = [System.Text.Encoding]::UTF8\n"
    )
    runner.write_text(preamble + body, encoding="utf-8-sig")
    return subprocess.run(
        [ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(runner)],
        env=_ps_env(tmp_path, extra=env),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=timeout,
    )


class _FakeStatusServer:
    """本地假服务：按序返回 `/api/v1/listener/status`，并记录 `/__event/*` 调用顺序。"""

    def __init__(
        self,
        responses: list[tuple[int, str]],
        *,
        agent_id: str = AGENT_ID,
        me_status: int = 200,
        me_agent_id: str | None = None,
    ):
        assert responses
        self.responses = list(responses)
        self.agent_id = agent_id
        self.me_status = me_status
        self.me_agent_id = me_agent_id if me_agent_id is not None else agent_id
        self.requests: list[dict[str, str | None]] = []
        self._status_index = 0
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                with outer._lock:
                    path = self.path
                    outer.requests.append(
                        {"path": path, "authorization": self.headers.get("Authorization")}
                    )
                    if path.startswith("/api/v1/listener/status"):
                        index = outer._status_index
                        outer._status_index += 1
                        status, body = outer.responses[min(index, len(outer.responses) - 1)]
                    elif path.startswith("/api/v1/agent/me"):
                        status = outer.me_status
                        body = json.dumps(
                            {
                                "code": 0,
                                "message": "ok",
                                "data": {"agent_id": outer.me_agent_id},
                            }
                        )
                    elif path.startswith("/__event/"):
                        status, body = 200, '{"ok":true}'
                    else:
                        status, body = 404, '{"detail":"not found"}'
                payload = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    @property
    def paths(self) -> list[str]:
        return [str(request["path"]) for request in self.requests]

    def event_names(self) -> list[str]:
        prefix = "/__event/"
        return [path[len(prefix) :] for path in self.paths if path.startswith(prefix)]

    def status_requests(self) -> list[dict[str, str | None]]:
        return [
            request
            for request in self.requests
            if str(request["path"]).startswith("/api/v1/listener/status")
        ]

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


_MISSING = object()


def _status_json(
    *,
    agent_id: str = AGENT_ID,
    version: str = "9.9.9",
    last_seen: object = "2026-12-10T00:00:00+08:00",
    online: bool = True,
) -> str:
    data: dict[str, object] = {
        "online": online,
        "agent_id": agent_id,
        "listener_version": version,
    }
    if last_seen is not _MISSING:
        data["last_seen_at"] = last_seen
    return json.dumps({"code": 0, "message": "ok", "data": data}, ensure_ascii=False)


def test_ps1_assert_base_url_accepts_and_rejects(tmp_path: Path) -> None:
    script = render_install_ps1(DOMAIN)
    func = _ps_all_functions(script)
    body = "\n".join(
        [
            func,
            "$ok = Assert-BaseUrl 'https://arena.example.com/'",
            "if ($ok -ne 'https://arena.example.com') { Write-Output \"FAIL:$ok\"; exit 1 }",
            (
                "$bad = @('ftp://x', 'arena.example.com', 'http://user@evil.example.com', "
                "'http://exa mple.com', 'http://arena.example.com/../x', 'http://x/\"y')"
            ),
            "foreach ($u in $bad) {",
            "  $threw = $false",
            "  try { Assert-BaseUrl $u | Out-Null } catch { $threw = $true }",
            "  if (-not $threw) { Write-Output \"FAIL:accepted:$u\"; exit 1 }",
            "}",
            "$threw = $false",
            "try { Assert-BaseUrl 'http://arena.example.com' -RequireHttps | Out-Null } catch { $threw = $true }",
            "if (-not $threw) { Write-Output 'FAIL:plain-http-allowed'; exit 1 }",
            # 大写 scheme 不能绕过 -RequireHttps；输出必须归一为小写
            "$threw = $false",
            "try { Assert-BaseUrl 'HTTP://arena.example.com' -RequireHttps | Out-Null } catch { $threw = $true }",
            "if (-not $threw) { Write-Output 'FAIL:uppercase-http-allowed'; exit 1 }",
            "$upper = Assert-BaseUrl 'HTTPS://arena.example.com' -RequireHttps",
            "if ($upper -ne 'https://arena.example.com') { Write-Output \"FAIL:uppercase-normalize=$upper\"; exit 1 }",
            "Write-Output 'OK'",
        ]
    )
    result = _run_ps(tmp_path, body)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "OK" in result.stdout


def test_ps1_manifest_and_package_sha_checks(tmp_path: Path) -> None:
    script = render_install_ps1(DOMAIN)
    sha = "a" * 64
    body = "\n".join(
        [
            _ps_all_functions(script),
            (
                "$manifest = ('{\"code\":0,\"message\":\"ok\",\"data\":{\"version\":\"9.9.9\","
                f"\"sha256\":\"{sha}\",\"size\":10}}}}') | ConvertFrom-Json"
            ),
            "$got = Get-ManifestSha256 $manifest '9.9.9'",
            "if ($got -ne '" + sha + "') { Write-Output \"FAIL:sha=$got\"; exit 1 }",
            "$gotSize = Get-ManifestSize $manifest '9.9.9'",
            "if ($gotSize -ne 10) { Write-Output \"FAIL:size=$gotSize\"; exit 1 }",
            "$badSize = '{\"code\":0,\"data\":{\"version\":\"9.9.9\",\"sha256\":\""
            + sha
            + "\",\"size\":0}}' | ConvertFrom-Json",
            "try { Get-ManifestSize $badSize '9.9.9' | Out-Null; Write-Output 'FAIL:bad-size-accepted'; exit 1 } catch {}",
            "$badManifest = '{\"code\":0,\"data\":{\"version\":\"9.9.9\",\"sha256\":\"abc\",\"size\":10}}' | ConvertFrom-Json",
            "try { Get-ManifestSha256 $badManifest '9.9.9' | Out-Null; Write-Output 'FAIL:bad-manifest-accepted'; exit 1 } catch {}",
            "$missing = '{\"code\":0,\"data\":{}}' | ConvertFrom-Json",
            "try { Get-ManifestSha256 $missing '9.9.9' | Out-Null; Write-Output 'FAIL:missing-accepted'; exit 1 } catch {}",
            "$path = Join-Path $env:TEST_TMPDIR 'pkg.zip'",
            "[System.IO.File]::WriteAllText($path, 'payload')",
            "$hash = (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLower()",
            "Assert-PackageSha256 $path $hash",
            "[System.IO.File]::AppendAllText($path, 'x')",
            "try { Assert-PackageSha256 $path $hash; Write-Output 'FAIL:tampered-accepted'; exit 1 } catch {",
            "  if ($_.Exception.Message -notlike '*校验和不匹配*') { Write-Output \"FAIL:msg=$($_.Exception.Message)\"; exit 1 }",
            "}",
            "Write-Output 'OK'",
        ]
    )
    result = _run_ps(tmp_path, body)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "OK" in result.stdout


def test_ps1_assert_version_rejects_path_injection(tmp_path: Path) -> None:
    script = render_install_ps1(DOMAIN)
    func = _ps_all_functions(script)
    bad = [
        "",
        "../escape",
        "9.9.9/../../escape",
        "9.9.9;Write-Host pwned",
        "9.9.9\nRemove-Item C:\\",
        "v9.9.9",
        "9.9.9.9",
        "9.9.9" + "9" * 30,
    ]
    quoted = ", ".join("'" + value.replace("'", "''") + "'" for value in bad)
    body = "\n".join(
        [
            func,
            f"$bad = @({quoted})",
            "foreach ($v in $bad) {",
            "  $threw = $false",
            "  try { Assert-Version $v | Out-Null } catch { $threw = $true }",
            "  if (-not $threw) { Write-Output \"FAIL:accepted:$v\"; exit 1 }",
            "}",
            "$ok = Assert-Version '9.9.9'",
            "if ($ok -ne '9.9.9') { Write-Output \"FAIL:ok=$ok\"; exit 1 }",
            "Write-Output 'OK'",
        ]
    )
    result = _run_ps(tmp_path, body)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "OK" in result.stdout


# -- Windows 安装器在线判定：停止旧实例后的心跳水位 -----------------------------


def _ps_fake_clock_lines() -> list[str]:
    return [
        "function Get-Date { return $script:Now }",
        "function Start-Sleep { param([int]$Seconds = 0) $script:Now = $script:Now.AddSeconds($Seconds) }",
        "$baseTime = [DateTime]::Parse('2026-12-10T12:00:00', [Globalization.CultureInfo]::InvariantCulture)",
    ]


def _wait_online_ps(
    tmp_path: Path,
    server: _FakeStatusServer,
    *,
    after: str = "",
    expect: str = "9.9.9",
    seconds: int = 7,
) -> subprocess.CompletedProcess[str]:
    script = render_install_ps1(DOMAIN)
    escaped_after = after.replace("'", "''")
    escaped_expect = expect.replace("'", "''")
    body = "\n".join(
        [
            _ps_all_functions(script),
            "$script:BaseUrl = $env:TEST_BASE_URL",
            "$script:ApiKey = 'test-api-key'",
            "$script:AgentId = $env:TEST_AGENT_ID",
            "$script:LogFile = Join-Path $env:TEST_TMPDIR 'listener.log'",
            *_ps_fake_clock_lines(),
            "$script:Now = $baseTime",
            "$caseStart = $script:Now",
            "try {",
            f"  $r = Wait-Online -Seconds {seconds} -Expect '{escaped_expect}' -After '{escaped_after}'",
            "  if ($null -eq $r) { $res = 'NULL' } else { $res = ('OK|' + $r.listener_version + '|' + $r.last_seen_at) }",
            "  Write-Output ('RESULT=' + $res)",
            "} catch {",
            "  Write-Output ('EXCEPTION=' + $_.Exception.Message)",
            "  exit 1",
            "}",
            "Write-Output ('ELAPSED=' + ($script:Now - $caseStart).TotalSeconds)",
        ]
    )
    return _run_ps(
        tmp_path,
        body,
        env={
            "TEST_BASE_URL": server.base_url,
            "TEST_AGENT_ID": AGENT_ID,
            "TEST_EXPECT": expect,
            "TEST_AFTER": after,
            "TEST_SECONDS": str(seconds),
        },
    )


def _parse_wait_result(stdout: str) -> tuple[str, float]:
    result = None
    elapsed = None
    for line in stdout.splitlines():
        if line.startswith("RESULT="):
            result = line[len("RESULT=") :]
        elif line.startswith("ELAPSED="):
            elapsed = float(line[len("ELAPSED=") :])
    assert result is not None, stdout
    assert elapsed is not None, stdout
    return result, elapsed


def _run_wait_online_reject_matrix(
    tmp_path: Path,
    server: _FakeStatusServer,
    cases: list[dict[str, object]],
) -> tuple[list[tuple[str, float]], subprocess.CompletedProcess[str]]:
    script = render_install_ps1(DOMAIN)
    lines = [
        _ps_all_functions(script),
        "$script:BaseUrl = $env:TEST_BASE_URL",
        "$script:ApiKey = 'test-api-key'",
        "$script:AgentId = $env:TEST_AGENT_ID",
        "$script:LogFile = Join-Path $env:TEST_TMPDIR 'listener.log'",
        *_ps_fake_clock_lines(),
    ]
    for index, case in enumerate(cases):
        after = str(case["after"]).replace("'", "''")
        expect = str(case.get("expect", "9.9.9")).replace("'", "''")
        seconds = int(case.get("seconds", 7))
        lines += [
            "$script:Now = $baseTime",
            "$caseStart = $script:Now",
            "try {",
            f"  $r = Wait-Online -Seconds {seconds} -Expect '{expect}' -After '{after}'",
            "  if ($null -eq $r) { $res = 'NULL' } else { $res = ('OK|' + $r.listener_version + '|' + $r.last_seen_at) }",
            "} catch {",
            "  $res = 'EXC:' + $_.Exception.Message",
            "}",
            f"Write-Output ('CASE:{index}|RESULT=' + $res + '|ELAPSED=' + ($script:Now - $caseStart).TotalSeconds)",
        ]
    result = _run_ps(
        tmp_path,
        "\n".join(lines),
        env={
            "TEST_BASE_URL": server.base_url,
            "TEST_AGENT_ID": AGENT_ID,
        },
    )
    parsed: dict[int, tuple[str, float]] = {}
    for line in result.stdout.splitlines():
        if not line.startswith("CASE:"):
            continue
        head, elapsed_text = line.rsplit("|ELAPSED=", 1)
        index_text, result_text = head.split("|RESULT=", 1)
        parsed[int(index_text[len("CASE:") :])] = (result_text, float(elapsed_text))
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(parsed) == len(cases), result.stdout + result.stderr
    return [parsed[i] for i in range(len(cases))], result


@pytest.mark.parametrize(
    ("baseline", "candidate"),
    [
        # 旧心跳、相等（同偏移）、相等（不同偏移但同一瞬间）
        ("2026-12-10T00:00:00+08:00", "2026-12-09T23:59:59+08:00"),
        ("2026-12-10T00:00:00+08:00", "2026-12-10T00:00:00+08:00"),
        ("2026-12-10T00:00:00+08:00", "2026-12-09T16:00:00Z"),
        ("2026-12-10T00:00:00+08:00", "2026-12-09T16:00:00+00:00"),
        # 字符串字典序更大，但按时间偏移换算其实更旧：不能拿字符串比较
        ("2026-12-09T16:00:30Z", "2026-12-10T00:00:00+08:00"),
        # naive 时间按 UTC 归一，与 POSIX json_heartbeat_after 一致
        ("2026-12-10T00:00:00+08:00", "2026-12-09T16:00:00"),
    ],
)
def test_ps1_wait_online_rejects_old_and_equal_same_version_heartbeats(
    tmp_path: Path, baseline: str, candidate: str
) -> None:
    responses = [(200, _status_json(last_seen=candidate))] * 3
    with _FakeStatusServer(responses) as server:
        result = _wait_online_ps(tmp_path, server, after=baseline)
        assert result.returncode == 0, result.stdout + result.stderr
        parsed, elapsed = _parse_wait_result(result.stdout)
        assert parsed == "NULL", result.stdout
        assert elapsed >= 7
        assert len(server.status_requests()) == 3
        assert all(
            request["authorization"] == "Bearer test-api-key"
            for request in server.status_requests()
        )


@pytest.mark.parametrize(
    ("baseline", "candidate"),
    [
        ("2026-12-10T00:00:00+08:00", "2026-12-10T00:00:01+08:00"),
        # 字典序更小，但 UTC 瞬间更新
        ("2026-12-10T00:00:00+08:00", "2026-12-09T16:00:01Z"),
        ("2026-12-09T16:00:00Z", "2026-12-10T00:00:01+08:00"),
        ("2026-12-10T00:00:00+08:00", "2026-12-09T16:00:01"),
    ],
)
def test_ps1_wait_online_accepts_newer_heartbeat_across_utc_offsets(
    tmp_path: Path, baseline: str, candidate: str
) -> None:
    with _FakeStatusServer([(200, _status_json(last_seen=candidate))]) as server:
        result = _wait_online_ps(tmp_path, server, after=baseline)
        assert result.returncode == 0, result.stdout + result.stderr
        parsed, elapsed = _parse_wait_result(result.stdout)
        assert parsed == f"OK|9.9.9|{candidate}", result.stdout
        assert elapsed == 0
        assert len(server.status_requests()) == 1


def test_ps1_wait_online_accepts_first_valid_heartbeat_after_old_poll(tmp_path: Path) -> None:
    baseline = "2026-12-10T00:00:00+08:00"
    newer = "2026-12-10T00:00:02+08:00"
    responses = [
        (200, _status_json(last_seen=baseline)),
        (200, _status_json(last_seen=newer)),
    ]
    with _FakeStatusServer(responses) as server:
        result = _wait_online_ps(tmp_path, server, after=baseline)
        assert result.returncode == 0, result.stdout + result.stderr
        parsed, elapsed = _parse_wait_result(result.stdout)
        assert parsed == f"OK|9.9.9|{newer}", result.stdout
        assert elapsed == 3
        assert len(server.status_requests()) == 2


def test_ps1_wait_online_first_install_empty_baseline_requires_valid_heartbeat(tmp_path: Path) -> None:
    candidate = "2026-12-10T00:00:05+08:00"
    with _FakeStatusServer([(200, _status_json(last_seen=candidate))]) as server:
        result = _wait_online_ps(tmp_path, server, after="")
        assert result.returncode == 0, result.stdout + result.stderr
        parsed, elapsed = _parse_wait_result(result.stdout)
        assert parsed == f"OK|9.9.9|{candidate}", result.stdout
        assert elapsed == 0
        assert len(server.status_requests()) == 1


def test_ps1_wait_online_rejects_bad_status_and_unparseable_or_missing_times(tmp_path: Path) -> None:
    baseline = "2026-12-10T00:00:00+08:00"
    cases: list[dict[str, object]] = [
        {"after": baseline, "response": (200, _status_json(version="9.9.8"))},
        {
            "after": baseline,
            "response": (200, _status_json(agent_id="22222222-2222-2222-2222-222222222222")),
        },
        {"after": baseline, "response": (200, _status_json(online=False))},
        {"after": baseline, "response": (200, _status_json(last_seen=_MISSING))},
        {"after": baseline, "response": (200, _status_json(last_seen=None))},
        {"after": baseline, "response": (200, _status_json(last_seen=""))},
        {"after": baseline, "response": (200, _status_json(last_seen="   "))},
        {"after": baseline, "response": (200, _status_json(last_seen="not-a-time"))},
        {"after": baseline, "response": (200, _status_json(last_seen="2026-13-40T25:61:61+08:00"))},
        {"after": baseline, "response": (500, '{"detail":"boom"}')},
        {"after": baseline, "response": (200, "not-json")},
        # 首装空基线下，缺失 / 非法时间同样不能通过；非空但不可解析的基线也不能通过
        {"after": "", "response": (200, _status_json(last_seen=_MISSING))},
        {"after": "", "response": (200, _status_json(last_seen="bad"))},
        {"after": "not-a-time", "response": (200, _status_json(last_seen="2026-12-11T00:00:00+08:00"))},
        # 空白基线不是「首装无水位」，不能退化成任意合法心跳都通过
        {
            "after": "   ",
            "response": (200, _status_json(last_seen="2026-12-11T00:00:00+08:00")),
        },
    ]
    statuses = ["wrong-version", "wrong-agent", "offline", "missing-last-seen", "null-last-seen"]
    names = statuses + [
        "empty-last-seen",
        "whitespace-last-seen",
        "garbage-last-seen",
        "impossible-date",
        "http-500",
        "invalid-json",
        "first-install-missing-time",
        "first-install-garbage-time",
        "invalid-baseline-string",
        "whitespace-baseline-string",
    ]
    responses: list[tuple[int, str]] = []
    for case in cases:
        responses.extend([case["response"]] * 3)
    with _FakeStatusServer(responses) as server:
        parsed, result = _run_wait_online_reject_matrix(tmp_path, server, cases)
        assert result.returncode == 0, result.stdout + result.stderr
        for name, (value, elapsed) in zip(names, parsed, strict=True):
            assert value == "NULL", f"{name}: {result.stdout}"
            assert elapsed >= 7, f"{name}: {elapsed}"
        assert len(server.status_requests()) == 3 * len(cases)
        assert all(
            request["authorization"] == "Bearer test-api-key"
            for request in server.status_requests()
        )


def _read_baseline_ps(
    tmp_path: Path,
    server: _FakeStatusServer,
    *,
    reinstall: bool,
) -> subprocess.CompletedProcess[str]:
    script = render_install_ps1(DOMAIN)
    body = "\n".join(
        [
            _ps_all_functions(script),
            "$script:BaseUrl = $env:TEST_BASE_URL",
            "$script:ApiKey = 'test-api-key'",
            "$script:AgentId = $env:TEST_AGENT_ID",
            "$script:LogFile = Join-Path $env:TEST_TMPDIR 'listener.log'",
            *_ps_fake_clock_lines(),
            "$script:Now = $baseTime",
            "$caseStart = $script:Now",
            "try {",
            "  $b = Read-BaselineLastSeen ([bool]($env:TEST_REINSTALL -eq '1'))",
            "  Write-Output ('BASELINE=' + [string]$b)",
            "} catch {",
            "  Write-Output ('EXCEPTION=' + $_.Exception.Message)",
            "}",
            "Write-Output ('ELAPSED=' + ($script:Now - $caseStart).TotalSeconds)",
        ]
    )
    return _run_ps(
        tmp_path,
        body,
        env={
            "TEST_BASE_URL": server.base_url,
            "TEST_AGENT_ID": AGENT_ID,
            "TEST_REINSTALL": "1" if reinstall else "0",
        },
    )


def _parse_baseline_result(stdout: str) -> tuple[str, str | None, float]:
    baseline = None
    exception = None
    elapsed = None
    for line in stdout.splitlines():
        if line.startswith("BASELINE="):
            baseline = line[len("BASELINE=") :]
        elif line.startswith("EXCEPTION="):
            exception = line[len("EXCEPTION=") :]
        elif line.startswith("ELAPSED="):
            elapsed = float(line[len("ELAPSED=") :])
    assert elapsed is not None, stdout
    assert baseline is not None or exception is not None, stdout
    return baseline if baseline is not None else "", exception, elapsed


def test_ps1_read_baseline_reinstall_retries_then_returns_watermark(tmp_path: Path) -> None:
    watermark = "2026-12-10T00:00:00+08:00"
    responses = [
        (500, '{"detail":"temporary"}'),
        (500, '{"detail":"temporary"}'),
        (200, _status_json(last_seen=watermark)),
    ]
    with _FakeStatusServer(responses) as server:
        result = _read_baseline_ps(tmp_path, server, reinstall=True)
        assert result.returncode == 0, result.stdout + result.stderr
        baseline, exception, elapsed = _parse_baseline_result(result.stdout)
        assert exception is None, result.stdout
        assert baseline == watermark
        assert elapsed == 4
        assert len(server.status_requests()) == 3


@pytest.mark.parametrize(
    "response",
    [
        (500, '{"detail":"boom"}'),
        (200, "not-json"),
        (200, _status_json(last_seen="not-a-time")),
        (200, _status_json(last_seen="   ")),
        (200, _status_json(last_seen=123)),
        (200, '{"code":0,"message":"ok","data":null}'),
    ],
    ids=[
        "http-500",
        "invalid-json",
        "invalid-watermark",
        "whitespace-watermark",
        "non-string-watermark",
        "null-data",
    ],
)
def test_ps1_read_baseline_reinstall_failure_aborts_without_fallback(
    tmp_path: Path, response: tuple[int, str]
) -> None:
    with _FakeStatusServer([response] * 3) as server:
        result = _read_baseline_ps(tmp_path, server, reinstall=True)
        assert result.returncode == 0, result.stdout + result.stderr
        _baseline, exception, elapsed = _parse_baseline_result(result.stdout)
        assert exception is not None, result.stdout
        assert "心跳水位" in exception and "重跑安装" in exception
        assert elapsed == 4
        assert len(server.status_requests()) == 3


@pytest.mark.parametrize(
    "last_seen",
    [None, _MISSING, ""],
    ids=["null-watermark", "missing-watermark", "empty-watermark"],
)
def test_ps1_read_baseline_accepts_confirmed_no_history(tmp_path: Path, last_seen: object) -> None:
    with _FakeStatusServer([(200, _status_json(last_seen=last_seen))]) as server:
        result = _read_baseline_ps(tmp_path, server, reinstall=True)
        assert result.returncode == 0, result.stdout + result.stderr
        baseline, exception, elapsed = _parse_baseline_result(result.stdout)
        assert exception is None and baseline == ""
        assert elapsed == 0
        assert len(server.status_requests()) == 1


def test_ps1_read_baseline_first_install_failure_aborts_without_fallback(
    tmp_path: Path,
) -> None:
    # 首装不等于服务端没有旧心跳：读水位失败必须 fail closed，不能降级成空水位。
    with _FakeStatusServer([(500, '{"detail":"boom"}')] * 3) as server:
        result = _read_baseline_ps(tmp_path, server, reinstall=False)
        assert result.returncode == 0, result.stdout + result.stderr
        _baseline, exception, elapsed = _parse_baseline_result(result.stdout)
        assert exception is not None, result.stdout
        assert "心跳水位" in exception and "首次安装" in exception
        assert elapsed == 4
        assert len(server.status_requests()) == 3


def _install_ps(
    tmp_path: Path,
    server: _FakeStatusServer,
    *,
    running_initially: bool = False,
    task_registered: bool = False,
    supervisor_running: bool = False,
    stop_listener_error: bool = False,
    version: str = "9.9.9",
) -> subprocess.CompletedProcess[str]:
    script = render_install_ps1(DOMAIN)
    body = "\n".join(
        [
            _ps_all_functions(script),
            "function Record-TestEvent([string]$Name) {",
            "  try { Invoke-RestMethod -Uri \"$BaseUrl/__event/$Name\" -TimeoutSec 5 -ErrorAction Stop | Out-Null } catch {}",
            "}",
            "function Stop-Listener {",
            "  Record-TestEvent 'stop-listener'",
            "  if ($env:TEST_STOP_ERROR -eq '1') { throw '停止旧 Listener 超时（测试）' }",
            "  $script:ListenerRunning = $false",
            "  $script:TaskRegistered = $false",
            "  $script:SupervisorRunning = $false",
            "}",
            "function Find-Python {",
            "  Record-TestEvent 'find-python'",
            "  return $env:TEST_PYTHON",
            "}",
            "function Get-Remote {",
            "  Record-TestEvent 'get-remote'",
            "  return [pscustomobject]@{ data = [pscustomobject]@{ version = $env:TEST_VERSION } }",
            "}",
            "function Install-Package([string]$Version) {",
            "  Record-TestEvent 'install-package'",
            "  $target = Join-Path $PkgRoot $Version",
            "  New-Item -ItemType Directory -Force -Path $target | Out-Null",
            "  return $target",
            "}",
            "function Ensure-Venv([object]$Python, [object]$PackageDir) { Record-TestEvent 'ensure-venv' }",
            "function Assert-PackageImports([object]$PackageDir) { Record-TestEvent 'assert-imports' }",
            "function Write-KeyFile { Record-TestEvent 'write-key' }",
            "function Write-RunScript { Record-TestEvent 'write-run' }",
            "function Write-LauncherScript { Record-TestEvent 'write-launcher' }",
            "function New-ScheduledTaskAction([string]$Execute, [string]$Argument) {",
            "  return [pscustomobject]@{ Execute = $Execute; Argument = $Argument }",
            "}",
            "function New-ScheduledTaskTrigger([switch]$AtLogOn) { return [pscustomobject]@{ AtLogOn = $AtLogOn } }",
            "function New-ScheduledTaskSettingsSet {",
            "  [CmdletBinding()]",
            "  param(",
            "    [switch]$AllowStartIfOnBatteries,",
            "    [switch]$DontStopIfGoingOnBatteries,",
            "    [int]$RestartCount = 0,",
            "    [object]$RestartInterval = $null,",
            "    [object]$ExecutionTimeLimit = $null,",
            "    [switch]$Hidden",
            "  )",
            "  return [pscustomobject]@{ RestartCount = $RestartCount }",
            "}",
            "function Register-ScheduledTask {",
            "  [CmdletBinding()]",
            "  param(",
            "    [string]$TaskName, [object]$Action, [object]$Trigger, [object]$Settings,",
            "    [string]$RunLevel, [switch]$Force",
            "  )",
            "  Record-TestEvent 'register-task'",
            "  return $null",
            "}",
            "function Start-ScheduledTask {",
            "  [CmdletBinding()]",
            "  param([string]$TaskName)",
            "  Record-TestEvent 'start-task'",
            "  $script:ListenerRunning = $true",
            "}",
            "function Get-ListenerProcs([string]$Work) {",
            "  if ($script:ListenerRunning) { return @([pscustomobject]@{ ProcessId = 4242 }) }",
            "  return @()",
            "}",
            "function Get-ScheduledTask {",
            "  [CmdletBinding()]",
            "  param([string]$TaskName)",
            "  if ($script:TaskRegistered) { return [pscustomobject]@{ TaskName = $TaskName } }",
            "  return $null",
            "}",
            "function Get-SupervisorProcs([string]$Run) {",
            "  if ($script:SupervisorRunning) { return @([pscustomobject]@{ ProcessId = 4343 }) }",
            "  return @()",
            "}",
            *_ps_fake_clock_lines(),
            "$script:Now = $baseTime",
            "$script:AgentId = $env:TEST_AGENT_ID",
            "$script:Slug = 'agent-' + $AgentId",
            "$script:Root = Join-Path $env:USERPROFILE (\".arena\\listener\\\" + $Slug)",
            "$script:PkgRoot = Join-Path $Root 'pkg'",
            "$script:Venv = Join-Path $Root 'venv'",
            "$script:VenvPy = Join-Path $Venv 'Scripts\\python.exe'",
            "$script:RunScript = Join-Path $Root 'run.cmd'",
            "$script:Launcher = Join-Path $Root 'launch.vbs'",
            "$script:LogFile = Join-Path $Root 'listener.log'",
            "$script:InstallFile = Join-Path $Root 'install.json'",
            "$script:TaskName = 'ArenaAgentListener-' + $AgentId",
            "$script:WorkRoot = Join-Path $env:USERPROFILE '.arena-runs'",
            "$script:WorkDir = Join-Path $WorkRoot $Slug",
            "$script:KeyFile = Join-Path $WorkDir 'api-key'",
            "$script:BaseUrl = $env:TEST_BASE_URL",
            "$script:ApiKey = 'test-api-key'",
            "$script:Cli = 'claude'",
            "$script:Notes = ''",
            "$script:RunTimeout = 0",
            "$script:ListenerRunning = ($env:TEST_RUNNING -eq '1')",
            "$script:TaskRegistered = ($env:TEST_TASK_REGISTERED -eq '1')",
            "$script:SupervisorRunning = ($env:TEST_SUPERVISOR_RUNNING -eq '1')",
            "try {",
            "  Invoke-Install $false",
            "  Write-Output 'INSTALL=OK'",
            "} catch {",
            "  Write-Output ('INSTALL=ERROR:' + $_.Exception.Message)",
            "}",
        ]
    )
    return _run_ps(
        tmp_path,
        body,
        env={
            "TEST_BASE_URL": server.base_url,
            "TEST_AGENT_ID": AGENT_ID,
            "TEST_PYTHON": sys.executable,
            "TEST_VERSION": version,
            "TEST_RUNNING": "1" if running_initially else "0",
            "TEST_TASK_REGISTERED": "1" if task_registered else "0",
            "TEST_SUPERVISOR_RUNNING": "1" if supervisor_running else "0",
            "TEST_STOP_ERROR": "1" if stop_listener_error else "0",
        },
    )


def _install_result_line(stdout: str) -> str:
    for line in stdout.splitlines():
        if line.startswith("INSTALL="):
            return line[len("INSTALL=") :]
    raise AssertionError(f"安装器 harness 没产出结果：{stdout}")


def _install_json_path(tmp_path: Path) -> Path:
    return (
        tmp_path
        / "ps-home"
        / ".arena"
        / "listener"
        / f"agent-{AGENT_ID}"
        / "install.json"
    )


def test_ps1_invoke_install_reinstall_waits_for_new_heartbeat_after_stopping_old(
    tmp_path: Path,
) -> None:
    install_file = _install_json_path(tmp_path)
    install_file.parent.mkdir(parents=True, exist_ok=True)
    install_file.write_text(
        json.dumps({"version": "9.9.8", "cli": "claude", "run_timeout": 900}),
        encoding="utf-8",
    )
    baseline = "2026-12-10T00:00:00+08:00"
    newer = "2026-12-10T00:00:02+08:00"
    responses = [
        (200, _status_json(last_seen=baseline)),
        (200, _status_json(last_seen=baseline)),
        (200, _status_json(last_seen=newer)),
    ]
    with _FakeStatusServer(responses) as server:
        result = _install_ps(tmp_path, server)
        assert result.returncode == 0, result.stdout + result.stderr
        assert _install_result_line(result.stdout) == "OK", result.stdout + result.stderr
        assert "已连上" in result.stdout
        # listener 2.0（review P2）：成功路径必须打印迁移边界，否则换机会静默丢本地自建资产
        assert "换机 / 重装提示（listener 2.0）" in result.stdout
        assert "不会迁移" in result.stdout
        paths = server.paths
        status_positions = [
            index for index, path in enumerate(paths) if path.startswith("/api/v1/listener/status")
        ]
        assert len(status_positions) == 3
        stop_positions = [
            index for index, path in enumerate(paths) if path == "/__event/stop-listener"
        ]
        assert len(stop_positions) >= 2
        start_position = paths.index("/__event/start-task")
        # 基线必须在停掉旧实例之后、启动新实例之前取；验证阶段的轮询在启动之后
        assert max(stop_positions) < status_positions[0] < start_position < status_positions[1]
        assert all(
            request["authorization"] == "Bearer test-api-key"
            for request in server.status_requests()
        )
        saved = json.loads(install_file.read_text(encoding="utf-8-sig"))
        assert saved["version"] == "9.9.9"


def test_ps1_invoke_install_reinstall_running_without_install_json_aborts_on_unreadable_baseline(
    tmp_path: Path,
) -> None:
    install_file = _install_json_path(tmp_path)
    assert not install_file.exists()
    with _FakeStatusServer([(500, '{"detail":"boom"}')] * 3) as server:
        result = _install_ps(tmp_path, server, running_initially=True)
        assert result.returncode == 0, result.stdout + result.stderr
        line = _install_result_line(result.stdout)
        assert line.startswith("ERROR:"), result.stdout + result.stderr
        assert "心跳水位" in line and "重跑安装" in line, result.stdout
        assert len(server.status_requests()) == 3
        assert "start-task" not in server.event_names()
        assert "register-task" not in server.event_names()
        assert not install_file.exists()


@pytest.mark.parametrize(
    "marker",
    [
        {"task_registered": True},
        {"supervisor_running": True},
    ],
    ids=["scheduled-task", "cmd-supervisor-loop"],
)
def test_ps1_invoke_install_existing_windows_marker_without_install_json_aborts_on_unreadable_baseline(
    tmp_path: Path, marker: dict[str, bool]
) -> None:
    install_file = _install_json_path(tmp_path)
    assert not install_file.exists()
    with _FakeStatusServer([(500, '{"detail":"boom"}')] * 3) as server:
        result = _install_ps(tmp_path, server, **marker)
        assert result.returncode == 0, result.stdout + result.stderr
        line = _install_result_line(result.stdout)
        assert line.startswith("ERROR:"), result.stdout + result.stderr
        assert "心跳水位" in line and "重跑安装" in line, result.stdout
        assert len(server.status_requests()) == 3
        events = server.event_names()
        assert "start-task" not in events
        assert "register-task" not in events
        assert not install_file.exists()


def test_ps1_invoke_install_present_install_json_with_null_content_still_counts_as_reinstall(
    tmp_path: Path,
) -> None:
    install_file = _install_json_path(tmp_path)
    install_file.parent.mkdir(parents=True, exist_ok=True)
    install_file.write_text("null", encoding="utf-8")
    with _FakeStatusServer([(500, '{"detail":"boom"}')] * 3) as server:
        result = _install_ps(tmp_path, server)
        assert result.returncode == 0, result.stdout + result.stderr
        line = _install_result_line(result.stdout)
        assert line.startswith("ERROR:"), result.stdout + result.stderr
        assert "心跳水位" in line and "重跑安装" in line, result.stdout
        assert len(server.status_requests()) == 3
        events = server.event_names()
        assert "start-task" not in events
        assert "register-task" not in events
        assert install_file.read_text(encoding="utf-8") == "null"


def test_ps1_supervisor_proc_detection_respects_path_boundary(tmp_path: Path) -> None:
    script = render_install_ps1(DOMAIN)
    body = "\n".join(
        [
            _ps_all_functions(script),
            "function Get-CimInstance {",
            "  [CmdletBinding()]",
            "  param([Parameter(Position=0)][string]$ClassName, [string]$Filter)",
            "  return @(",
            "    [pscustomobject]@{ ProcessId = 100; CommandLine = 'cmd.exe /c \"C:\\arena\\agent-1\\run.cmd\"' },",
            "    [pscustomobject]@{ ProcessId = 101; CommandLine = 'cmd.exe /c \"C:\\arena\\agent-1\\run.cmd.bak\"' },",
            "    [pscustomobject]@{ ProcessId = 102; CommandLine = 'cmd.exe /c \"C:\\arena\\other\\run.cmd\"' },",
            "    [pscustomobject]@{ ProcessId = 103; CommandLine = 'cmd.exe /c \"C:\\arena\\agent-1\\run.cmd\" --restart' }",
            "  )",
            "}",
            "$found = @(Get-SupervisorProcs 'C:\\arena\\agent-1\\run.cmd')",
            "if ($found.Count -ne 2) { Write-Output ('FAIL=COUNT:' + $found.Count); exit 1 }",
            "$ids = @($found | ForEach-Object { $_.ProcessId })",
            "if (-not ($ids -contains 100 -and $ids -contains 103)) { Write-Output ('FAIL=IDS:' + ($ids -join ',')); exit 1 }",
            "Write-Output 'OK'",
        ]
    )
    result = _run_ps(tmp_path, body)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "OK" in result.stdout, result.stdout + result.stderr


def test_ps1_stop_listener_waits_until_fake_processes_exit(tmp_path: Path) -> None:
    """Stop-Listener 不能发完 taskkill 就返回：必须等到假进程列表清空（隔离假进程）。"""
    script = render_install_ps1(DOMAIN)
    body = "\n".join(
        [
            _ps_all_functions(script),
            *_ps_fake_clock_lines(),
            "function Stop-ScheduledTask { [CmdletBinding()] param([string]$TaskName) }",
            "function Unregister-ScheduledTask { [CmdletBinding()] param([string]$TaskName, [switch]$Confirm) }",
            "$script:Killed = @()",
            "$script:SupervisorAlive = $true",
            "$script:ListenerAlive = $true",
            "function taskkill {",
            "  $script:Killed += ($args -join ' ')",
            "  $target = [int]$args[-1]",
            "  if ($target -eq 4343) { $script:SupervisorAlive = $false }",
            "  if ($target -eq 4242) { $script:ListenerAlive = $false }",
            "}",
            "function Get-SupervisorProcs([string]$Run) {",
            "  if ($script:SupervisorAlive) { return @([pscustomobject]@{ ProcessId = 4343 }) }",
            "  return @()",
            "}",
            "function Get-ListenerProcs([string]$Work) {",
            "  if ($script:ListenerAlive) { return @([pscustomobject]@{ ProcessId = 4242 }) }",
            "  return @()",
            "}",
            "$script:RunScript = Join-Path $env:USERPROFILE 'run.cmd'",
            "$script:WorkDir = Join-Path $env:USERPROFILE 'work'",
            "$script:TaskName = 'ArenaAgentListener-test'",
            "$script:LogFile = Join-Path $env:USERPROFILE 'listener.log'",
            "$script:Now = $baseTime",
            "$start = $script:Now",
            "try {",
            "  Stop-Listener -WaitSeconds 5",
            "  Write-Output 'OK'",
            "} catch {",
            "  Write-Output ('ERR:' + $_.Exception.Message)",
            "  exit 1",
            "}",
            "Write-Output ('ELAPSED=' + ($script:Now - $start).TotalSeconds)",
            "Write-Output ('KILLED=' + ($script:Killed -join '|'))",
            "Write-Output ('SUPERVISOR_ALIVE=' + $script:SupervisorAlive)",
            "Write-Output ('LISTENER_ALIVE=' + $script:ListenerAlive)",
        ]
    )
    result = _run_ps(tmp_path, body)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "OK" in result.stdout, result.stdout + result.stderr
    assert "ELAPSED=1" in result.stdout, result.stdout
    killed = next(line for line in result.stdout.splitlines() if line.startswith("KILLED="))
    assert "4343" in killed and "4242" in killed, result.stdout
    assert killed.index("4343") < killed.index("4242"), "必须先杀守护循环再杀 python"
    assert "SUPERVISOR_ALIVE=False" in result.stdout, result.stdout
    assert "LISTENER_ALIVE=False" in result.stdout, result.stdout


def test_ps1_stop_listener_times_out_and_refuses_unconfirmed_exit(tmp_path: Path) -> None:
    """假进程一直不退出：有界等待超时后必须抛错中止，不能把未确认退出当成功。"""
    script = render_install_ps1(DOMAIN)
    body = "\n".join(
        [
            _ps_all_functions(script),
            *_ps_fake_clock_lines(),
            "function Stop-ScheduledTask { [CmdletBinding()] param([string]$TaskName) }",
            "function Unregister-ScheduledTask { [CmdletBinding()] param([string]$TaskName, [switch]$Confirm) }",
            "$script:KillCount = 0",
            "function taskkill { $script:KillCount += 1 }",
            "function Get-SupervisorProcs([string]$Run) { return @() }",
            "function Get-ListenerProcs([string]$Work) {",
            "  return @([pscustomobject]@{ ProcessId = 4242 })",
            "}",
            "$script:RunScript = Join-Path $env:USERPROFILE 'run.cmd'",
            "$script:WorkDir = Join-Path $env:USERPROFILE 'work'",
            "$script:TaskName = 'ArenaAgentListener-test'",
            "$script:LogFile = Join-Path $env:USERPROFILE 'listener.log'",
            "$script:Now = $baseTime",
            "$start = $script:Now",
            "try {",
            "  Stop-Listener -WaitSeconds 2",
            "  Write-Output 'UNEXPECTED_OK'",
            "  exit 1",
            "} catch {",
            "  Write-Output ('ERR=' + $_.Exception.Message)",
            "}",
            "Write-Output ('ELAPSED=' + ($script:Now - $start).TotalSeconds)",
            "Write-Output ('KILL_COUNT=' + $script:KillCount)",
        ]
    )
    result = _run_ps(tmp_path, body)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "UNEXPECTED_OK" not in result.stdout, result.stdout
    err = next(line for line in result.stdout.splitlines() if line.startswith("ERR="))
    assert "停止旧 Listener 超时" in err and "已中止安装" in err and "4242" in err, result.stdout
    assert "ELAPSED=2" in result.stdout, result.stdout
    assert "KILL_COUNT=3" in result.stdout, result.stdout


def test_ps1_invoke_install_stop_listener_failure_aborts_before_baseline_read(
    tmp_path: Path,
) -> None:
    """Stop-Listener 无法确认退出时安装必须立即中止，不能继续去读服务端水位。"""
    install_file = _install_json_path(tmp_path)
    with _FakeStatusServer([(200, _status_json(last_seen=None))]) as server:
        result = _install_ps(tmp_path, server, stop_listener_error=True)
        assert result.returncode == 0, result.stdout + result.stderr
        line = _install_result_line(result.stdout)
        assert line.startswith("ERROR:"), result.stdout + result.stderr
        assert "停止旧 Listener 超时" in line, result.stdout
        assert server.status_requests() == [], "旧实例未确认退出前不得读取服务端水位"
        events = server.event_names()
        assert "start-task" not in events and "register-task" not in events
        assert not install_file.exists()


def test_ps1_invoke_install_first_install_confirmed_no_history_then_accepts_new_heartbeat(
    tmp_path: Path,
) -> None:
    install_file = _install_json_path(tmp_path)
    assert not install_file.exists()
    new_heartbeat = "2026-12-10T00:00:05+08:00"
    responses = [
        # 服务端权威确认该 agent 从未有在线记录：这是唯一允许建立空水位的路径。
        (200, _status_json(last_seen=None)),
        (200, _status_json(last_seen=new_heartbeat)),
    ]
    with _FakeStatusServer(responses) as server:
        result = _install_ps(tmp_path, server, running_initially=False)
        assert result.returncode == 0, result.stdout + result.stderr
        assert _install_result_line(result.stdout) == "OK", result.stdout + result.stderr
        paths = server.paths
        status_positions = [
            index for index, path in enumerate(paths) if path.startswith("/api/v1/listener/status")
        ]
        assert len(status_positions) == 2
        start_position = paths.index("/__event/start-task")
        assert status_positions[0] < start_position < status_positions[1]
        assert install_file.exists()
        saved = json.loads(install_file.read_text(encoding="utf-8-sig"))
        assert saved["version"] == "9.9.9"


def test_ps1_invoke_install_first_install_unreadable_baseline_rejects_stale_heartbeat(
    tmp_path: Path,
) -> None:
    # 新机器上没有 install.json / 计划任务 / 进程，但服务端可能还有另一台旧 Listener 的心跳。
    # 水位连续读取失败时，后面即使 Wait-Online 能读到陈旧心跳，也必须中止而不是报成功。
    install_file = _install_json_path(tmp_path)
    assert not install_file.exists()
    stale = "2026-12-10T00:00:00+08:00"
    responses = [
        (500, '{"detail":"boom"}'),
        (500, '{"detail":"boom"}'),
        (500, '{"detail":"boom"}'),
        (200, _status_json(last_seen=stale)),
    ]
    with _FakeStatusServer(responses) as server:
        result = _install_ps(tmp_path, server, running_initially=False)
        assert result.returncode == 0, result.stdout + result.stderr
        line = _install_result_line(result.stdout)
        assert line.startswith("ERROR:"), result.stdout + result.stderr
        assert "心跳水位" in line and "首次安装" in line
        events = server.event_names()
        assert "start-task" not in events
        assert "register-task" not in events
        assert not install_file.exists()
        # 三次重试后中止：绝不能走到 Wait-Online 去接受第 4 条陈旧心跳。
        assert len(server.status_requests()) == 3


def test_ps1_invoke_install_wait_timeout_still_rolls_back(tmp_path: Path) -> None:
    install_file = _install_json_path(tmp_path)
    baseline = "2026-12-10T00:00:00+08:00"
    responses = [
        (200, _status_json(last_seen=baseline)),
        # 启动后始终返回同版本旧心跳：必须超时回滚，不能误报成功
        (200, _status_json(last_seen=baseline)),
    ]
    with _FakeStatusServer(responses) as server:
        result = _install_ps(tmp_path, server)
        assert result.returncode == 0, result.stdout + result.stderr
        line = _install_result_line(result.stdout)
        assert line.startswith("ERROR:") and "安装失败（已回滚）" in line, result.stdout + result.stderr
        events = server.event_names()
        assert "start-task" in events
        assert events[-1] == "stop-listener"
        assert not install_file.exists()
        # 基线 1 次 + Wait-Online 60s/3s = 20 次
        assert len(server.status_requests()) == 21


# -- install.sh：心跳时间解析与水位比较（真跑 shell，与 Windows 同口径） ----------


def _run_sh_json_function(
    tmp_path: Path,
    name: str,
    payload: str,
    *,
    arg: str = "",
) -> subprocess.CompletedProcess[str]:
    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("本机没有 sh")
    func = _sh_function(render_install_sh(DOMAIN), name)
    assert func, f"install.sh 里缺少 {name}()"
    code = (
        "set -eu\n"
        f"{func}\n"
        'PYTHON="$TEST_PYTHON"\n'
        f'{name} "$TEST_ARG"\n'
    )
    return subprocess.run(
        [sh, "-c", code],
        input=payload,
        env=_sh_env(tmp_path, extra={"TEST_PYTHON": sys.executable, "TEST_ARG": arg}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


@pytest.mark.parametrize(
    ("last_seen", "expected"),
    [
        ("2026-12-10T00:00:00+08:00", "2026-12-10T00:00:00+08:00"),
        ("2026-12-09T16:00:00Z", "2026-12-09T16:00:00Z"),
        ("2026-12-10T00:00:00", "2026-12-10T00:00:00"),
        (None, ""),
        (_MISSING, ""),
        ("", ""),
    ],
    ids=["offset", "utc-z", "naive", "null", "missing", "empty"],
)
def test_sh_json_last_seen_at_parses_valid_watermarks_and_confirmed_no_history(
    tmp_path: Path, last_seen: object, expected: str
) -> None:
    result = _run_sh_json_function(
        tmp_path, "json_last_seen_at", _status_json(last_seen=last_seen)
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == expected


@pytest.mark.parametrize(
    "payload_or_last_seen",
    [
        "not-json",
        '{"code":0,"message":"ok","data":null}',
        '{"code":0,"message":"ok","data":[]}',
        _status_json(last_seen="   "),
        _status_json(last_seen="not-a-time"),
        _status_json(last_seen="2026-13-40T25:61:61+08:00"),
        _status_json(last_seen=123),
        _status_json(last_seen=True),
        _status_json(last_seen=["2026-12-10T00:00:00+08:00"]),
        _status_json(last_seen={"at": "2026-12-10T00:00:00+08:00"}),
    ],
    ids=[
        "invalid-json",
        "null-data",
        "list-data",
        "whitespace",
        "garbage",
        "impossible-date",
        "number",
        "bool",
        "list",
        "object",
    ],
)
def test_sh_json_last_seen_at_rejects_malformed_watermark(
    tmp_path: Path, payload_or_last_seen: str
) -> None:
    result = _run_sh_json_function(tmp_path, "json_last_seen_at", payload_or_last_seen)
    assert result.returncode != 0, result.stdout + result.stderr
    assert result.stdout.strip() == ""


@pytest.mark.parametrize(
    ("baseline", "candidate", "expected"),
    [
        ("2026-12-10T00:00:00+08:00", "2026-12-10T00:00:01+08:00", "1"),
        ("2026-12-10T00:00:00+08:00", "2026-12-09T16:00:01Z", "1"),
        ("2026-12-09T16:00:00Z", "2026-12-10T00:00:00+08:00", "0"),
        ("2026-12-10T00:00:00+08:00", "2026-12-09T16:00:00Z", "0"),
        ("2026-12-10T00:00:00+08:00", "2026-12-09T23:59:59+08:00", "0"),
        # 字符串字典序更大，但按偏移换算其实更旧
        ("2026-12-09T16:00:30Z", "2026-12-10T00:00:00+08:00", "0"),
        # naive 时间按 UTC 归一，与 Windows AssumeUniversal 一致
        ("2026-12-10T00:00:00+08:00", "2026-12-09T16:00:01", "1"),
        ("2026-12-10T00:00:00+08:00", "2026-12-10T00:00:00", "1"),
        ("2026-12-10T00:00:00+08:00", "2026-12-09T16:00:00", "0"),
        # 空水位只表示首装没有水位，仍拒绝空白/畸形候选
        ("", "2026-12-10T00:00:00+08:00", "1"),
        ("", "bad", "0"),
        ("", "   ", "0"),
        ("", "", "0"),
        # 空白或畸形基线不能退化成任意心跳通过，也不能退回字符串字典序
        ("   ", "2026-12-10T00:00:00+08:00", "0"),
        ("not-a-time", "2026-12-10T00:00:00+08:00", "0"),
        ("2026-12-10T00:00:00+08:00", "not-a-time", "0"),
        ("2026-12-10T00:00:00+08:00", "   ", "0"),
        ("2026-12-10T00:00:00+08:00", "", "0"),
        ("2026-12-10T00:00:00+08:00", 123, "0"),
        ("2026-12-10T00:00:00+08:00", None, "0"),
    ],
    ids=[
        "newer",
        "newer-across-offset",
        "equal-utc-vs-offset",
        "equal-offset-vs-utc",
        "older",
        "older-but-lexicographically-greater",
        "naive-candidate-utc-newer",
        "naive-candidate-utc-newer-same-clock",
        "naive-equal-instant",
        "first-install-valid",
        "first-install-garbage",
        "first-install-whitespace",
        "first-install-empty",
        "whitespace-baseline",
        "garbage-baseline",
        "garbage-candidate",
        "whitespace-candidate",
        "empty-candidate",
        "non-string-candidate",
        "null-candidate",
    ],
)
def test_sh_json_heartbeat_after_matches_windows_strict_semantics(
    tmp_path: Path, baseline: str, candidate: object, expected: str
) -> None:
    result = _run_sh_json_function(
        tmp_path,
        "json_heartbeat_after",
        _status_json(last_seen=candidate),
        arg=baseline,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == expected


def test_sh_json_heartbeat_after_rejects_malformed_status_payload(tmp_path: Path) -> None:
    for payload in ("not-json", '{"code":0,"message":"ok","data":null}', "[]"):
        result = _run_sh_json_function(
            tmp_path,
            "json_heartbeat_after",
            payload,
            arg="2026-12-10T00:00:00+08:00",
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.strip() == "0", payload


def _run_sh_read_baseline(
    tmp_path: Path,
    status_body: str,
    *,
    calls_file: Path,
) -> subprocess.CompletedProcess[str]:
    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("本机没有 sh")
    func = _sh_function(render_install_sh(DOMAIN), "read_baseline_last_seen")
    assert func, "install.sh 里缺少 read_baseline_last_seen()"
    code = "\n".join(
        [
            "set -eu",
            func,
            "status_last_seen() {",
            status_body,
            "}",
            "sleep() { :; }",
            "if out=$(read_baseline_last_seen); then",
            "  printf 'RC=0\\nOUT=%s\\n' \"$out\"",
            "else",
            "  printf 'RC=1\\n'",
            "fi",
        ]
    )
    return subprocess.run(
        [sh, "-c", code],
        env=_sh_env(tmp_path, extra={"TEST_CALLS_FILE": _sh_path(calls_file)}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def test_sh_read_baseline_first_install_failure_retries_then_fails_closed(
    tmp_path: Path,
) -> None:
    # 首装同样 fail closed：status 连续不可用时重试 3 次后返回 1，不能退回空水位。
    calls = tmp_path / "baseline-calls.txt"
    result = _run_sh_read_baseline(
        tmp_path,
        "  printf 'x\\n' >> \"$TEST_CALLS_FILE\"\n  return 1",
        calls_file=calls,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "RC=1" in result.stdout, result.stdout
    assert len(calls.read_text(encoding="utf-8").splitlines()) == 3


def test_sh_read_baseline_accepts_authoritative_watermark(tmp_path: Path) -> None:
    calls = tmp_path / "baseline-calls.txt"
    watermark = "2026-12-10T00:00:00+08:00"
    result = _run_sh_read_baseline(
        tmp_path,
        f"  printf 'x\\n' >> \"$TEST_CALLS_FILE\"\n  printf '%s' '{watermark}'\n  return 0",
        calls_file=calls,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "RC=0" in result.stdout, result.stdout
    assert f"OUT={watermark}" in result.stdout, result.stdout
    assert len(calls.read_text(encoding="utf-8").splitlines()) == 1
