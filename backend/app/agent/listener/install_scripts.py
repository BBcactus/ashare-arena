"""分发给用户机器的安装 / 更新 / 状态 / 卸载脚本模板。

**为什么是脚本而不是「让用户 git clone 后跑 python -m ...」**：用户机器上没有本仓库。
他们能拿到的只有服务端给的一条命令，所以安装逻辑必须自带：下载运行包、建 venv、装依赖、
注册自启、验证真的连上、失败回滚。

**按 agent 隔离**（owner 2026-11-24）：同一台机器两个 agent 接同一个 Claude Code / Codex 时，
后装的不能覆盖先装的。所以脚本里所有会落盘或注册的标识都带 agent id：
安装目录、workdir、apikey 文件、计划任务、systemd 单元。apikey 只落在
`~/.arena-runs/agent-<id>/api-key`（0600），不再 `setx` 共享环境变量。

脚本里的 `__BASE_URL__` 由服务端渲染成实际地址；其余内容保持纯文本，避免模板引擎把
PowerShell 的 `$` 吃掉。
"""

from __future__ import annotations

PS1 = r'''<#
  Arena Listener 一键安装（Windows）
  pair    : irm __BASE_URL__/api/v1/listener/install.ps1 -OutFile i.ps1; .\i.ps1 -Action pair -PairCode pair_xxx   # 配对码换 apikey 并**当场落盘**，打印 agent id
  install : .\i.ps1 -Cli claude -AgentId d51d9b8e-4a3b-4733-9f2c-000000000003
  status  : .\i.ps1 -Action status -AgentId d51d9b8e-4a3b-4733-9f2c-000000000003
  update  : .\i.ps1 -Action update -AgentId d51d9b8e-4a3b-4733-9f2c-000000000003
  uninstall: .\i.ps1 -Action uninstall -AgentId d51d9b8e-4a3b-4733-9f2c-000000000003
  timeout : .\i.ps1 -AgentId d51d9b8e-4a3b-4733-9f2c-000000000003 -RunTimeout 3600   # 单 run 兜底超时（可选）
  https   : 加 -RequireHttps 强制拒绝明文 http 的 -BaseUrl（默认仅警告；生产应启用 HTTPS）

  apikey 来源：`-Action pair` 自动写盘；已经拿到 key 的话也可以手工给（同时给时 -ApiKeyFile 优先）：
    -ApiKeyFile <path>  推荐：key 只存在文件里，不进命令行 / 进程列表 / WMI
    -ApiKey <apikey>    不推荐：明文会留在命令行、PowerShell 历史与 WMI 查询结果里

  apikey 落盘在 %USERPROFILE%\.arena-runs\agent-<id>\api-key，安装目录按 agent 分开。
  同一台机器接多个 agent 时必须给 -AgentId（或先设 ARENA_AGENT_ID），否则拒绝安装。
#>
param(
    [string]$ApiKey = "",
    [string]$ApiKeyFile = "",
    # 一次性配对码（-Action pair 用）：脚本自己去换 apikey 并写进 workdir，不经过命令行历史。
    [string]$PairCode = "",
    [string]$Cli = "claude",
    [string]$BaseUrl = "__BASE_URL__",
    [string]$Notes = "",
    [string]$AgentId = "",
    # 单 run 兜底超时秒数（0 = 未指定）：正常由平台按 agent 角色下发 run_timeout_seconds，
    # 这里只是老平台 / 离线排查时的兜底。900 = 交易档位（与 listener 默认一致）；
    # 研究 / 复盘角色由平台下发 3600–7200，改角色档位不用重装本机。
    [int]$RunTimeout = 0,
    # 强制要求 -BaseUrl 为 https://：拒绝明文 http（默认只告警，不打断内网 http 部署）
    [switch]$RequireHttps,
    [ValidateSet("pair", "install", "update", "status", "uninstall")]
    [string]$Action = "install"
)

# 注意：不要用 "Stop"——schtasks 查不到任务时会往 stderr 写，Stop 会把它当成致命错误直接中断，
# 于是「第一次安装」必然失败。要停的地方显式 throw，命令本身用 -ErrorAction Stop。
$ErrorActionPreference = "Continue"
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch {}

function Say([string]$Text, [string]$Color = "Gray") { Write-Host $Text -ForegroundColor $Color }
function Section([string]$Text) { Write-Host ""; Write-Host "== $Text ==" -ForegroundColor Cyan }
# listener 2.0：安装/重装成功后打印迁移边界。工作区同步只接回「已上传」的
# AGENTS.md / SOUL.md / ROLE.md / MEMORY.md / 合规 memory 文件与服务端会话摘要；本地自建资产
# 不自动迁移，必须让用户看见，否则换机时会在不知情的情况下丢东西。
function Show-MigrationNotice {
    Say ""
    Say "换机 / 重装提示（listener 2.0）：" "Yellow"
    Say "  会接回：已上传的 AGENTS.md / SOUL.md / ROLE.md / MEMORY.md / 合规 memory 文件 + 服务端会话摘要（服务端优先，新模板不覆盖）"
    Say "  不会迁移：tools/ 下的自建脚本、自建 Skill、runs/、outputs/、程序依赖、CLI 原生会话"
    Say "  要保留的本地资产请自己带走；备份留档在 memory/archive/，不进普通记忆索引与场景召回"
}

function Assert-BaseUrl([string]$Url, [switch]$RequireHttps) {
    # 校验 -BaseUrl：只接受 http(s)://host[:port][/safe/path]，拒绝 userinfo（@）、
    # 空白/控制字符/引号/反斜杠、查询串/片段与路径穿越。
    if (-not $Url) { throw "-BaseUrl 不能为空" }
    if ($Url -match '[\s"''`\\]' -or $Url -match '[\x00-\x1f]') {
        throw "-BaseUrl 含非法字符（空白/控制字符/引号/反斜杠）：$Url"
    }
    if ($Url -match '@') { throw "-BaseUrl 不能包含 @（userinfo）：$Url" }
    if ($Url -match '\.\.') { throw "-BaseUrl 不能包含路径穿越 ..：$Url" }
    $uri = $null
    if (-not [Uri]::TryCreate($Url, [UriKind]::Absolute, [ref]$uri)) {
        throw "-BaseUrl 不是合法 URL：$Url"
    }
    if ($uri.Scheme -notin @('http', 'https')) {
        throw "-BaseUrl 只支持 http:// 或 https://：$Url"
    }
    if ($uri.UserInfo) { throw "-BaseUrl 不能包含 userinfo：$Url" }
    if (-not $uri.Host) { throw "-BaseUrl 缺少主机名：$Url" }
    if ([Uri]::CheckHostName($uri.Host) -eq [UriHostNameType]::Unknown) {
        throw "-BaseUrl 主机名非法：$Url"
    }
    if ($uri.Query -or $uri.Fragment) {
        throw "-BaseUrl 不能包含查询串或片段：$Url"
    }
    if ($uri.AbsolutePath -and ($uri.AbsolutePath -notmatch '^/[A-Za-z0-9._~/-]*$')) {
        throw "-BaseUrl 路径非法：$Url"
    }
    $normalized = $Url.TrimEnd('/')
    # scheme 统一小写：HTTP:// 与 http:// 走同一条判断，否则 -RequireHttps 会被大小写绕过。
    $scheme = $uri.Scheme.ToLowerInvariant()
    $normalized = $scheme + $normalized.Substring($uri.Scheme.Length)
    if ($scheme -eq 'http') {
        Say "警告：使用明文 http（$normalized），安装脚本与凭据可能被中间人篡改；生产环境请启用 HTTPS（见 docs/deployment.md）" "Yellow"
        if ($RequireHttps) {
            throw "已指定 -RequireHttps：拒绝明文 http 地址 $normalized"
        }
    }
    return $normalized
}

function Assert-Version([string]$Version) {
    # 版本号直接拼进 pkg\<version>\ 与下载 URL：只接受 x.y.z 三段数字。
    if (-not $Version) { throw "运行包版本号为空，拒绝安装" }
    if ($Version.Length -gt 24 -or $Version -notmatch '\A\d{1,4}\.\d{1,4}\.\d{1,4}\z') {
        throw "运行包版本号非法（只允许 x.y.z 三段数字）：$Version"
    }
    return $Version
}

function Read-ManifestData([object]$Manifest, [string]$Version) {
    # 从 /api/v1/listener/package/manifest 响应取 data；缺失/版本不一致 fail closed。
    $data = $null
    if ($Manifest -and $Manifest.data) { $data = $Manifest.data }
    elseif ($Manifest -and $Manifest.sha256) { $data = $Manifest }
    if (-not $data) { throw "运行包校验和不匹配：拿不到校验和清单，拒绝解压" }
    if ($Version -and ([string]$data.version -ne $Version)) {
        throw "运行包校验和不匹配：清单版本 $($data.version) 与目标版本 $Version 不一致，拒绝解压"
    }
    return $data
}

function Get-ManifestSha256([object]$Manifest, [string]$Version) {
    $data = Read-ManifestData $Manifest $Version
    $sha = [string]$data.sha256
    if ($sha -notmatch '\A[0-9a-fA-F]{64}\z') {
        throw "运行包校验和不匹配：清单摘要格式异常，拒绝解压"
    }
    return $sha.ToLower()
}

function Get-ManifestSize([object]$Manifest, [string]$Version) {
    $data = Read-ManifestData $Manifest $Version
    $size = $data.size
    if (-not ($size -is [int] -or $size -is [long]) -or $size -le 0) {
        throw "运行包校验和不匹配：清单大小格式异常，拒绝解压"
    }
    return [long]$size
}

function Assert-PackageSize([string]$Path, [long]$Expected) {
    if (-not (Test-Path -LiteralPath $Path)) { throw "运行包校验和不匹配：文件不存在 $Path" }
    $actual = (Get-Item -LiteralPath $Path).Length
    if ($actual -ne $Expected) {
        throw "运行包校验和不匹配：清单大小 $Expected，实际 $actual（运行包可能被截断或替换，拒绝解压）"
    }
}

function Assert-PackageSha256([string]$Path, [string]$Expected) {
    if (-not (Test-Path -LiteralPath $Path)) { throw "运行包校验和不匹配：文件不存在 $Path" }
    if ($Expected -notmatch '\A[0-9a-fA-F]{64}\z') { throw "运行包校验和不匹配：摘要格式异常" }
    $actual = (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLower()
    if ($actual -ne $Expected.ToLower()) {
        throw "运行包校验和不匹配：期望 $($Expected.ToLower())，实际 $actual（运行包可能被篡改，拒绝解压）"
    }
}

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

function ConvertTo-HeartbeatTime([object]$Value) {
    # 心跳时间按时间偏移换算成实际瞬间再比较，不能拿字符串字典序比（+08:00 与 Z 混用会错）。
    if ($null -eq $Value) { return $null }
    if ($Value -is [DateTimeOffset]) { return $Value }
    if ($Value -is [DateTime]) {
        if ($Value.Kind -eq [DateTimeKind]::Unspecified) {
            return [DateTimeOffset]::new($Value, [TimeSpan]::Zero)
        }
        return [DateTimeOffset]$Value
    }
    $text = ([string]$Value).Trim()
    if (-not $text) { return $null }
    $parsed = [DateTimeOffset]::MinValue
    $styles = [System.Globalization.DateTimeStyles]::AllowWhiteSpaces -bor [System.Globalization.DateTimeStyles]::AssumeUniversal
    if ([DateTimeOffset]::TryParse($text, [System.Globalization.CultureInfo]::InvariantCulture, $styles, [ref]$parsed)) {
        return $parsed
    }
    return $null
}

function Test-HeartbeatAfter([object]$Status, [string]$After = "") {
    # 首装允许空基线，但仍要求服务端给出可解析的心跳时间；重装必须严格晚于停止旧实例后的水位。
    # 只有空串是「首装无水位」；空白串、非法基线一律拒绝，不能退化成任意心跳通过。
    if (-not $Status -or -not $Status.data) { return $false }
    $candidate = ConvertTo-HeartbeatTime $Status.data.last_seen_at
    if ($null -eq $candidate) { return $false }
    if ($After -eq "") { return $true }
    $baseline = ConvertTo-HeartbeatTime $After
    if ($null -eq $baseline) { return $false }
    return ($candidate.UtcDateTime.Ticks -gt $baseline.UtcDateTime.Ticks)
}

function Read-BaselineLastSeen([bool]$Reinstall) {
    # 必须在停止旧实例之后、启动新实例之前取水位。
    # 只有一次成功的权威响应明确返回 null/缺字段/空串（确认该 agent 从未有在线记录）才算空水位；
    # 请求失败、畸形响应、时间不可解析一律重试 3 次后中止。不能因为本机看起来是「首次安装」
    # 就降级成空水位：服务端可能仍有另一台机器/旧实例的在线心跳，空水位会让任意旧心跳通过验证，
    # 新机就会在自身实例没连上的情况下假报安装成功。
    $scope = if ($Reinstall) { "重装" } else { "首次安装" }
    $attempts = 0
    while ($true) {
        $status = Get-AgentStatus
        $reason = "服务端状态不可用"
        if ($status -and $status.data) {
            $raw = $status.data.last_seen_at
            if ($null -eq $raw) { return "" }
            if ($raw -is [string]) {
                # 服务端无心跳时输出 null；空串沿用「已确认无历史」。空白串/非法时间属于畸形响应，
                # 不能当「无历史」放行（否则重装时旧心跳仍在 TTL 内会被误认）。
                if ($raw -eq "") { return "" }
                $text = $raw.Trim()
                if ($text -and ($null -ne (ConvertTo-HeartbeatTime $text))) { return $text }
            } else {
                # PowerShell 7 的 ConvertFrom-Json 会把 ISO 时间转成 DateTime，统一回带偏移的 ISO 串。
                $parsedRaw = ConvertTo-HeartbeatTime $raw
                if ($null -ne $parsedRaw) {
                    return $parsedRaw.ToString("o", [System.Globalization.CultureInfo]::InvariantCulture)
                }
            }
            $reason = "服务端心跳水位无法解析"
        }
        $attempts++
        if ($attempts -ge 3) {
            throw "读不到服务端心跳水位（$reason；$scope 也不能退化为「任意心跳通过」，避免把旧心跳或别的机器心跳当成本次安装）；现有 listener 已停止，重跑安装即可。日志：$LogFile"
        }
        Start-Sleep -Seconds 2
    }
}

function Convert-AgentId([string]$Value) {
    try { return [guid]::ParseExact($Value, 'D').ToString('D') }
    catch { throw "agent_id 必须是带连字符的完整 UUID" }
}

function Installed-AgentIds {
    # 只扫新布局（~/.arena/listener/agent-<id>/install.json）；老布局没有 agent_id，不能猜。
    $ids = @()
    $base = Join-Path $env:USERPROFILE ".arena\listener"
    if (Test-Path $base) {
        Get-ChildItem -Path $base -Directory -Filter "agent-*" -ErrorAction SilentlyContinue | ForEach-Object {
            $cfg = Join-Path $_.FullName "install.json"
            if (Test-Path $cfg) {
                try {
                    $data = Get-Content $cfg -Raw | ConvertFrom-Json
                    if ($data.agent_id) { $ids += Convert-AgentId $data.agent_id }
                } catch {}
            }
        }
    }
    return @($ids | Sort-Object -Unique)
}

function Read-ApiKeyFile([string]$Path) {
    # -ApiKeyFile 是推荐入口：key 只存在文件里，不经过命令行 / 进程列表 / WMI。
    if (-not (Test-Path -LiteralPath $Path)) { throw "找不到 -ApiKeyFile 指定的文件：$Path" }
    $value = (Get-Content -LiteralPath $Path -Raw -ErrorAction Stop).Trim()
    if (-not $value) { throw "-ApiKeyFile 指定的文件是空的：$Path" }
    return $value
}

function Resolve-AgentId {
    # 隔离全靠 id：能从 key / 已装实例推断就推断，推断不唯一就拒绝，绝不退回共享目录。
    if ($AgentId) { return Convert-AgentId $AgentId }
    $key = if ($ApiKeyFile) { Read-ApiKeyFile $ApiKeyFile } elseif ($ApiKey) { $ApiKey } else { "" }
    if ($key) {
        try {
            $me = Invoke-RestMethod -Uri "$BaseUrl/api/v1/agent/me" -Headers @{ Authorization = "Bearer $key" } -TimeoutSec 20 -ErrorAction Stop
            if ($me.data.agent_id) { return Convert-AgentId $me.data.agent_id }
        } catch {}
    }
    if ($env:ARENA_AGENT_ID) { return Convert-AgentId $env:ARENA_AGENT_ID }
    $ids = @(Installed-AgentIds)
    if ($ids.Count -eq 1) { return $ids[0] }
    if ($ids.Count -gt 1) {
        throw "本机装了多个 agent 实例（$($ids -join ', ')），请加 -AgentId <id> 指定要操作哪一个"
    }
    throw "缺少 -AgentId：同一台机器接多个 agent 时无法安全推断。先在平台查到 agent id，再加 -AgentId <id>"
}

function Resolve-ApiKey {
    # 唯一来源（按优先级）：-ApiKeyFile → -ApiKey → 本项目落盘的 key 文件。不读任何环境变量：
    # 同机多个 agent 时共享变量会把另一个 agent 的 key 带进来。
    if ($ApiKeyFile) { return (Read-ApiKeyFile $ApiKeyFile) }
    if ($ApiKey) { return $ApiKey }
    if (Test-Path $KeyFile) {
        $stored = (Get-Content $KeyFile -Raw).Trim()
        if ($stored) { return $stored }
    }
    return ""
}

function Assert-KeyMatchesAgent {
    if (-not $ApiKey) { return }
    $me = $null
    try {
        $me = Invoke-RestMethod -Uri "$BaseUrl/api/v1/agent/me" -Headers @{ Authorization = "Bearer $ApiKey" } -TimeoutSec 20 -ErrorAction Stop
    } catch {
        throw "无法校验 apikey 的 agent UUID，请确认服务器可连接后重试"
    }
    if ((Convert-AgentId $me.data.agent_id) -ne $AgentId) {
        throw "apikey 属于 agent $($me.data.agent_id)，与 -AgentId $AgentId 不一致；拒绝安装，避免两个 agent 互相覆盖"
    }
}

function Write-KeyFile {
    New-Item -ItemType Directory -Force -Path $WorkDir | Out-Null
    Set-Content -Path $KeyFile -Value $ApiKey -NoNewline -Encoding ascii
    # 限制到当前用户（去掉继承）；失败不中断，默认仍继承用户目录 ACL。
    try {
        $owner = whoami
        icacls $KeyFile /inheritance:r /grant:r "${owner}:(F)" | Out-Null
    } catch {
        Say "提示：key 文件权限收紧失败，仍继承用户目录 ACL：$KeyFile" "Yellow"
    }
}

function Invoke-Pair([string]$Code) {
    # 配对码换 apikey 并**当场落盘**：这是 agent 首次接入唯一一次拿到明文 key 的机会。
    # 拆成「先换、再手工把 key 粘进安装命令」就会逼用户二次导入（MCP 与 listener 各粘一遍），
    # 而明文一旦打印出来就进了模型上下文和终端历史——落盘和换码必须在同一步完成。
    if (-not $Code) { throw "缺少 -PairCode <配对码>：在平台的 agent 设置里生成" }
    Section "配对"
    try {
        $body = @{ code = $Code } | ConvertTo-Json -Compress
        $response = Invoke-RestMethod -Uri "$BaseUrl/api/v1/pairing/exchange" -Method Post `
            -ContentType "application/json" -Body $body -TimeoutSec 20 -ErrorAction Stop
    } catch {
        throw "配对失败（$BaseUrl/api/v1/pairing/exchange）：$($_.Exception.Message)。配对码 24 小时有效、一条只能用一次，过期或已用过就请 owner 重新生成"
    }
    $data = $response.data
    if (-not $data.apikey) { throw "配对失败：服务端没返回 apikey" }
    # 先定 agent 身份再写盘：key 文件路径带 agent id，猜错就会写到另一个 agent 的目录里。
    $script:AgentId = Convert-AgentId $data.agent_id
    $script:Slug    = "agent-$AgentId"
    $script:WorkDir = Join-Path (Join-Path $env:USERPROFILE ".arena-runs") $Slug
    $script:KeyFile = Join-Path $WorkDir "api-key"
    $script:ApiKey  = $data.apikey
    Write-KeyFile
    Say "已配对：agent=$($data.agent_name) id=$AgentId" "Green"
    Say "apikey 已写入 $KeyFile（仅当前用户可读），不需要再手工导入。"
    Say "MCP 配置从文件读 key（示例，按你的客户端换写法）："
    Say ('  claude mcp add --transport http arena-agent-{0} {1}/mcp --header "Authorization: Bearer $(Get-Content ''{2}'' -Raw).Trim()"' -f $AgentId, $BaseUrl, $KeyFile)
    Say "下一步：.\install-listener.ps1 -Cli <cli> -AgentId $AgentId"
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

function Test-CommandLineHasPath([string]$CommandLine, [string]$Path) {
    # 路径前后必须是分隔符/引号/行尾：`*$Path*` 会让 agent-d51d9b8e-4a3b-4733-9f2c-000000000003 匹配 agent-d51d9b8e-4a3b-4733-9f2c-00000000001e
    # （前缀关系），把别的 agent 的进程当成自己的——安装时报健康、卸载时误杀。
    if (-not $CommandLine -or -not $Path) { return $false }
    $boundary = '(^|[\s"/\\])' + [regex]::Escape($Path) + '($|[\s"/\\])'
    return [bool]($CommandLine -match $boundary)
}

function Get-ListenerProcs([string]$Work) {
    # venv 的 python.exe 只是 launcher，真正跑起来的进程命令行包含该 agent 的 --api-key-file，
    # 不含安装根目录，所以要两个特征都认；两边都按路径边界匹配，别被 agent-d51d9b8e-4a3b-4733-9f2c-00000000001e 骗到。
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object {
            $_.CommandLine -like "*run_listener.py*" -and
            ((Test-CommandLineHasPath $_.CommandLine $Root) -or
             ($Work -and (Test-CommandLineHasPath $_.CommandLine $Work)))
        }
}

function Get-SupervisorProcs([string]$Run) {
    # run.cmd 的 cmd.exe 守护循环不在 python 进程列表里；崩溃重试的 5 秒窗口内 python 可能不在，
    # 只查 python 会把已有 Listener 误判成首次安装。命令行继续按路径边界匹配，避免误认别的 agent。
    Get-CimInstance Win32_Process -Filter "Name='cmd.exe'" -ErrorAction SilentlyContinue |
        Where-Object { Test-CommandLineHasPath $_.CommandLine $Run }
}

function Test-ExistingListener {
    # 「确证首次安装」：四类本机标记都没有。install.json 按文件存在判定（与 POSIX [ -f ] 对齐，
    # 不依赖内容是否为真值）；计划任务已注册、cmd 守护循环还在、python 还在跑都算已有实例。
    if (Test-Path $InstallFile) { return $true }
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) { return $true }
    if (@(Get-SupervisorProcs $RunScript).Count -gt 0) { return $true }
    if (@(Get-ListenerProcs -Work $WorkDir).Count -gt 0) { return $true }
    return $false
}

function Stop-Listener([int]$WaitSeconds = 10) {
    # 用 ScheduledTasks 模块而不是 schtasks.exe：后者传 /TR 时要手工拼嵌套引号，
    # 在 PowerShell 里极易把 /SC 吞进参数值（实测报 "Mandatory option 'sc' is missing"）。
    Stop-ScheduledTask   -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    # 只停任务不够：python 可能是残留孤儿，且任务会被系统当成「仍在运行」而跳过下次启动。
    # 先杀守护循环的 cmd.exe（它不在 python 列表里，漏了就一直在旧目录里反复拉起进程），
    # 再杀 python；顺序反了会被循环立刻补一个回来。
    # taskkill 返回不代表进程已经消失：读服务端水位前必须有界等待并确认它们都退出，
    # 否则旧实例的在途心跳会越过水位，或残留进程占着单实例锁让新实例起不来。
    $deadline = (Get-Date).AddSeconds($WaitSeconds)
    while ($true) {
        $remaining = @()
        $remaining += @(Get-SupervisorProcs $RunScript)
        $remaining += @(Get-ListenerProcs -Work $WorkDir)
        if ($remaining.Count -eq 0) { return }
        foreach ($proc in $remaining) {
            taskkill /F /T /PID $proc.ProcessId 2>$null | Out-Null
        }
        if ((Get-Date) -ge $deadline) {
            # 超时前最后确认一次：可能刚退出
            $still = @()
            $still += @(Get-SupervisorProcs $RunScript)
            $still += @(Get-ListenerProcs -Work $WorkDir)
            if ($still.Count -eq 0) { return }
            $pids = @($still | ForEach-Object { $_.ProcessId }) -join ', '
            throw "停止旧 Listener 超时（${WaitSeconds}s）：仍有进程未退出（PID: $pids）。为避免旧心跳被当成本次新心跳，已中止安装；请手工结束进程后重跑"
        }
        Start-Sleep -Seconds 1
    }
}

function Install-Package([string]$Version) {
    $Version = Assert-Version $Version
    $target = Join-Path $PkgRoot $Version
    if (Test-Path $target) { Remove-Item -Recurse -Force $target }
    New-Item -ItemType Directory -Force -Path $target | Out-Null
    $zip = Join-Path $env:TEMP "arena-listener-$Version.zip"
    Say "下载运行包 v$Version ..."
    Invoke-WebRequest -Uri "$BaseUrl/api/v1/listener/package" -OutFile $zip -TimeoutSec 120 -ErrorAction Stop
    $manifest = $null
    try {
        $manifest = Invoke-RestMethod -Uri "$BaseUrl/api/v1/listener/package/manifest" -TimeoutSec 20 -ErrorAction Stop
    } catch {
        Remove-Item $zip -Force -ErrorAction SilentlyContinue
        Remove-Item -Recurse -Force $target -ErrorAction SilentlyContinue
        throw "运行包校验和不匹配：拿不到校验和清单（$BaseUrl/api/v1/listener/package/manifest），拒绝解压"
    }
    try {
        $expectedSize = Get-ManifestSize $manifest $Version
        $expected = Get-ManifestSha256 $manifest $Version
        Assert-PackageSize $zip $expectedSize
        Assert-PackageSha256 $zip $expected
    } catch {
        Remove-Item $zip -Force -ErrorAction SilentlyContinue
        Remove-Item -Recurse -Force $target -ErrorAction SilentlyContinue
        throw
    }
    Say "运行包 sha256 校验通过：$expected"
    Expand-Archive -Path $zip -DestinationPath $target -Force -ErrorAction Stop
    Remove-Item $zip -Force
    Set-Content -Path (Join-Path $Root "current.txt") -Value $Version -Encoding ascii
    return $target
}

function Ensure-Venv([string]$Python, [string]$PackageDir = "") {
    # 用 pyvenv.cfg 判断环境是否完整：只判 python.exe 会把上次残留的半成品当成好的，
    # 接着 pip 报 "No pyvenv.cfg file"。
    $cfg = Join-Path $Venv "pyvenv.cfg"
    if (-not (Test-Path $cfg)) {
        if (Test-Path $Venv) { Remove-Item -Recurse -Force $Venv -ErrorAction SilentlyContinue }
        Say "创建独立环境 $Venv ..."
        & $Python -m venv $Venv
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path $cfg)) { throw "创建虚拟环境失败（$Python -m venv）" }
    }
    # 依赖以运行包自带的 requirements.txt 为唯一来源：硬编码包名会在新增依赖
    # （如 #552 的 PyYAML）时漏装，2.2.9 升级后所有 Listener 启动即崩。
    # tzdata 也必须在清单里：time.py 在 import 时 ZoneInfo("Asia/Shanghai")，Windows 没有系统时区库。
    $requirements = Join-Path $PackageDir "requirements.txt"
    if (-not (Test-Path $requirements)) { throw "运行包缺少 requirements.txt：$requirements" }
    Say "安装运行包依赖（requirements.txt）..."
    & $VenvPy -m pip install --quiet --disable-pip-version-check -r $requirements
    if ($LASTEXITCODE -ne 0) { throw "pip install -r requirements.txt 失败" }
}

function Assert-PackageImports([string]$PackageDir) {
    # 0.7.0 的包少了 app/shared/kernel/capabilities.py：进程能起、心跳能发，第一次唤醒
    # import prompt 才崩——「已连上」根本管不到这种「能启动但 import 失败」。启动前把运行包
    # 核心模块真 import 一遍，坏了当场回滚，不让用户去翻日志。
    # transport 会把 acp/dsh_config 及其第三方依赖（PyYAML）一起带进来，覆盖 claude/codex/dsh 三条路径。
    Say "运行包 import 自检 ..."
    Push-Location $PackageDir
    try {
        $output = & $VenvPy -c "import app.agent.listener.__main__, app.agent.listener.daemon, app.agent.listener.prompt, app.agent.listener.transport, app.agent.listener.acp.dsh_config, app.shared.kernel.capabilities" 2>&1
        $code = $LASTEXITCODE
    } finally {
        Pop-Location
    }
    if ($code -ne 0) {
        $output | ForEach-Object { Say "  $_" "Red" }
        throw "运行包不完整：核心模块 import 失败（退出码 $code）"
    }
}

function Write-RunScript {
    # 运行包解压在 pkg\<version>\ 下，current.txt 记着用哪一版。
    # 版本和目录都必须在「循环里」读：自更新只改 current.txt，而循环是同一进程反复拉起
    # python，cd 放在循环外就会一直跑安装时那一版（实测：更新写成功、进程始终是旧版）。
    $notesArg = if ($Notes) { " --notes `"$Notes`"" } else { "" }
    $body = @(
        "@echo off",
        "chcp 65001 >nul",
        "set PYTHONUTF8=1",
        "set PYTHONIOENCODING=utf-8",
        # 守护循环：自更新（75）和崩溃（非 0）都要拉起来，计划任务的 RestartCount 对普通进程
        # 退出不生效，把重试放在这里才跨机器一致。0 正常停、2 已有实例、77 凭据/文件问题 才真停。
        ":loop",
        # current.txt 缺失/为空时不能直接 `set /p`：ARENA_VER 留空后 `cd /d pkg\` 反而成功，
        # 入口不在 pkg 根下 → exit 2 被当永久停（正确性评审 P3-2）。与 POSIX 循环同构：
        # 记日志、5 秒重试。先清空变量，避免上一轮的版本号残留骗过空文件检查。
        "if not exist `"$Root\current.txt`" (",
        "  echo [%DATE% %TIME%] 找不到 $Root\current.txt，5 秒后重试 >> `"$LogFile`"",
        "  timeout /t 5 /nobreak >nul",
        "  goto loop",
        ")",
        "set `"ARENA_VER=`"",
        "set /p ARENA_VER=<`"$Root\current.txt`"",
        "if not defined ARENA_VER (",
        "  echo [%DATE% %TIME%] $Root\current.txt 为空，5 秒后重试 >> `"$LogFile`"",
        "  timeout /t 5 /nobreak >nul",
        "  goto loop",
        ")",
        "cd /d `"$PkgRoot\%ARENA_VER%`" || (timeout /t 5 /nobreak >nul & goto loop)",
        # key 文件被删/没落盘时立刻停：绝不退回共享环境变量（那可能是另一个 agent 的 key）
        "if not exist `"$KeyFile`" (",
        "  echo [%DATE% %TIME%] 找不到 apikey 文件：$KeyFile >> `"$LogFile`"",
        "  exit /b 77",
        ")",
        # 每次拉起记一行版本、agent 与目录：更新完还在跑旧版/两个 agent 抢同一个 workdir，日志能直接定位
        "echo [%DATE% %TIME%] listener version %ARENA_VER% agent $AgentId dir %CD% >> `"$LogFile`"",
        "`"$VenvPy`" run_listener.py --base-url $BaseUrl --cli $Cli --api-key-file `"$KeyFile`" --agent-id $AgentId$notesArg --run-timeout $RunTimeout --workdir `"$WorkRoot`" >> `"$LogFile`" 2>&1",
        "set RC=%ERRORLEVEL%",
        "if `"%RC%`"==`"0`" goto :done",
        "if `"%RC%`"==`"2`" goto :done",
        "if `"%RC%`"==`"77`" goto :done",
        "timeout /t 5 /nobreak >nul",
        "goto loop",
        ":done"
    ) -join "`r`n"
    Set-Content -Path $RunScript -Value $body -Encoding ascii
}

function Write-LauncherScript {
    # 计划任务的 -Hidden 只隐藏任务计划程序里的条目，任务拉起的 cmd.exe 仍有可见窗口
    # （Windows 11 实测：user32 枚举得到 PseudoConsoleWindow）。所以用 wscript 以窗口
    # 样式 0（隐藏）拉起 run.cmd；第三个参数 True = 等它结束并回传退出码，
    # RestartCount 依赖的「任务失败」语义不变。
    # 必须写成 UTF-16（-Encoding Unicode）：wscript 不认无 BOM 的 UTF-8，中文路径会乱码。
    $vbs = @"
' 由 ashare-arena listener 安装器生成：隐藏窗口并等待 run.cmd 结束
Set sh = CreateObject("WScript.Shell")
rc = sh.Run("cmd.exe /c ""$RunScript""", 0, True)
WScript.Quit rc
"@
    Set-Content -Path $Launcher -Value $vbs -Encoding Unicode
}

function Wait-Online([int]$Seconds = 60, [string]$Expect = "", [string]$After = "") {
    # 必须同时满足版本：上一个实例的在线状态有 90 秒 TTL，只看 online 会把旧实例当成新的连上了。
    # 也校验 agent_id：两个 agent 同时装时，别把另一个实例的心跳当成自己的。
    # 同版本重装还必须比对停止旧实例后读到的服务端心跳水位：旧心跳在线也会满足版本/身份条件。
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        $status = Get-AgentStatus
        if ($status -and $status.data -and $status.data.online -and
            [string]$status.data.agent_id -eq $AgentId -and
            (-not $Expect -or $status.data.listener_version -eq $Expect) -and
            (Test-HeartbeatAfter -Status $status -After $After)) { return $status.data }
        Start-Sleep -Seconds 3
    }
    return $null
}

function Invoke-Install([bool]$IsUpdate) {
    $script:ApiKey = Resolve-ApiKey
    if (-not $ApiKey) {
        throw "缺少 apikey。推荐：把 key 写进一个文件，加 -ApiKeyFile <path>（key 不进命令行）；也可用 -ApiKey <apikey>（不推荐，明文会进命令行与进程列表）；或写进 $KeyFile（权限 600）"
    }
    Assert-KeyMatchesAgent
    # 兜底档位（平台按角色下发 run_timeout_seconds 覆盖它）：落到 run.cmd，记进 install.json，
    # 这样 -Action update 不传 -RunTimeout 时也不会把它退回 900
    $local = Read-Install
    # 本机是否已有 Listener（install.json 任意内容、计划任务、cmd 守护循环、python 进程）
    # 只用于失败提示；水位是否为空由服务端权威响应决定，不靠本机标记。
    $reinstall = Test-ExistingListener
    if ($RunTimeout -le 0 -and $local -and $local.run_timeout) {
        $RunTimeout = [int]$local.run_timeout
    }
    if ($RunTimeout -le 0) { $RunTimeout = 900 }
    Section "环境"
    Say "agent id: $AgentId"
    Say "单 run 兜底超时: ${RunTimeout}s（平台按角色档位下发时以平台为准）"
    # 先把旧实例停掉：它占着 venv 和日志文件，会让下面的清理/重建半途失败
    Stop-Listener
    $python = Find-Python
    Say "python: $python"
    $remote = Get-Remote
    $version = Assert-Version ([string]$remote.data.version)
    Say "服务器版本: v$version"

    Section "运行包"
    $pkg = Install-Package $version
    Say "已解压到 $pkg"

    Section "依赖"
    Ensure-Venv $python $pkg

    Section "自检"
    Assert-PackageImports $pkg

    Section "自启"
    Stop-Listener
    try {
        $baselineLastSeen = Read-BaselineLastSeen $reinstall
    } catch {
        Say $_.Exception.Message "Red"
        throw
    }
    New-Item -ItemType Directory -Force -Path $WorkDir | Out-Null
    Write-KeyFile
    Write-RunScript
    Write-LauncherScript
    # cmd.exe /c run.cmd 这一层保留，只是改由 wscript 以隐藏窗口拉起
    $action  = New-ScheduledTaskAction -Execute "wscript.exe" -Argument "//B //Nologo `"$Launcher`""
    $trigger = New-ScheduledTaskTrigger -AtLogOn
    # 自更新后 listener 以 75 退出，靠这里的重启策略把新版本拉起来；时限设为 0（不限）
    # 否则默认 72 小时会把常驻进程砍掉。
    # -Hidden：任务计划程序界面里不显示（隐藏控制台窗口还得靠上面的 wscript 垫片）。
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries -RestartCount 3 `
        -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -Hidden
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
        -Settings $settings -RunLevel Limited -Force -ErrorAction Stop | Out-Null
    Start-ScheduledTask -TaskName $TaskName -ErrorAction Stop

    Section "验证"
    $status = Wait-Online 60 $remote.data.version $baselineLastSeen
    if (-not $status) {
        Stop-Listener
        Say "没连上服务端。日志：$LogFile" "Red"
        if (Test-Path $LogFile) { Get-Content $LogFile -Tail 20 }
        throw "安装失败（已回滚）"
    }
    # 心跳先于崩溃也会满足 Wait-Online（在线状态有 90 秒 TTL，0.7.0 正是这样骗过安装器）：
    # 再确认一次进程真的还活着。
    if (@(Get-ListenerProcs -Work $WorkDir).Count -eq 0) {
        Stop-Listener
        Say "进程起来后立刻退出了。日志：$LogFile" "Red"
        if (Test-Path $LogFile) { Get-Content $LogFile -Tail 20 }
        throw "安装失败（已回滚）"
    }

    @{
        version      = $remote.data.version
        cli          = $Cli
        base_url     = $BaseUrl
        agent_id     = $AgentId
        workdir      = $WorkDir
        key_file     = $KeyFile
        task_name    = $TaskName
        notes        = $Notes
        run_timeout  = $RunTimeout
        installed_at = (Get-Date).ToString("o")
    } | ConvertTo-Json | Set-Content -Path $InstallFile -Encoding utf8

    Say "已连上：agent=$($status.agent_name) id=$AgentId v$($status.listener_version)" "Green"
    Say "开机自启已注册（任务计划 $TaskName）；日志 $LogFile"
    Say "apikey 文件：$KeyFile（已限制为当前用户）"
    Show-MigrationNotice
}

function Show-Status {
    Section "本机"
    $script:ApiKey = Resolve-ApiKey
    $local = Read-Install
    Say "agent id: $AgentId"
    Say "apikey 文件: $KeyFile"
    if ($local) {
        Say "安装版本: v$($local.version)  cli=$($local.cli)  at=$($local.installed_at)"
        if ($local.run_timeout) { Say "单 run 兜底超时: $($local.run_timeout)s（实际以平台下发档位为准）" }
    } else {
        Say "本机没有安装记录（$InstallFile）" "Yellow"
    }
    $remote = Get-Remote
    Say "服务器版本: v$($remote.data.version)"
    if ($local -and $local.version -ne $remote.data.version) {
        Say "可以更新：.\install.ps1 -Action update -AgentId $AgentId" "Yellow"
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
        Say "查不到（没有可用 apikey，或 key 无效）" "Yellow"
    } else {
        $data = $status.data
        $color = if ($data.online) { "Green" } else { "Red" }
        Say ("agent={0}(id={1})  在线={2}  版本=v{3}  上次心跳={4}" -f $data.agent_name, $data.agent_id, $data.online, $data.listener_version, $data.last_seen_at) $color
        if ($data.outdated) { Say "该 listener 落后于服务器（最新 v$($data.latest_version)），建议 -Action update -AgentId $AgentId" "Yellow" }
        if ($data.missing_capabilities -and $data.missing_capabilities.Count -gt 0) {
            Say ("缺少能力: " + ($data.missing_capabilities -join ", ")) "Yellow"
        }
    }

    if (Test-Path $LogFile) {
        Section "日志（末尾 10 行）"
        Get-Content $LogFile -Tail 10
    }
}

# 任何网络动作之前先校验 BaseUrl（非法直接抛错退出；明文 http 告警，-RequireHttps 时拒绝）。
$BaseUrl = Assert-BaseUrl $BaseUrl -RequireHttps:$RequireHttps

# 配对必须排在解析 agent id 之前：这时候本机还没有 key，agent id 正是换码响应里带回来的。
if ($Action -eq "pair") {
    Invoke-Pair $PairCode
    exit 0
}

$AgentId     = Resolve-AgentId
$Slug        = "agent-$AgentId"
$Root        = Join-Path $env:USERPROFILE ".arena\listener\$Slug"
$PkgRoot     = Join-Path $Root "pkg"
$Venv        = Join-Path $Root "venv"
$VenvPy      = Join-Path $Venv "Scripts\python.exe"
$RunScript   = Join-Path $Root "run.cmd"
$Launcher    = Join-Path $Root "launch.vbs"
$LogFile     = Join-Path $Root "listener.log"
$InstallFile = Join-Path $Root "install.json"
$TaskName    = "ArenaAgentListener-$AgentId"
$WorkRoot    = Join-Path $env:USERPROFILE ".arena-runs"
$WorkDir     = Join-Path $WorkRoot $Slug
$KeyFile     = Join-Path $WorkDir "api-key"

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
        Say "已停止并删除计划任务 $TaskName；日志保留在 $LogFile"
        Say "apikey 文件保留在 $KeyFile（确认不再使用后手工删除）"
    }
}
'''

