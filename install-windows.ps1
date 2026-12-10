param(
    [string]$EventsRepo = "",
    [switch]$SkipAutostart
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

if (-not $EventsRepo) {
    $EventsRepo = Read-Host "Enter your PRIVATE events Git repo URL (e.g. https://github.com/<you>/agent-sync-events.git, leave empty for local-only)"
}

$RepoRoot = (Resolve-Path $PSScriptRoot).Path
$PythonCmd = (Get-Command python -ErrorAction SilentlyContinue)
if (-not $PythonCmd) {
    $PythonCmd = (Get-Command py -ErrorAction SilentlyContinue)
}
if (-not $PythonCmd) {
    Write-Error "Python 3 not found. Please install Python 3 first."
}
$PythonExe = $PythonCmd.Source
$PythonDir = Split-Path -Parent $PythonExe
$PythonW = Join-Path $PythonDir "pythonw.exe"
if (-not (Test-Path $PythonW)) { $PythonW = $PythonExe }

if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    Write-Error "Git not found. Please install Git for Windows first."
}

Write-Host "[1/6] Installing agent-sync.cmd shim into $env:USERPROFILE\.local\bin ..."
$LocalBin = Join-Path $env:USERPROFILE ".local\bin"
New-Item -ItemType Directory -Force -Path $LocalBin | Out-Null
$ShimPath = Join-Path $LocalBin "agent-sync.cmd"
@"
@echo off
setlocal
set "PYTHONPATH=$RepoRoot;%PYTHONPATH%"
"$PythonExe" -m agent_sync.cli %*
"@ | Set-Content -Encoding ASCII -Path $ShimPath

# Ensure ~/.local/bin is in User PATH
$UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
if (-not $UserPath) { $UserPath = "" }
if ($UserPath.Split(";") -notcontains $LocalBin) {
    $NewPath = if ($UserPath) { "$UserPath;$LocalBin" } else { $LocalBin }
    [Environment]::SetEnvironmentVariable("Path", $NewPath, "User")
    $env:Path = "$env:Path;$LocalBin"
    Write-Host "Added $LocalBin to User PATH."
}

Write-Host "[2/6] Configuring global gitignore for .agent-sync/ ..."
$GitConfigDir = Join-Path $env:USERPROFILE ".config\git"
New-Item -ItemType Directory -Force -Path $GitConfigDir | Out-Null
$GitIgnoreFile = Join-Path $GitConfigDir "ignore"
if (-not (Test-Path $GitIgnoreFile)) { New-Item -ItemType File -Force -Path $GitIgnoreFile | Out-Null }
$IgnoreLines = Get-Content -Path $GitIgnoreFile -ErrorAction SilentlyContinue
if ($IgnoreLines -notcontains ".agent-sync/") {
    Add-Content -Path $GitIgnoreFile -Value "`n# Cross-agent real-time context sync`n.agent-sync/"
}
git config --global core.excludesfile "$GitIgnoreFile"

Write-Host "[3/6] Connecting private events repo & pulling history ..."
$env:PYTHONPATH = $RepoRoot
if ($EventsRepo -and $EventsRepo.Trim()) {
    & $PythonExe -m agent_sync.cli init-remote $EventsRepo.Trim()
} else {
    Write-Host "  No remote repo provided; initializing local-only vault."
}
& $PythonExe -m agent_sync.cli sync-now --no-git
& $PythonExe -m agent_sync.cli rebuild-vault

Write-Host "[4/6] Configuring handoff ('接力') rules and MCP for Claude, Codex, and Antigravity ..."
$RuleBlock = @"

# 跨 Agent 接力与长期记忆约定（agent-sync）

- 当用户发送「接力」「继续刚才的」「接力 <主题名或Thread ID>」或要求衔接其他 Agent（Codex / 正常版 Claude / Antigravity / 另一台设备）的进度时：
  1. 若已连接 `agent-sync` / `agent_sync` MCP，优先调用 `get_latest_context`（指定主题时传 `thread_query` 或 `thread_id`，否则不传参数读取最新活跃 Thread）；
  2. 或直接读取 `~/.local/share/agent-sync/latest-context.md`（或 `~/.local/share/agent-sync/events/threads/<thread_id>/handoff.md`）和 `~/.local/share/agent-sync/events/memory/global/MEMORY.md`；
  3. 先按时间正序列出该主题/会话最近 4~6 条聊天记录（格式：`- [MM-DD HH:MM] <agent>（我/助手）：<核心内容摘要>`，保留关键结论或待办），再用 2~3 行总结当前进度与下一步；若上下文含 `Thread ID: t-...`，在首条确认回复末尾附上一行 `〔thread: t-...〕`（后台自动归入同一长期主题），再直接继续后续工作。
