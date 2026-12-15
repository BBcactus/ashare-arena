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
import time
import zipfile
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from app.agent.listener import __version__ as listener_version
from app.agent.listener.bundle import build_zip, render_install_ps1, render_install_sh
from app.core.config import settings
from app.main import app

DOMAIN = "https://ashare-arena.cn"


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
        "PYTHON=\"$(command -v python3)\"\n"
        f"{funcs}\n"
        f"BASE_URL='{DOMAIN}'\n"
        f"ROOT='{root}'\n"
        "PKG_ROOT=\"$ROOT/pkg\"\n"
        f'install_package "{version}"\n'
        'printf "DONE\\n"\n'
    )
    env = {
        "PATH": f"{stub_dir}:{os.environ.get('PATH', '')}",
        "HOME": str(tmp_path),
        "STUB_PACKAGE_FILE": str(package_file),
        "STUB_MANIFEST_FILE": str(manifest_file),
        "STUB_MANIFEST_RC": str(manifest_rc),
        "LC_ALL": "C",
    }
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
        'PYTHON="$(command -v python3)"\n'
        f"{func}\n"
        f"BASE_URL='{url}'\n"
        f"REQUIRE_HTTPS={'1' if require_https else '0'}\n"
        'BASE_URL="$(validate_base_url "$BASE_URL")"\n'
        'printf "%s" "$BASE_URL"\n'
    )
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), "LC_ALL": "C"}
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
    marker = tmp_path / "curl-called"
    curl = stub_dir / "curl"
    curl.write_text(
        f'#!/bin/sh\ntouch "{marker}"\nexit 22\n', encoding="utf-8"
    )
    curl.chmod(0o755)
    env = {
        "PATH": f"{stub_dir}:{os.environ.get('PATH', '')}",
        "HOME": str(tmp_path),
    }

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


def _ps_function(script: str, name: str) -> str:
    start = script.index(f"function {name}")
    return script[start:].split("\n}", 1)[0] + "\n}"


def _run_ps(tmp_path: Path, body: str) -> subprocess.CompletedProcess[str]:
    ps = _powershell_exe()
    if ps is None:
        pytest.skip("本机没有 PowerShell")
    runner = tmp_path / "run.ps1"
    runner.write_text(body, encoding="utf-8-sig")
    return subprocess.run(
        [ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(runner)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def test_ps1_assert_base_url_accepts_and_rejects(tmp_path: Path) -> None:
    script = render_install_ps1(DOMAIN)
    func = _ps_function(script, "Assert-BaseUrl")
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
            _ps_function(script, "Get-ManifestSha256"),
            _ps_function(script, "Assert-PackageSha256"),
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
            f"$path = Join-Path '{tmp_path!s}' 'pkg.zip'",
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
    func = _ps_function(script, "Assert-Version")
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
