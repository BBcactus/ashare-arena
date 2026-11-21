# UserPromptSubmit hook: route the user prompt to a matching discipline hint.
#
# Wiring (.claude/settings.json):
#   "hooks": {
#     "UserPromptSubmit": [
#       { "hooks": [ { "type": "command",
#           "command": "powershell -NoProfile -ExecutionPolicy Bypass -File .claude\\hooks\\route-prompt.ps1" } ] }
#     ]
#   }
#
# IMPORTANT: keep this file PURE ASCII.
# PowerShell 5.1 parses a UTF-8 script *without BOM* as ANSI and mangles CJK
# text, which turns Chinese regexes into syntax errors. All Chinese lives in
# route-rules.json (read at runtime with -Encoding UTF8), so this script can be
# edited by any tool without caring about BOM.
#
# Design: no match -> print nothing -> zero context cost.

$ErrorActionPreference = 'Stop'
$ruleFile = Join-Path $PSScriptRoot 'route-rules.json'

$reader = New-Object System.IO.StreamReader([Console]::OpenStandardInput(), [System.Text.Encoding]::UTF8)
$raw = $reader.ReadToEnd()
$reader.Dispose()

if ([string]::IsNullOrWhiteSpace($raw)) { exit 0 }

try { $payload = $raw | ConvertFrom-Json } catch { exit 0 }

$prompt = [string]$payload.prompt
if ([string]::IsNullOrWhiteSpace($prompt)) { exit 0 }
if (-not (Test-Path $ruleFile)) { exit 0 }

try { $rules = (Get-Content -Path $ruleFile -Raw -Encoding UTF8) | ConvertFrom-Json } catch { exit 0 }

foreach ($rule in $rules) {
    if ($prompt -match $rule.pattern) {
        Write-Output $rule.hint
        exit 0
    }
}

exit 0
