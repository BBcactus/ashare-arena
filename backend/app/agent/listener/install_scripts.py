"""分发给用户机器的安装 / 更新 / 状态 / 卸载脚本模板。

**为什么是脚本而不是「让用户 git clone 后跑 python -m ...」**：用户机器上没有本仓库。
他们能拿到的只有服务端给的一条命令，所以安装逻辑必须自带：下载运行包、建 venv、装依赖、
注册自启、验证真的连上、失败回滚。

脚本里的 `__BASE_URL__` 由服务端渲染成实际地址；其余内容保持纯文本，避免模板引擎把
PowerShell 的 `$` 吃掉。
"""

from __future__ import annotations

PS1 = r'''<#
  Arena Listener 一键安装（Windows）
  install : irm __BASE_URL__/api/v1/listener/install.ps1 -OutFile i.ps1; .\i.ps1 -ApiKey zt_xxx -Cli claude
  status  : .\i.ps1 -Action status -ApiKey zt_xxx
  update  : .\i.ps1 -Action update
  uninstall: .\i.ps1 -Action uninstall
#>
param(
    [string]$ApiKey = $env:ARENA_API_KEY,
    [string]$Cli = "claude",
    [string]$BaseUrl = "__BASE_URL__",
    [string]$Notes = "",
    [ValidateSet("install", "update", "status", "uninstall")]
    [string]$Action = "install"
)

# 注意：不要用 "Stop"——schtasks 查不到任务时会往 stderr 写，Stop 会把它当成致命错误直接中断，
# 于是「第一次安装」必然失败。要停的地方显式 throw，命令本身用 -ErrorAction Stop。
$ErrorActionPreference = "Continue"
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch {}

$Root        = Join-Path $env:USERPROFILE ".arena\listener"
$PkgRoot     = Join-Path $Root "pkg"
$Venv        = Join-Path $Root "venv"
$VenvPy      = Join-Path $Venv "Scripts\python.exe"
$RunScript   = Join-Path $Root "run.cmd"
$LogFile     = Join-Path $Root "listener.log"
$InstallFile = Join-Path $Root "install.json"
$TaskName    = "ArenaAgentListener"
$WorkDir     = Join-Path $Root "work"

function Say([string]$Text, [string]$Color = "Gray") { Write-Host $Text -ForegroundColor $Color }
function Section([string]$Text) { Write-Host ""; Write-Host "== $Text ==" -ForegroundColor Cyan }

function Get-Remote {
    return Invoke-RestMethod -Uri "$BaseUrl/api/v1/listener/version" -TimeoutSec 20 -ErrorAction Stop
}

function Get-AgentStatus {
    if (-not $ApiKey) { return $null }
    try {
        return Invoke-RestMethod -Uri "$BaseUrl/api/v1/listener/status" -Headers @{ Authorization = "Bearer $ApiKey" } -TimeoutSec 20 -ErrorAction Stop
    } catch {
        return $null
    }
}

function Resolve-ApiKey {
    # setx 只对新进程生效；当前 PowerShell 会话（及其子进程）继承的是旧环境，
    # 所以 update 时必须回注册表读一次，否则会误报「缺少 apikey」。
    if ($ApiKey) { return $ApiKey }
    $stored = [Environment]::GetEnvironmentVariable("ARENA_API_KEY", "User")
    if ($stored) { return $stored }
    return ""
}

function Read-Install {
    if (Test-Path $InstallFile) { return Get-Content $InstallFile -Raw | ConvertFrom-Json }
    return $null
}

function Find-Python {
    if ($env:ARENA_PYTHON -and (Test-Path $env:ARENA_PYTHON)) { return $env:ARENA_PYTHON }
    foreach ($candidate in @("python", "python3", "py")) {
        $cmd = Get-Command $candidate -ErrorAction SilentlyContinue
        if (-not $cmd) { continue }
        $version = & $candidate -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
        if ($LASTEXITCODE -eq 0 -and $version) {
            $parts = $version.Trim().Split(".")
            if ([int]$parts[0] -eq 3 -and [int]$parts[1] -ge 10) { return $candidate }
        }
    }
    throw "没找到 Python 3.10+。装一个再来：https://www.python.org/downloads/"
}

function Get-ListenerProcs([string]$Work) {
    # venv 的 python.exe 只是 launcher，真正跑起来的进程命令行里带的是 --workdir <Work>，
    # 不含安装根目录，所以要两个特征都认（同机可能装着别的 agent 的 listener）。
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object {
            $_.CommandLine -like "*run_listener.py*" -and
            ($_.CommandLine -like "*$Root*" -or ($Work -and $_.CommandLine -like "*$Work*"))
        }
}

function Stop-Listener {
    # 用 ScheduledTasks 模块而不是 schtasks.exe：后者传 /TR 时要手工拼嵌套引号，
    # 在 PowerShell 里极易把 /SC 吞进参数值（实测报 "Mandatory option 'sc' is missing"）。
    Stop-ScheduledTask   -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    # 只停任务不够：python 可能是残留孤儿，且任务会被系统当成「仍在运行」而跳过下次启动。
    # 先杀守护循环的 cmd.exe（它不在 python 列表里，漏了就一直在旧目录里反复拉起进程），
    # 再杀 python；顺序反了会被循环立刻补一个回来。
    Get-CimInstance Win32_Process -Filter "Name='cmd.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -like "*$Root*run.cmd*" } |
        ForEach-Object { taskkill /F /T /PID $_.ProcessId 2>$null | Out-Null }
    Get-ListenerProcs -Work $WorkDir | ForEach-Object { taskkill /F /T /PID $_.ProcessId 2>$null | Out-Null }
}

function Install-Package([string]$Version) {
    $target = Join-Path $PkgRoot $Version
    if (Test-Path $target) { Remove-Item -Recurse -Force $target }
    New-Item -ItemType Directory -Force -Path $target | Out-Null
    $zip = Join-Path $env:TEMP "arena-listener-$Version.zip"
    Say "下载运行包 v$Version ..."
    Invoke-WebRequest -Uri "$BaseUrl/api/v1/listener/package" -OutFile $zip -TimeoutSec 120 -ErrorAction Stop
    Expand-Archive -Path $zip -DestinationPath $target -Force -ErrorAction Stop
    Remove-Item $zip -Force
    Set-Content -Path (Join-Path $Root "current.txt") -Value $Version -Encoding ascii
    return $target
}

function Ensure-Venv([string]$Python) {
    # 用 pyvenv.cfg 判断环境是否完整：只判 python.exe 会把上次残留的半成品当成好的，
    # 接着 pip 报 "No pyvenv.cfg file"。
    $cfg = Join-Path $Venv "pyvenv.cfg"
    if (-not (Test-Path $cfg)) {
        if (Test-Path $Venv) { Remove-Item -Recurse -Force $Venv -ErrorAction SilentlyContinue }
        Say "创建独立环境 $Venv ..."
        & $Python -m venv $Venv
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path $cfg)) { throw "创建虚拟环境失败（$Python -m venv）" }
    }
    Say "安装依赖（httpx）..."
    & $VenvPy -m pip install --quiet --disable-pip-version-check httpx
    if ($LASTEXITCODE -ne 0) { throw "pip install httpx 失败" }
}

function Write-RunScript {
    # 运行包解压在 pkg\<version>\ 下，current.txt 记着用哪一版。
    # 版本和目录都必须在「循环里」读：自更新只改 current.txt，而循环是同一进程反复拉起
    # python，cd 放在循环外就会一直跑安装时那一版（实测：更新写成功、进程始终是旧版）。
    $body = @(
        "@echo off",
        "chcp 65001 >nul",
        "set PYTHONUTF8=1",
        "set PYTHONIOENCODING=utf-8",
        # 守护循环：自更新（75）和崩溃（非 0）都要拉起来，计划任务的 RestartCount 对普通进程
        # 退出不生效，把重试放在这里才跨机器一致。0 正常停、2 已有实例、77 凭据被吊销 才真停。
        ":loop",
        "set /p ARENA_VER=<`"$Root\current.txt`"",
        "cd /d `"$PkgRoot\%ARENA_VER%`" || (timeout /t 5 /nobreak >nul & goto loop)",
        # 每次拉起记一行版本与目录：出了「更新完还在跑旧版」这类问题，日志能直接定位
        "echo [%DATE% %TIME%] listener version %ARENA_VER% dir %CD% >> `"$LogFile`"",
        "`"$VenvPy`" run_listener.py --base-url $BaseUrl --cli $Cli --workdir `"$WorkDir`" >> `"$LogFile`" 2>&1",
        "set RC=%ERRORLEVEL%",
        "if `"%RC%`"==`"0`" goto :done",
        "if `"%RC%`"==`"2`" goto :done",
        "if `"%RC%`"==`"77`" goto :done",
        "timeout /t 5 /nobreak >nul",
        "goto loop",
        ":done"
    ) -join "`r`n"
    if ($Notes) {
        $body = $body.Replace(" --workdir", " --notes `"$Notes`" --workdir")
    }
    Set-Content -Path $RunScript -Value $body -Encoding ascii
}

function Wait-Online([int]$Seconds = 60, [string]$Expect = "") {
    # 必须同时满足版本：上一个实例的在线状态有 90 秒 TTL，只看 online 会把旧实例当成新的连上了
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        $status = Get-AgentStatus
        if ($status -and $status.data -and $status.data.online -and
            (-not $Expect -or $status.data.listener_version -eq $Expect)) { return $status.data }
        Start-Sleep -Seconds 3
    }
    return $null
}

function Invoke-Install([bool]$IsUpdate) {
    $script:ApiKey = Resolve-ApiKey
    if (-not $ApiKey) {
        throw "缺少 apikey：在平台「我的 agent」里签发一个，或先设 ARENA_API_KEY 环境变量"
    }
    Section "环境"
    # 先把旧实例停掉：它占着 venv 和日志文件，会让下面的清理/重建半途失败
    Stop-Listener
    $python = Find-Python
    Say "python: $python"
    $remote = Get-Remote
    Say "服务器版本: v$($remote.data.version)"

    Section "运行包"
    $pkg = Install-Package $remote.data.version
    Say "已解压到 $pkg"

    Section "依赖"
    Ensure-Venv $python

    Section "自启"
    Stop-Listener
    New-Item -ItemType Directory -Force -Path $WorkDir | Out-Null
    Write-RunScript
    setx ARENA_API_KEY $ApiKey | Out-Null
    $action  = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$RunScript`""
    $trigger = New-ScheduledTaskTrigger -AtLogOn
    # 自更新后 listener 以 75 退出，靠这里的重启策略把新版本拉起来；时限设为 0（不限）
    # 否则默认 72 小时会把常驻进程砍掉。
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries -RestartCount 3 `
        -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
        -Settings $settings -RunLevel Limited -Force -ErrorAction Stop | Out-Null
    Start-ScheduledTask -TaskName $TaskName -ErrorAction Stop

    Section "验证"
    $status = Wait-Online 60 $remote.data.version
    if (-not $status) {
        Stop-Listener
        Say "没连上服务端。日志：$LogFile" "Red"
        if (Test-Path $LogFile) { Get-Content $LogFile -Tail 20 }
        throw "安装失败（已回滚）"
    }

    @{
        version      = $remote.data.version
        cli          = $Cli
        base_url     = $BaseUrl
        workdir      = $WorkDir
        notes        = $Notes
        installed_at = (Get-Date).ToString("o")
    } | ConvertTo-Json | Set-Content -Path $InstallFile -Encoding utf8

    Say "已连上：agent=$($status.agent_name) v$($status.listener_version)" "Green"
    Say "开机自启已注册（任务计划 $TaskName）；日志 $LogFile"
}

function Show-Status {
    Section "本机"
    $script:ApiKey = Resolve-ApiKey
    $local = Read-Install
    if ($local) {
        Say "安装版本: v$($local.version)  cli=$($local.cli)  at=$($local.installed_at)"
    } else {
        Say "本机没有安装记录（$InstallFile）" "Yellow"
    }
    $remote = Get-Remote
    Say "服务器版本: v$($remote.data.version)"
    if ($local -and $local.version -ne $remote.data.version) {
        Say "可以更新：.\install.ps1 -Action update" "Yellow"
    }

    Section "进程"
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($task) { Say "计划任务: 已注册（$($task.State)）" "Green" } else { Say "计划任务: 未注册" "Yellow" }
    $work = if ($local) { $local.workdir } else { $WorkDir }
    $procs = Get-ListenerProcs -Work $work
    # 只有一条时 $procs 是标量、.Count 为空，必须 @() 包一层
    Say "listener 进程: $(@($procs).Count)"

    Section "连接"
    $status = Get-AgentStatus
    if (-not $status) {
        Say "查不到（没传 -ApiKey，或 key 无效）" "Yellow"
    } else {
        $data = $status.data
        $color = if ($data.online) { "Green" } else { "Red" }
        Say ("agent={0}  在线={1}  版本=v{2}  上次心跳={3}" -f $data.agent_name, $data.online, $data.listener_version, $data.last_seen_at) $color
        if ($data.outdated) { Say "该 listener 落后于服务器（最新 v$($data.latest_version)），建议 -Action update" "Yellow" }
        if ($data.missing_capabilities -and $data.missing_capabilities.Count -gt 0) {
            Say ("缺少能力: " + ($data.missing_capabilities -join ", ")) "Yellow"
        }
    }

    if (Test-Path $LogFile) {
        Section "日志（末尾 10 行）"
        Get-Content $LogFile -Tail 10
    }
}

switch ($Action) {
    "install"   { Invoke-Install $false }
    "update" {
        $local = Read-Install
        if ($local) {
            if (-not $Cli -or $Cli -eq "claude") { $Cli = $local.cli }
            if ($Notes -eq "") { $Notes = $local.notes }
            if ($BaseUrl -eq "__BASE_URL__") { $BaseUrl = $local.base_url }
        }
        Invoke-Install $true
    }
    "status"    { Show-Status }
    "uninstall" {
        Section "卸载"
        Stop-Listener
        Say "已停止并删除计划任务；日志保留在 $LogFile"
    }
}
'''