SH = r'''#!/bin/sh
# Arena Listener 一键安装（macOS / Linux）
#   pair    : sh install.sh --action pair --pair-code pair_xxx        # 配对码换 apikey 并**当场落盘**，打印 agent id
#   install : sh install.sh --cli claude --agent-id d51d9b8e-4a3b-4733-9f2c-000000000003
#   status  : sh install.sh --action status --agent-id d51d9b8e-4a3b-4733-9f2c-000000000003
#   update  : sh install.sh --action update --agent-id d51d9b8e-4a3b-4733-9f2c-000000000003
#   timeout : sh install.sh --agent-id d51d9b8e-4a3b-4733-9f2c-000000000003 --run-timeout 3600   # 单 run 兜底超时（可选）
#   https   : 加 --require-https 强制拒绝明文 http 的 --base-url（默认仅警告；生产应启用 HTTPS）
#
# 运行包下载后先取 /api/v1/listener/package/manifest 的 sha256 校验，不匹配或拿不到就拒绝解压。
#
# apikey 来源：--action pair 自动写盘；已经拿到 key 的话也可以手工给（同时给时 --api-key-file 优先）：
#   --api-key-file <path>  推荐：key 只存在文件里，不进命令行 / 进程列表
#   --api-key <apikey>     不推荐：明文会留在命令行、shell 历史与 ps 输出里
#
# apikey 落盘在 ~/.arena-runs/agent-<id>/api-key（0600）；安装目录、systemd 单元都带 agent id。
# 同一台机器接多个 agent 时必须给 --agent-id（或先设 ARENA_AGENT_ID），否则拒绝安装。
set -eu

API_KEY=""
API_KEY_FILE=""
PAIR_CODE=""
AGENT_ID="${ARENA_AGENT_ID:-}"
CLI="claude"
BASE_URL="__BASE_URL__"
REQUIRE_HTTPS="0"
NOTES=""
ACTION="install"
# 单 run 兜底超时（0 / 空 = 未指定）：正常由平台按角色下发 run_timeout_seconds 覆盖它。
# 900 = 交易档位；研究 / 复盘由平台下发 3600–7200，改角色档位不用重装本机。
RUN_TIMEOUT=""

while [ $# -gt 0 ]; do
  case "$1" in
    --api-key) API_KEY="$2"; shift 2 ;;
    --api-key-file) API_KEY_FILE="$2"; shift 2 ;;
    --pair-code) PAIR_CODE="$2"; shift 2 ;;
    --cli) CLI="$2"; shift 2 ;;
    --base-url) BASE_URL="$2"; shift 2 ;;
    --require-https) REQUIRE_HTTPS="1"; shift ;;
    --notes) NOTES="$2"; shift 2 ;;
    --agent-id) AGENT_ID="$2"; shift 2 ;;
    --run-timeout) RUN_TIMEOUT="$2"; shift 2 ;;
    --action) ACTION="$2"; shift 2 ;;
    *) echo "未知参数: $1"; exit 2 ;;
  esac
done

# --api-key-file 优先于 --api-key；显式给了文件却读不到就直接停，不静默退回。
if [ -n "$API_KEY_FILE" ]; then
  if [ ! -f "$API_KEY_FILE" ]; then
    echo "找不到 --api-key-file 指定的文件：$API_KEY_FILE" >&2
    exit 2
  fi
  API_KEY="$(tr -d '\r\n' < "$API_KEY_FILE")"
  if [ -z "$API_KEY" ]; then
    echo "--api-key-file 指定的文件是空的：$API_KEY_FILE" >&2
    exit 2
  fi
fi

say()  { printf '%s\n' "$*"; }
section() { printf '\n== %s ==\n' "$*"; }
# listener 2.0：安装/重装成功后打印迁移边界。工作区同步只接回「已上传」的
# AGENTS.md / SOUL.md / ROLE.md / MEMORY.md / 合规 memory 文件与服务端会话摘要；本地自建资产
# 不自动迁移，必须让用户看见，否则换机时会在不知情的情况下丢东西。
print_migration_notice() {
  say ""
  say "换机 / 重装提示（listener 2.0）："
  say "  会接回：已上传的 AGENTS.md / SOUL.md / ROLE.md / MEMORY.md / 合规 memory 文件 + 服务端会话摘要（服务端优先，新模板不覆盖）"
  say "  不会迁移：tools/ 下的自建脚本、自建 Skill、runs/、outputs/、程序依赖、CLI 原生会话"
  say "  要保留的本地资产请自己带走；备份留档在 memory/archive/，不进普通记忆索引与场景召回"
}

validate_base_url() {
  # 校验并规范化 --base-url：只接受 http(s)://host[:port][/safe/path]；
  # 拒绝 userinfo（@）、空白/控制字符/引号/反斜杠、查询串/片段与路径穿越。
  url="$1"
  [ -n "$url" ] || { echo "--base-url 不能为空" >&2; exit 2; }
  normalized=$("$PYTHON" -c 'import ipaddress, re, sys
from urllib.parse import urlsplit

raw = sys.argv[1]

def fail(msg):
    sys.stderr.write("--base-url 非法（" + msg + "）：" + raw + "\n")
    raise SystemExit(2)

if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
    fail("不能包含空白或控制字符")
for code in (34, 39, 96, 92):
    if chr(code) in raw:
        fail("不能包含引号或反斜杠")
if "@" in raw:
    fail("不能包含 @（userinfo）")
if ".." in raw:
    fail("不能包含路径穿越 ..")
try:
    parts = urlsplit(raw)
except ValueError:
    fail("无法解析")
if parts.scheme not in ("http", "https"):
    fail("只支持 http:// 或 https://")
if parts.username is not None or parts.password is not None:
    fail("不能包含 userinfo")
if parts.query or parts.fragment:
    fail("不能包含查询串或片段")
host = parts.hostname or ""
if not host:
    fail("缺少主机名")
if ":" in host:
    try:
        ipaddress.IPv6Address(host)
    except ValueError:
        fail("主机名非法")
else:
    labels = host.split(".")
    if len(host) > 253 or any(
        not re.fullmatch(r"[a-z0-9-]{1,63}", label)
        or label.startswith("-")
        or label.endswith("-")
        for label in labels
    ):
        fail("主机名非法")
try:
    port = parts.port
except ValueError:
    fail("端口非法")
if port is not None and not (1 <= port <= 65535):
    fail("端口非法")
if parts.path and parts.path != "/" and not re.fullmatch(r"/[A-Za-z0-9._~/-]*", parts.path):
    fail("路径含非法字符")
# scheme 统一小写：HTTP:// 与 http:// 走同一条判断，否则 --require-https 会被大小写绕过。
scheme = parts.scheme.lower()
print(scheme + raw[len(parts.scheme):].rstrip("/"))' "$url") || exit 2
  case "$normalized" in
    https://*) ;;
    http://*)
      echo "警告：使用明文 http（$normalized），安装脚本与凭据可能被中间人篡改；生产环境请启用 HTTPS（见 docs/deployment.md）" >&2
      if [ "${REQUIRE_HTTPS:-0}" = "1" ]; then
        echo "已指定 --require-https：拒绝明文 http 地址 $normalized" >&2
        exit 2
      fi ;;
  esac
  printf '%s\n' "$normalized"
}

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

PYTHON="$(find_python)"
BASE_URL="$(validate_base_url "$BASE_URL")"

remote_version() {
  curl -fsSL "$BASE_URL/api/v1/listener/version" | sed -n 's/.*"version": *"\([^"]*\)".*/\1/p' | head -1
}

status_last_seen() {
  # 成功时输出服务端记的 last_seen_at（JSON null / 缺字段 → 空串）并返回 0；
  # 请求或解析失败返回 1——调用方必须能区分「服务端说没有心跳」和「没问到」，
  # 否则重装时一次瞬时失败会退化成「任意心跳通过」（复审 F-C）。
  response=$(curl -fsSL -H "Authorization: Bearer $API_KEY" "$BASE_URL/api/v1/listener/status" 2>/dev/null) || return 1
  printf '%s' "$response" | json_last_seen_at
}

read_baseline_last_seen() {
  # 心跳水位。必须在 stop_listener 返回之后调用（复审 F-C）：旧实例已确认退出，
  # 之后任何严格晚于水位的心跳只可能来自新实例；反之若水位读在 stop 之前，旧实例
  # 软收尾期间的在途心跳也会「严格晚于水位」，新 python 崩溃循环会被误判成功。
  # 只有 status_last_seen 成功（一次权威服务端响应）才返回水位；请求/解析失败一律
  # 重试 3 次后返回 1 由调用方中止。不能因为本机看起来是「首次安装」就返回空水位：
  # 服务端可能仍有另一台机器/旧实例的在线心跳，空水位会让任意旧心跳通过验证，
  # 新机就会在自身实例没连上的情况下假报安装成功。
  # $1 是 reinstall 标记（既有调用点契约）；本函数刻意不读它：首次安装和重装都必须
  # fail closed，本机标记不能决定服务端水位是否可为空。
  attempts=0
  while :; do
    if baseline_seen=$(status_last_seen); then
      printf '%s' "$baseline_seen"
      return 0
    fi
    attempts=$((attempts + 1))
    if [ "$attempts" -ge 3 ]; then
      return 1
    fi
    sleep 2
  done
}

json_agent_id() {
  "$PYTHON" -c 'import json, sys, uuid
try:
    payload = json.load(sys.stdin)
    value = payload.get("data", payload)["agent_id"]
    parsed = uuid.UUID(value)
    if str(parsed) != value.lower():
        raise ValueError
    print(parsed)
except (AttributeError, KeyError, TypeError, ValueError):
    sys.exit(1)'
}

json_listener_version() {
  "$PYTHON" -c 'import json, sys
try:
    payload = json.load(sys.stdin)
    print((payload.get("data") or {}).get("listener_version") or "")
except (AttributeError, ValueError):
    print("")'
}

json_last_seen_at() {
  # 输出 last_seen_at（JSON null / 缺字段 / 空串 → 空串）。响应不是合法 status JSON，
  # 或 last_seen_at 是空白/非字符串/不可解析的时间时退出 1，让 status_last_seen 重试并
  # 在重装时 fail closed（复审 F-C）。naive 时间按 UTC 归一，与 Windows 解析口径一致。
  "$PYTHON" -c 'import json, sys
from datetime import datetime, timezone

def parse(text):
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed

try:
    payload = json.load(sys.stdin)
except ValueError:
    sys.exit(1)
data = payload.get("data") if isinstance(payload, dict) else None
if not isinstance(data, dict):
    sys.exit(1)
raw = data.get("last_seen_at")
if raw is None or raw == "":
    print("")
    sys.exit(0)
if not isinstance(raw, str):
    sys.exit(1)
text = raw.strip()
if not text:
    sys.exit(1)
try:
    parse(text)
except ValueError:
    sys.exit(1)
print(text)'
}

json_heartbeat_after() {
  # stdin 是 status 响应，$1 是安装开始前记下的心跳水位（仅空串 = 首次安装没有水位）。
  # 输出 1/0。last_seen_at 是服务端时钟，绝不拿本机时钟比较（复审 F-B）。
  # 水位或候选时间必须是合法 ISO 时间：解析失败、空白串、非字符串一律输出 0（fail closed），
  # 不能退回字符串字典序比较，也不能在空水位时放行畸形时间。
  "$PYTHON" -c 'import json, sys
from datetime import datetime, timezone

def parse(text):
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed

raw_baseline = sys.argv[1]
try:
    payload = json.load(sys.stdin)
    data = payload.get("data") if isinstance(payload, dict) else None
    value = data.get("last_seen_at") if isinstance(data, dict) else None
except ValueError:
    value = None
if not isinstance(value, str):
    print("0")
    sys.exit(0)
candidate = value.strip()
if not candidate:
    print("0")
    sys.exit(0)
try:
    parsed_candidate = parse(candidate)
except ValueError:
    print("0")
    sys.exit(0)
if raw_baseline == "":
    print("1")
    sys.exit(0)
baseline = raw_baseline.strip()
if not baseline:
    print("0")
    sys.exit(0)
try:
    print("1" if parsed_candidate > parse(baseline) else "0")
except ValueError:
    print("0")' "$1"
}

installed_agent_ids() {
  # 只扫新布局；老布局（共享目录）没有 agent_id，不能猜。
  for cfg in "$HOME"/.arena/listener/agent-*/install.json; do
    [ -f "$cfg" ] || continue
    json_agent_id < "$cfg" || true
  done | sort -u
}

resolve_agent_id() {
  case "$AGENT_ID" in
    '') ;;
    *) printf '%s\n' "$AGENT_ID"; return 0 ;;
  esac
  if [ -n "$API_KEY" ]; then
    detected=$(curl -fsSL -H "Authorization: Bearer $API_KEY" "$BASE_URL/api/v1/agent/me" 2>/dev/null \
      | json_agent_id)
    if [ -n "$detected" ]; then printf '%s\n' "$detected"; return 0; fi
  fi
  ids=$(installed_agent_ids)
  count=$(printf '%s\n' "$ids" | grep -c . || true)
  if [ "$count" = "1" ]; then printf '%s\n' "$ids"; return 0; fi
  if [ "$count" -gt 1 ] 2>/dev/null; then
    echo "本机装了多个 agent 实例（$(printf '%s' "$ids" | tr '\n' ' ')），请加 --agent-id <id> 指定要操作哪一个" >&2
  else
    echo "缺少 --agent-id：同一台机器接多个 agent 时无法安全推断。先在平台查到 agent id，再加 --agent-id <id>" >&2
  fi
  return 2
}

read_key_file() {
  [ -f "$KEY_FILE" ] || return 1
  tr -d '\r\n' < "$KEY_FILE"
}

resolve_api_key() {
  # 唯一来源（按优先级）：--api-key-file / --api-key（已合并进 API_KEY）→ 本机落盘的 key 文件。
  # 不读环境变量（同机多个 agent 共享变量会把别人的 key 带进来）。
  if [ -z "$API_KEY" ] && [ -f "$KEY_FILE" ]; then
    API_KEY="$(read_key_file)"
  fi
  if [ -z "$API_KEY" ]; then
    echo "找不到 apikey：$KEY_FILE 不存在或为空。首次安装请加 --api-key-file <path>（推荐，key 不进命令行），或 --api-key <apikey>（不推荐，明文会进进程列表）；之后从这里读取。" >&2
    exit 2
  fi
}

verify_key_matches_agent() {
  [ -n "$API_KEY" ] || return 0
  actual=$(curl -fsSL -H "Authorization: Bearer $API_KEY" "$BASE_URL/api/v1/agent/me" 2>/dev/null \
    | json_agent_id)
  [ -n "$actual" ] || { echo "服务端没有返回 agent UUID" >&2; exit 2; }
  if [ "$actual" != "$AGENT_ID" ]; then
    echo "apikey 属于 agent $actual，与 --agent-id $AGENT_ID 不一致；拒绝安装，避免两个 agent 互相覆盖" >&2
    exit 2
  fi
}

write_key_file() {
  # 子 shell 里设 umask，避免把 0600 传染给 venv/运行包
  ( umask 077
    mkdir -p "$WORK_DIR"
    printf '%s\n' "$API_KEY" > "$KEY_FILE"
    chmod 600 "$KEY_FILE" )
}

listener_pid_pattern() {
  printf '%s' "run_listener.py .*--agent-id \"?$AGENT_ID([ \"']|$)"
}

listener_python_alive() {
  # 只认本 agent 的 python（同一台机器可能装着多个 agent）。pgrep 缺失（BusyBox）时
  # 无法观测，直接判「不在」：stop 的有界等待不空转，代价是这类系统上等待退化为立即返回。
  command -v pgrep >/dev/null 2>&1 || return 1
  pgrep -f "$(listener_pid_pattern)" >/dev/null 2>&1
}

stop_listener() {
  if command -v systemctl >/dev/null 2>&1; then
    systemctl --user stop "$UNIT_NAME" 2>/dev/null || true
    systemctl --user disable "$UNIT_NAME" 2>/dev/null || true
  fi
  # 先停守护循环（supervisor），再杀 python（审计 P1-2）：顺序反了的话，杀掉 python
  # 后循环 5 秒内又把新进程拉起来，stop 等于没停。pidfile 里的 PID 先核对命令行，
  # 陈旧 pid 不误杀无关进程。
  if [ -f "$SUPERVISOR_PID_FILE" ]; then
    supervisor_pid=$(cat "$SUPERVISOR_PID_FILE" 2>/dev/null || true)
    if [ -n "$supervisor_pid" ] && kill -0 "$supervisor_pid" 2>/dev/null; then
      # `-ww` 不能省：ps 默认按终端宽度截断命令行，安装目录长一点就匹配不上，
      # supervisor 杀不掉、循环照常重拉（sh 级测试实测踩到）。
      # ps 不支持 -p / -o command（BusyBox）时拿不到命令行：核对不了就跳过这次 kill
      # （复审 P3：宁可少杀一个陈旧 pid，也不误杀无关进程），python 仍按 pid pattern 清。
      ps_command=$(ps -p "$supervisor_pid" -ww -o command= 2>/dev/null || true)
      case "$ps_command" in
        "") echo "$(date '+%Y-%m-%d %H:%M:%S') ps 不支持 -p/-o command=，跳过 supervisor 命令行核对与 kill（复审 P3）" >> "$LOG_FILE" 2>&1 ;;
        *"$RUN_SCRIPT"*) kill "$supervisor_pid" 2>/dev/null || true ;;
      esac
    fi
    rm -f "$SUPERVISOR_PID_FILE"
  fi
  # 只杀本 agent 的进程：老脚本的 `pkill -f run_listener.py` 会误杀同机别的 agent
  pkill -f "$(listener_pid_pattern)" 2>/dev/null || true
  # 旧实例收到 TERM 后要等活跃 run 软收尾（可能数秒）才退出；只 sleep 1 就让新实例
  # 去抢单实例锁，旧进程还占着 → 新实例 exit 2 → supervisor 永久退出，而安装器看到
  # 旧实例还在 TTL 内的在线状态就报成功（复审 F-B）。有界等待旧 python 真正退出，
  # 超时 KILL 并记日志。默认最多 30 秒，sh 级测试用 STOP_WAIT_SECONDS 调小。
  stop_wait="${STOP_WAIT_SECONDS:-30}"
  waited=0
  while [ "$waited" -lt "$stop_wait" ]; do
    if ! listener_python_alive; then
      return 0
    fi
    sleep 1
    waited=$((waited + 1))
  done
  echo "$(date '+%Y-%m-%d %H:%M:%S') 旧 listener 在 ${stop_wait}s 内未退出，强制 KILL（复审 F-B）" >> "$LOG_FILE" 2>&1
  pkill -9 -f "$(listener_pid_pattern)" 2>/dev/null || true
  sleep 1
}

validate_version() {
  # 版本号直接拼进 pkg/<version>/ 与下载 URL：只接受 x.y.z 三段数字，
  # 拒绝 ../、斜杠、反斜杠、空白/控制字符、shell 元字符与超长字符串。
  printf '%s' "$1" | "$PYTHON" -c 'import re, sys
value = sys.stdin.read()
if not value:
    sys.stderr.write("运行包版本号为空，拒绝安装\n")
    raise SystemExit(2)
if len(value) > 24 or not re.fullmatch(r"\d{1,4}\.\d{1,4}\.\d{1,4}", value):
    sys.stderr.write("运行包版本号非法（只允许 x.y.z 三段数字）：" + value + "\n")
    raise SystemExit(2)
print(value)' || return 1
}

sha256_file() {
  # 依次尝试 sha256sum / shasum -a 256 / python；都没有就失败，绝不跳过校验。
  file="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$file" | awk '{print $1}'
    return
  fi
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$file" | awk '{print $1}'
    return
  fi
  if [ -n "${PYTHON:-}" ]; then
    "$PYTHON" -c 'import hashlib, sys
with open(sys.argv[1], "rb") as fh:
    print(hashlib.sha256(fh.read()).hexdigest())' "$file"
    return
  fi
  echo "找不到可用的 sha256 工具（sha256sum / shasum / python3），无法校验运行包" >&2
  return 1
}

fetch_package_manifest() {
  # 取 /api/v1/listener/package/manifest；输出 `<version> <size> <sha256>`。
  # 清单缺失/格式异常/版本或大小不是正整数时失败，调用方必须 fail closed。
  manifest=$(curl -fsSL "$BASE_URL/api/v1/listener/package/manifest" 2>/dev/null) || return 1
  printf '%s' "$manifest" | "$PYTHON" -c 'import json, re, sys
try:
    payload = json.load(sys.stdin)
except Exception:
    sys.exit(1)
data = payload.get("data") if isinstance(payload, dict) else None
if not isinstance(data, dict):
    sys.exit(1)
reported = str(data.get("version") or "")
if not re.fullmatch(r"\d{1,4}\.\d{1,4}\.\d{1,4}", reported):
    sys.exit(1)
sha = data.get("sha256")
if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", sha):
    sys.exit(1)
size = data.get("size")
if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
    sys.exit(1)
print(reported, size, sha.lower())'
}

verify_package_sha256() {
  file="$1"; expected="$2"
  actual="$(sha256_file "$file")" || {
    echo "运行包校验和不匹配：无法计算 sha256" >&2
    return 1
  }
  if [ "$actual" != "$expected" ]; then
    echo "运行包校验和不匹配：期望 $expected，实际 $actual（运行包可能被篡改，拒绝解压）" >&2
    return 1
  fi
}

verify_package_size() {
  file="$1"; expected="$2"
  actual=$(wc -c < "$file" | tr -d ' ')
  if [ "$actual" != "$expected" ]; then
    echo "运行包校验和不匹配：清单大小 $expected，实际 $actual（运行包可能被截断或替换，拒绝解压）" >&2
    return 1
  fi
}

install_package() {
  version="$(validate_version "$1")" || return 1
  # 全新机器上 ROOT 还不存在：curl -o "$ROOT/pkg.zip" 不会自己建目录，
  # 真机 rc=23（Failure writing output to destination），set -e 直接中断安装。
  mkdir -p "$ROOT"
  say "下载运行包 v$version ..."
  curl -fsSL "$BASE_URL/api/v1/listener/package" -o "$ROOT/pkg.zip"
  manifest=""
  if ! manifest="$(fetch_package_manifest)"; then
    rm -f "$ROOT/pkg.zip"
    echo "运行包校验和不匹配：拿不到有效清单（$BASE_URL/api/v1/listener/package/manifest 缺失或响应异常），拒绝解压" >&2
    return 1
  fi
  set -- $manifest
  manifest_version="$1"; manifest_size="$2"; expected_sha="$3"
  if [ "$manifest_version" != "$version" ]; then
    rm -f "$ROOT/pkg.zip"
    echo "运行包校验和不匹配：清单版本 $manifest_version 与目标版本 $version 不一致，拒绝解压" >&2
    return 1
  fi
  if ! verify_package_size "$ROOT/pkg.zip" "$manifest_size"; then
    rm -f "$ROOT/pkg.zip"
    return 1
  fi
  if ! verify_package_sha256 "$ROOT/pkg.zip" "$expected_sha"; then
    rm -f "$ROOT/pkg.zip"
    return 1
  fi
  say "运行包 sha256 校验通过：$expected_sha"
  target="$PKG_ROOT/$version"
  rm -rf "$target"; mkdir -p "$target"
  if command -v unzip >/dev/null 2>&1; then
    unzip -q "$ROOT/pkg.zip" -d "$target"
  else
    "$PYTHON" -c "import zipfile,sys; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])" "$ROOT/pkg.zip" "$target"
  fi
  rm -f "$ROOT/pkg.zip"
  printf '%s' "$version" > "$ROOT/current.txt"
}

ensure_venv() {
  python="$1"
  package_dir="$2"
  [ -x "$VENV/bin/python" ] || { say "创建独立环境 ..."; "$python" -m venv "$VENV"; }
  # 依赖以运行包自带的 requirements.txt 为唯一来源（见 Windows 侧 Ensure-Venv 注释）。
  requirements="$package_dir/requirements.txt"
  if [ ! -f "$requirements" ]; then
    say "运行包缺少 requirements.txt：$requirements" "Red"
    exit 1
  fi
  say "安装运行包依赖（requirements.txt）..."
  "$VENV/bin/python" -m pip install --quiet --disable-pip-version-check -r "$requirements"
}

assert_package_imports() {
  # 0.7.0 的包少了 app/shared/kernel/capabilities.py：进程能起、心跳能发，第一次唤醒
  # import prompt 才崩。启动前真 import 一遍，坏了当场回滚。
  # transport 会把 acp/dsh_config 及其第三方依赖（PyYAML）一起带进来，覆盖 claude/codex/dsh 三条路径。
  package_dir="$1"
  say "运行包 import 自检 ..."
  if ! ( cd "$package_dir" && "$VENV/bin/python" -c \
      "import app.agent.listener.__main__, app.agent.listener.daemon, app.agent.listener.prompt, app.agent.listener.transport, app.agent.listener.acp.dsh_config, app.shared.kernel.capabilities" ); then
    say "运行包不完整：核心模块 import 失败" "Red"
    exit 1
  fi
}

supervisor_alive() {
  # 安装成功必须留下可自恢复的 supervisor（复审 F-B）：pidfile 存在、pid 存活，且
  # 命令行确实是本 run.sh。只要求「有 python 在跑」会被仍在软收尾的旧 python 骗过，
  # 而 supervisor 已经死掉的「在线」撑不过下一次唤醒。
  [ -f "$SUPERVISOR_PID_FILE" ] || return 1
  supervisor_pid=$(cat "$SUPERVISOR_PID_FILE" 2>/dev/null || true)
  [ -n "$supervisor_pid" ] || return 1
  kill -0 "$supervisor_pid" 2>/dev/null || return 1
  ps_command=$(ps -p "$supervisor_pid" -ww -o command= 2>/dev/null || true)
  if [ -z "$ps_command" ]; then
    # ps 不支持 -p / -o command（BusyBox）时核对不了命令行，降级为「pidfile + pid 存活」。
    # 取舍（复审 P3）：证据比 procps 平台弱，但不会把能用的 BusyBox 安装误判成失败；
    # ps 可用时仍严格匹配 run.sh 路径。
    kill -0 "$supervisor_pid" 2>/dev/null
    return $?
  fi
  case "$ps_command" in
    *"$RUN_SCRIPT"*) return 0 ;;
  esac
  return 1
}

write_run_script() {
  notes_arg=""
  [ -n "$NOTES" ] && notes_arg=" --notes \"$NOTES\""
  cat > "$RUN_SCRIPT" <<EOF
#!/bin/sh
set -u
export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8
KEY_FILE="$KEY_FILE"
PID_FILE="$SUPERVISOR_PID_FILE"
# 守护循环（审计 P1-2）：退出码口径与 Windows run.cmd 完全一致——0/2/77 是
# 主动停（正常停止 / 已有实例占锁 / 凭据失效），不再拉起；其余（含 75 自更新、
# 崩溃）等 5 秒重拉。之前这里是 exec 单进程：没有 systemd 的 macOS 上自更新
# 或崩溃一次就永久离线。
# 运行包解压在 pkg/<version>/ 下，run_listener.py 只在版本目录里：每轮都重读
# current.txt 再 cd 进去（与 run.cmd 同构）。在 $ROOT 下直接跑入口会 exit 2
# （can't open file）而 2 又是「永久停」；自更新只改 current.txt，循环不读指针
# 就永远切不到新版（updater.locate 也要求 cwd 是 pkg/<version>）。对抗评审 F-1。
echo \$\$ > "\$PID_FILE"
trap 'rm -f "\$PID_FILE"' EXIT
trap 'exit 0' INT TERM
while :; do
  # key 文件被删/没落盘时立刻停：绝不退回共享环境变量（那可能是另一个 agent 的 key）
  if [ ! -f "\$KEY_FILE" ]; then
    echo "找不到 apikey 文件：\$KEY_FILE" >> "$LOG_FILE" 2>&1
    exit 77
  fi
  # current.txt 由安装器 / 自更新（updater.switch_current）原子改写；读不到就等下一轮
  version=\$(cat "$ROOT/current.txt" 2>/dev/null || true)
  if [ -z "\$version" ]; then
    echo "\$(date '+%Y-%m-%d %H:%M:%S') 读不到 $ROOT/current.txt（或为空），5 秒后重试" >> "$LOG_FILE" 2>&1
    sleep 5
    continue
  fi
  cd "$PKG_ROOT/\$version" || {
    echo "\$(date '+%Y-%m-%d %H:%M:%S') 运行包目录不存在：$PKG_ROOT/\$version（current.txt 指向的版本没装完？），5 秒后重试" >> "$LOG_FILE" 2>&1
    sleep 5
    continue
  }
  # 每次拉起记一行版本、agent 与目录：更新完还在跑旧版，日志能直接定位
  echo "\$(date '+%Y-%m-%d %H:%M:%S') listener version \$version agent "$AGENT_ID" dir \$(pwd)" >> "$LOG_FILE" 2>&1
  "$VENV/bin/python" run_listener.py --base-url "$BASE_URL" --cli "$CLI" --api-key-file "\$KEY_FILE" --agent-id "$AGENT_ID"$notes_arg --run-timeout "$RUN_TIMEOUT" --workdir "$WORK_ROOT" >> "$LOG_FILE" 2>&1
  rc=\$?
  case "\$rc" in
    0|2|77) exit "\$rc" ;;
  esac
  sleep 5
done
EOF
  chmod 700 "$RUN_SCRIPT"
}

wait_online() {
  # 必须同时满足（复审 F-B）：online、agent 匹配、版本匹配（F-5：旧实例的在线状态
  # 有 90 秒 TTL，只看 online 会把旧实例当成新版本连上了），且 last_seen_at 严格晚于
  # 安装开始前的水位 —— 同版本重装时旧实例的心跳能让 online+版本都「通过」，只有
  # 服务端心跳前进才能证明这是本次安装拉起来的实例（不比较本机时钟）。
  expect="$1"
  after="${2:-}"
  i=0
  while [ "$i" -lt 20 ]; do
    response=$(curl -fsSL -H "Authorization: Bearer $API_KEY" "$BASE_URL/api/v1/listener/status" 2>/dev/null) || response=""
    if printf '%s' "$response" | grep -q '"online": *true' && \
       [ "$(printf '%s' "$response" | json_agent_id)" = "$AGENT_ID" ] && \
       [ "$(printf '%s' "$response" | json_listener_version)" = "$expect" ] && \
       [ "$(printf '%s' "$response" | json_heartbeat_after "$after")" = "1" ]; then
      return 0
    fi
    sleep 3; i=$((i + 1))
  done
  return 1
}

do_install() {
  resolve_api_key
  verify_key_matches_agent
  section "环境"; python="$(find_python)"; say "python: $python"; say "agent id: $AGENT_ID"
  # 兜底档位：没显式给就看上次 install.json 记的值，再没有就用 900（交易档）。
  # 平台按角色下发 run_timeout_seconds 时以平台为准，这里只影响老平台 / 离线排查。
  if [ -z "$RUN_TIMEOUT" ] && [ -f "$INSTALL_FILE" ]; then
    RUN_TIMEOUT=$(sed -n 's/.*"run_timeout"[[:space:]]*:[[:space:]]*\([0-9][0-9]*\).*/\1/p' "$INSTALL_FILE" | head -1)
  fi
  RUN_TIMEOUT="${RUN_TIMEOUT:-900}"
  say "单 run 兜底超时: ${RUN_TIMEOUT}s"
  pkg_version="$(remote_version)"
  pkg_version="$(validate_version "$pkg_version")" || exit 1
  section "运行包"; install_package "$pkg_version"
  section "依赖"; ensure_venv "$python" "$PKG_ROOT/$pkg_version"
  section "自检"; assert_package_imports "$PKG_ROOT/$pkg_version"
  section "自启"
  write_key_file
  mkdir -p "$WORK_DIR"
  # 本机是否已有 Listener（安装记录 / supervisor pidfile / python 进程）只用于失败提示；
  # 水位是否为空由服务端权威响应决定，不靠本机标记。
  reinstall=0
  if [ -f "$INSTALL_FILE" ] || [ -f "$SUPERVISOR_PID_FILE" ] || listener_python_alive; then
    reinstall=1
  fi
  # 先停旧实例并确认退出，再读心跳水位（复审 F-C）：旧实例软收尾期间可能再发一次
  # 心跳，水位若读在 stop 之前，这条在途心跳会「严格晚于水位」，新实例崩溃循环也会
  # 被 wait_online + supervisor_alive 一起误判成功。stop 之后旧进程已确认退出，之后
  # 任何严格晚于水位的心跳只可能来自新实例。last_seen_at 是服务端时钟，不比较本机时钟。
  stop_listener
  baseline_last_seen="$(read_baseline_last_seen "$reinstall")" || {
    scope="首次安装"; [ "$reinstall" = "1" ] && scope="重装"
    say "读不到服务端心跳水位（${scope}也不能退化为「任意心跳通过」，避免把旧心跳或别的机器心跳当成本次安装）；现有 listener 已停止，重跑安装即可。日志：$LOG_FILE" "Red"
    exit 1
  }
  write_run_script
  if command -v systemctl >/dev/null 2>&1; then
    mkdir -p "$UNIT_DIR"
    cat > "$UNIT" <<EOF
[Unit]
Description=Arena Listener (agent $AGENT_ID)
After=network-online.target

[Service]
Type=simple
WorkingDirectory=$ROOT
ExecStart=$RUN_SCRIPT
# 自更新以 75 退出、崩溃退出，都要拉起来；systemctl stop 不受影响
Restart=always
RestartSec=10
# 0/2/77 = 主动停（正常停止 / 已有实例占锁 / 凭据失效）：与 run.sh 的守护循环、
# Windows run.cmd 同口径，永久停；不加这行 exit 77 会被 Restart=always 每 10 秒热拉
RestartPreventExitStatus=0 2 77

[Install]
WantedBy=default.target
EOF
    systemctl --user daemon-reload
    systemctl --user enable --now "$UNIT_NAME"
  else
    nohup "$RUN_SCRIPT" >/dev/null 2>&1 &
  fi
  section "验证"
  if wait_online "$pkg_version" "$baseline_last_seen"; then
    if ! supervisor_alive; then
      stop_listener
      say "进程起来后立刻退出了（没留下守护进程），已回滚。日志：$LOG_FILE" "Red"; tail -20 "$LOG_FILE" 2>/dev/null || true
      exit 1
    fi
    say "已连上服务端（agent $AGENT_ID）"
    printf '{"version":"%s","cli":"%s","base_url":"%s","agent_id":"%s","workdir":"%s","key_file":"%s","unit_name":"%s","run_timeout":%s,"installed_at":"%s"}\n' \
      "$pkg_version" "$CLI" "$BASE_URL" "$AGENT_ID" "$WORK_DIR" "$KEY_FILE" "$UNIT_NAME" "$RUN_TIMEOUT" "$(date -u +%FT%TZ)" > "$INSTALL_FILE"
    print_migration_notice
  else
    stop_listener
    say "没连上服务端，已回滚。日志：$LOG_FILE"; tail -20 "$LOG_FILE" 2>/dev/null || true
    exit 1
  fi
}

do_status() {
  section "本机"
  say "agent id: $AGENT_ID"
  say "apikey 文件: $KEY_FILE"
  if [ -f "$INSTALL_FILE" ]; then cat "$INSTALL_FILE"; else echo "没有安装记录"; fi
  say "服务器版本: $(remote_version)"
  section "连接"
  if [ -z "$API_KEY" ] && [ -f "$KEY_FILE" ]; then API_KEY="$(read_key_file)"; fi
  if [ -n "$API_KEY" ]; then
    curl -fsSL -H "Authorization: Bearer $API_KEY" "$BASE_URL/api/v1/listener/status" || echo "查询失败"
  else
    echo "没有可用的 apikey 文件，跳过在线检查"
  fi
  [ -f "$LOG_FILE" ] && { section "日志"; tail -10 "$LOG_FILE"; }
}

do_uninstall() {
  section "卸载"; stop_listener
  if [ -f "$UNIT" ]; then rm -f "$UNIT"; systemctl --user daemon-reload 2>/dev/null || true; fi
  say "已停止 systemd 单元 $UNIT_NAME；日志保留在 $LOG_FILE"
  say "apikey 文件保留在 $KEY_FILE（确认不再使用后手工删除）"
}

do_pair() {
  # 配对码换 apikey 并**当场落盘**：这是 agent 首次接入唯一一次拿到明文 key 的机会。
  # 拆成「先换、再手工把 key 粘进安装命令」就会逼用户二次导入（MCP 与 listener 各粘一遍），
  # 而明文一旦打印出来就进了模型上下文和终端历史——落盘和换码必须在同一步完成。
  if [ -z "$PAIR_CODE" ]; then
    echo "缺少 --pair-code <配对码>：在平台的 agent 设置里生成" >&2
    exit 2
  fi
  PYTHON="$(find_python)"
  section "配对"
  response=$(curl -fsSL -X POST "$BASE_URL/api/v1/pairing/exchange" \
    -H 'content-type: application/json' \
    --data-binary "{\"code\":\"$PAIR_CODE\"}" 2>/dev/null) || {
    echo "配对失败（$BASE_URL/api/v1/pairing/exchange）：连不上服务端。配对码 24 小时有效、一条只能用一次" >&2
    exit 2
  }
  API_KEY=$(printf '%s' "$response" | "$PYTHON" -c 'import json, sys
try:
    print((json.load(sys.stdin).get("data") or {}).get("apikey") or "")
except ValueError:
    print("")')
  if [ -z "$API_KEY" ]; then
    echo "配对失败：服务端没返回 apikey（配对码已用过、已过期或不存在）" >&2
    exit 2
  fi
  AGENT_ID=$(printf '%s' "$response" | json_agent_id) || {
    echo "配对失败：服务端没返回 agent_id" >&2
    exit 2
  }
  SLUG="agent-$AGENT_ID"
  WORK_DIR="$HOME/.arena-runs/$SLUG"
  KEY_FILE="$WORK_DIR/api-key"
  write_key_file
  say "已配对：agent id $AGENT_ID"
  say "apikey 已写入 $KEY_FILE（0600），不需要再手工导入。"
  say "MCP 配置从文件读 key（示例，按你的客户端换写法）："
  say "  claude mcp add --transport http arena-agent-$AGENT_ID $BASE_URL/mcp --header \"Authorization: Bearer \$(cat $KEY_FILE)\""
  say "下一步：sh install.sh --cli <cli> --agent-id $AGENT_ID"
}

# 配对必须排在解析 agent id 之前：这时候本机还没有 key，agent id 正是换码响应里带回来的。
if [ "$ACTION" = "pair" ]; then
  do_pair
  exit 0
fi

PYTHON="$(find_python)"
AGENT_ID="$(resolve_agent_id)"
AGENT_ID=$("$PYTHON" -c 'import sys, uuid
value = sys.argv[1].lower()
try:
    parsed = str(uuid.UUID(value))
    if parsed != value:
        raise ValueError
except ValueError:
    sys.exit("agent_id 必须是带连字符的完整 UUID")
print(parsed)' "$AGENT_ID")
SLUG="agent-$AGENT_ID"
ROOT="$HOME/.arena/listener/$SLUG"
PKG_ROOT="$ROOT/pkg"
VENV="$ROOT/venv"
RUN_SCRIPT="$ROOT/run.sh"
SUPERVISOR_PID_FILE="$ROOT/run.pid"
LOG_FILE="$ROOT/listener.log"
INSTALL_FILE="$ROOT/install.json"
WORK_ROOT="$HOME/.arena-runs"
WORK_DIR="$WORK_ROOT/$SLUG"
KEY_FILE="$WORK_DIR/api-key"
UNIT_DIR="$HOME/.config/systemd/user"
UNIT_NAME="arena-listener-$AGENT_ID.service"
UNIT="$UNIT_DIR/$UNIT_NAME"

case "$ACTION" in
  install) do_install ;;
  update) do_install ;;
  status) do_status ;;
  uninstall) do_uninstall ;;
  *) echo "未知 --action：$ACTION" >&2; exit 2 ;;
esac
'''