- 查找跨 Agent 历史时可调用 `search_history`（或运行 `agent-sync search`）；沉淀长期记忆时调用 `append_memory`（或运行 `agent-sync remember`）。
"@

function Ensure-RuleFile([string]$Path) {
    $Dir = Split-Path -Parent $Path
    New-Item -ItemType Directory -Force -Path $Dir | Out-Null
    $Existing = if (Test-Path $Path) { Get-Content -Raw -Encoding UTF8 -Path $Path } else { "" }
    if ($Existing -notmatch "agent-sync") {
        Set-Content -Encoding UTF8 -Path $Path -Value ($Existing.TrimEnd() + "`n" + $RuleBlock)
        Write-Host "  Updated rule: $Path"
    }
}

Ensure-RuleFile (Join-Path $env:USERPROFILE ".claude\CLAUDE.md")
Ensure-RuleFile (Join-Path $env:USERPROFILE ".codex\AGENTS.md")
Ensure-RuleFile (Join-Path $env:USERPROFILE ".gemini\config\GEMINI.md")

# Antigravity MCP config (use Python for reliable UTF-8 JSON merge across PowerShell 5.1 and 7+)
$AgyMcpPath = Join-Path $env:USERPROFILE ".gemini\config\mcp_config.json"
& $PythonExe -c "import json, pathlib, sys; p = pathlib.Path(sys.argv[1]); shim = sys.argv[2]; p.parent.mkdir(parents=True, exist_ok=True); data = json.loads(p.read_text(encoding='utf-8')) if p.is_file() and p.read_text(encoding='utf-8').strip() else {}; data.setdefault('mcpServers', {})['agent-sync'] = {'command': shim, 'args': ['mcp']}; p.write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')" "$AgyMcpPath" "$ShimPath"
Write-Host "  Updated Antigravity MCP: $AgyMcpPath"

# Codex MCP config
$CodexToml = Join-Path $env:USERPROFILE ".codex\config.toml"
$CodexDir = Split-Path -Parent $CodexToml
New-Item -ItemType Directory -Force -Path $CodexDir | Out-Null
$TomlText = if (Test-Path $CodexToml) { Get-Content -Raw -Encoding UTF8 -Path $CodexToml } else { "" }
if ($TomlText -notmatch "\[mcp_servers\.agent_sync\]") {
    $EscShim = $ShimPath.Replace("\", "\\")
    $TomlAdd = @"

[mcp_servers.agent_sync]
command = "$EscShim"
args = ["mcp"]
startup_timeout_sec = 30
"@
    Set-Content -Encoding UTF8 -Path $CodexToml -Value ($TomlText.TrimEnd() + "`n" + $TomlAdd)
    Write-Host "  Updated Codex MCP: $CodexToml"
}

if (-not $SkipAutostart) {
    Write-Host "[5/6] Registering silent background auto-sync task (AgentSyncDaemon) ..."
    $LauncherPy = Join-Path $RepoRoot "run_daemon.pyw"
    @"
import os, pathlib, sys
os.environ["PYTHONUTF8"] = "1"
log_path = pathlib.Path.home() / ".local/share/agent-sync/daemon.log"
log_path.parent.mkdir(parents=True, exist_ok=True)
if log_path.exists() and log_path.stat().st_size > 2 * 1024 * 1024:
    log_path.write_text("", encoding="utf-8")
log_fh = log_path.open("a", encoding="utf-8", errors="replace", buffering=1)
sys.stdout = log_fh
sys.stderr = log_fh
sys.path.insert(0, r"$RepoRoot")
from agent_sync.cli import main
raise SystemExit(main(["run"]))
"@ | Set-Content -Encoding UTF8 -Path $LauncherPy

    $Action = New-ScheduledTaskAction -Execute $PythonW -Argument "`"$LauncherPy`"" -WorkingDirectory $RepoRoot
    $Trigger = New-ScheduledTaskTrigger -AtLogOn
    $Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit (New-TimeSpan -Days 3650)
    Register-ScheduledTask -TaskName "AgentSyncDaemon" -Action $Action -Trigger $Trigger -Settings $Settings -Force | Out-Null
    Start-ScheduledTask -TaskName "AgentSyncDaemon"
    Write-Host "  Scheduled task AgentSyncDaemon started in background."
} else {
    Write-Host "[5/6] Skipped autostart registration (-SkipAutostart)."
}

Write-Host "[6/6] Verification:"
& $PythonExe -m agent_sync.cli status
Write-Host ""
Write-Host "Done! Open a new terminal (or any Codex/Antigravity/Claude window) and type '接力' to continue."
