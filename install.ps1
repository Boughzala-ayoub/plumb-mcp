<#
.SYNOPSIS
One-command installer for Plumb MCP (Windows 11, Python 3.11, Blender 5.2.5 LTS).

.EXAMPLE
irm https://raw.githubusercontent.com/Boughzala-ayoub/plumb-mcp/main/install.ps1 | iex
#>
$ErrorActionPreference = "Stop"

$RepoUrl = if ($env:PLUMB_REPO) { $env:PLUMB_REPO } else { "https://github.com/Boughzala-ayoub/plumb-mcp.git" }
$Branch  = if ($env:PLUMB_BRANCH) { $env:PLUMB_BRANCH } else { "main" }
$Dest    = if ($env:PLUMB_DIR) { $env:PLUMB_DIR } else { Join-Path $env:USERPROFILE "plumb-mcp" }

Write-Host ""
Write-Host "=== Plumb MCP Installer ===" -ForegroundColor Cyan
Write-Host "Target directory: $Dest"

if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    throw "git is required. Install it with: winget install Git.Git"
}

if (Test-Path (Join-Path $Dest ".git")) {
    Write-Host "Existing Plumb checkout found; updating ($Branch)..." -ForegroundColor Yellow
    git -C $Dest fetch origin $Branch
    if ($LASTEXITCODE -ne 0) { throw "git fetch failed" }
    git -C $Dest checkout $Branch
    if ($LASTEXITCODE -ne 0) { throw "git checkout failed" }
    git -C $Dest pull --ff-only origin $Branch
    if ($LASTEXITCODE -ne 0) { throw "git pull failed" }
} elseif (Test-Path $Dest) {
    throw "Directory already exists and is not a git repo: $Dest (set `$env:PLUMB_DIR to choose another path)"
} else {
    Write-Host "Cloning $RepoUrl ..."
    git clone --depth 1 --branch $Branch $RepoUrl $Dest
    if ($LASTEXITCODE -ne 0) { throw "git clone failed" }
}

$setupScript = Join-Path $Dest "scripts\setup.ps1"
$setupArgs = @("-ExecutionPolicy", "Bypass", "-File", $setupScript)
if ($env:PLUMB_PYTHON) { $setupArgs += @("-Python", $env:PLUMB_PYTHON) }
if ($env:PLUMB_SKIP_DOCTOR -eq "1") { $setupArgs += "-SkipDoctor" }

& powershell @setupArgs
if ($LASTEXITCODE -ne 0) { throw "setup.ps1 failed with exit code $LASTEXITCODE" }

$plumbExe = Join-Path $Dest ".venv\Scripts\plumb-mcp.exe"
$jsonExe  = $plumbExe.Replace("\", "\\")

Write-Host ""
Write-Host "Plumb MCP is ready!" -ForegroundColor Green
Write-Host ""
Write-Host "Connect Claude Code:" -ForegroundColor Cyan
Write-Host "  claude mcp add plumb -- `"$plumbExe`""
Write-Host ""
Write-Host "Or add to Claude Desktop / Cursor mcpServers JSON:" -ForegroundColor Cyan
Write-Host @"
{
  "mcpServers": {
    "plumb": {
      "command": "$jsonExe"
    }
  }
}
"@
Write-Host ""