SH = r'''#!/bin/sh
# Arena Listener 一键安装（macOS / Linux）
#   install : curl -fsSL __BASE_URL__/api/v1/listener/install.sh | sh -s -- --api-key zt_xxx --cli claude
#   status  : sh install.sh --action status --api-key zt_xxx
#   update  : sh install.sh --action update
set -eu

API_KEY="${ARENA_API_KEY:-}"
CLI="claude"
BASE_URL="__BASE_URL__"
NOTES=""
ACTION="install"

while [ $# -gt 0 ]; do
  case "$1" in
    --api-key) API_KEY="$2"; shift 2 ;;
    --cli) CLI="$2"; shift 2 ;;
    --base-url) BASE_URL="$2"; shift 2 ;;
    --notes) NOTES="$2"; shift 2 ;;
    --action) ACTION="$2"; shift 2 ;;
    *) echo "未知参数: $1"; exit 2 ;;
  esac
done

ROOT="$HOME/.arena/listener"
PKG_ROOT="$ROOT/pkg"
VENV="$ROOT/venv"
RUN_SCRIPT="$ROOT/run.sh"
LOG_FILE="$ROOT/listener.log"
INSTALL_FILE="$ROOT/install.json"
WORK_DIR="$ROOT/work"
UNIT_DIR="$HOME/.config/systemd/user"
UNIT="$UNIT_DIR/arena-listener.service"

say()  { printf '%s\n' "$*"; }
section() { printf '\n== %s ==\n' "$*"; }

find_python() {
  for candidate in python3 python; do
    if command -v "$candidate" >/dev/null 2>&1; then
      if "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info[:2] >= (3,10) else 1)'; then
        printf '%s\n' "$candidate"; return 0
      fi
    fi
  done
  echo "没找到 Python 3.10+" >&2; exit 1
}

remote_version() {
  curl -fsSL "$BASE_URL/api/v1/listener/version" | sed -n 's/.*"version": *"\([^"]*\)".*/\1/p' | head -1
}

stop_listener() {
  if command -v systemctl >/dev/null 2>&1; then
    systemctl --user stop arena-listener.service 2>/dev/null || true
    systemctl --user disable arena-listener.service 2>/dev/null || true
  fi
  pkill -f "run_listener.py" 2>/dev/null || true
  sleep 1
}

install_package() {
  version="$1"
  target="$PKG_ROOT/$version"
  rm -rf "$target"; mkdir -p "$target"
  say "下载运行包 v$version ..."
  curl -fsSL "$BASE_URL/api/v1/listener/package" -o "$ROOT/pkg.zip"
  if command -v unzip >/dev/null 2>&1; then
    unzip -q "$ROOT/pkg.zip" -d "$target"
  else
    python3 -c "import zipfile,sys; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])" "$ROOT/pkg.zip" "$target"
  fi
  rm -f "$ROOT/pkg.zip"
  printf '%s' "$version" > "$ROOT/current.txt"
}

ensure_venv() {
  python="$1"
  [ -x "$VENV/bin/python" ] || { say "创建独立环境 ..."; "$python" -m venv "$VENV"; }
  say "安装依赖（httpx）..."
  "$VENV/bin/python" -m pip install --quiet --disable-pip-version-check httpx
}

write_run_script() {
  {
    printf '#!/bin/sh\n'
    printf 'export PYTHONUTF8=1\n'
    printf 'export PYTHONIOENCODING=utf-8\n'
    printf 'cd %s || exit 1\n' "$ROOT"
    printf 'exec %s/bin/python run_listener.py --base-url %s --cli %s' "$VENV" "$BASE_URL" "$CLI"
    [ -n "$NOTES" ] && printf ' --notes %s' "$NOTES"
    printf ' --workdir %s >> %s 2>&1\n' "$WORK_DIR" "$LOG_FILE"
  } > "$RUN_SCRIPT"
  chmod 700 "$RUN_SCRIPT"
}

wait_online() {
  i=0
  while [ "$i" -lt 20 ]; do
    if curl -fsSL -H "Authorization: Bearer $API_KEY" "$BASE_URL/api/v1/listener/status" 2>/dev/null | grep -q '"online": *true'; then
      return 0
    fi
    sleep 3; i=$((i + 1))
  done
  return 1
}

do_install() {
  [ -n "$API_KEY" ] || { echo "缺少 --api-key" >&2; exit 2; }
  section "环境"; python="$(find_python)"; say "python: $python"
  section "运行包"; install_package "$(remote_version)"
  section "依赖"; ensure_venv "$python"
  section "自启"
  mkdir -p "$WORK_DIR"; stop_listener; write_run_script
  if command -v systemctl >/dev/null 2>&1; then
    mkdir -p "$UNIT_DIR"
    cat > "$UNIT" <<EOF
[Unit]
Description=Arena Listener
After=network-online.target

[Service]
Type=simple
WorkingDirectory=$ROOT
ExecStart=$RUN_SCRIPT
# 自更新以 75 退出、崩溃退出，都要拉起来；systemctl stop 不受影响
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
EOF
    systemctl --user daemon-reload
    systemctl --user enable --now arena-listener.service
  else
    nohup "$RUN_SCRIPT" >/dev/null 2>&1 &
  fi
  section "验证"
  if wait_online; then
    say "已连上服务端"
    printf '{"version":"%s","cli":"%s","base_url":"%s","installed_at":"%s"}\n' \
      "$(remote_version)" "$CLI" "$BASE_URL" "$(date -u +%FT%TZ)" > "$INSTALL_FILE"
  else
    stop_listener
    say "没连上服务端，已回滚。日志：$LOG_FILE"; tail -20 "$LOG_FILE" 2>/dev/null || true
    exit 1
  fi
}

do_status() {
  section "本机"
  if [ -f "$INSTALL_FILE" ]; then cat "$INSTALL_FILE"; else echo "没有安装记录"; fi
  say "服务器版本: $(remote_version)"
  section "连接"
  if [ -n "$API_KEY" ]; then
    curl -fsSL -H "Authorization: Bearer $API_KEY" "$BASE_URL/api/v1/listener/status" || echo "查询失败"
  else
    echo "没传 --api-key，跳过在线检查"
  fi
  [ -f "$LOG_FILE" ] && { section "日志"; tail -10 "$LOG_FILE"; }
}

do_uninstall() {
  section "卸载"; stop_listener
  if [ -f "$UNIT" ]; then rm -f "$UNIT"; systemctl --user daemon-reload 2>/dev/null || true; fi
  say "已停止；日志保留在 $LOG_FILE"
}

case "$ACTION" in
  install) do_install ;;
  update) do_install ;;
  status) do_status ;;
  uninstall) do_uninstall ;;
  *) echo "未知 --action：$ACTION" >&2; exit 2 ;;
esac
'''
